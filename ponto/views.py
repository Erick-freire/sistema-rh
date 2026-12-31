import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from functools import wraps
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import ProtectedError
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import slugify
from django.views.decorators.http import require_POST

from funcionarios import notificacoes
from funcionarios.decorators import papel_required
from funcionarios.forms import AbonoHorasForm, AtestadoForm
from funcionarios.models import Documento, MENSAGEM_ALTERACAO_RESTRITA, Usuario
from funcionarios.perfis import usuario_de
from folha import aprovacao
from folha.models import AlteracaoGestor, competencias_fechadas
from folha.services import recalcular_ao_abrir

from . import compensar_extras, edicao_espelho, espelho_pdf, miniatura_horario, services
from .calculos import _Evento, MAX_PARES_EXIBIDOS, calcular_periodo, situacao_do_dia, valores_do_periodo
from .forms import (
    AjustarMarcacaoForm, DIAS_SEMANA_INICIAIS, EquipamentoForm, ExportarEspelhoForm, FeriadoForm,
    FuncionarioJornadaForm, HorarioDiaFormSet, HorarioForm, MENSAGEM_PERIODO_LONGO, RejeitarAjusteForm,
    SolicitarAjusteForm, TrocaDeDiaForm, periodo_longo_demais,
)
from .models import (
    AjustePonto, BatidaExcluida, Equipamento, Feriado, FuncionarioJornada, Horario, HorarioDia, MarcacaoRelogio, TrocaDeDia,
)
from .utils import intervalo_do_dia

JANELA_MEU_PONTO_DIAS = 30
JANELA_MEU_PONTO_MAXIMA_DIAS = 90


def _data_do_get(request, campo, default):
    """GET de data com fallback silencioso pro default se vier vazio/malformado -- é conteúdo digitável na URL por qualquer funcionário, não só RH."""
    valor = request.GET.get(campo)
    if not valor:
        return default
    try:
        return date.fromisoformat(valor)
    except ValueError:
        return default


def _dias_com_forms(formset):
    """
    Zip nomes de dia da semana com os forms do formset -- mais simples do que
    tentar ler `form.instance.dia_semana` no template (não dá pra confiar
    nisso para os forms "extra" de um horário novo, que ainda não têm
    instância salva).
    """
    nomes = [nome for _, nome in HorarioDia.DIA_SEMANA_CHOICES]
    return list(zip(nomes, formset.forms))


def _funcionarios_permitidos(request):
    """De quem esta tela mostra e corrige o ponto: todos para DP/RH, só a equipe para o gestor."""
    return request.user.usuario.funcionarios_que_opera()


def _bloqueio_se_nao_altera(request, funcionario, destino):
    """
    Quem ajusta, aprova e troca a jornada de um ponto: `Usuario.funcionarios_que_altera`
    (hoje, quem opera -- DP/RH inclusive o próprio ponto).
    """
    if request.user.usuario.pode_alterar_ponto_e_folha_de(funcionario):
        return None
    messages.error(request, MENSAGEM_ALTERACAO_RESTRITA)
    return redirect(destino)


MENSAGEM_RELOGIO_SO_TI = (
    'Cadastrar, editar, testar, ativar/desativar e excluir relógio fica com a TI. '
    'Aqui você recebe as batidas e envia os cadastros.'
)


def _so_ti(view_func):
    """
    Configurar relógio é só da TI, que no sistema é a conta de administrador
    (superuser ou "membro da equipe" no /admin/). Quem troca o IP troca o
    destino da senha de admin do relógio: o sistema a manda no login de cada
    teste e de cada sincronização. (Desde 16/12/2026 o RH também redefine a
    senha de conta de administrador, `Usuario.pode_redefinir_senha_de`.)
    RH e DP ficam com receber batidas e enviar cadastros.
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if request.user.is_superuser or request.user.is_staff:
            return view_func(request, *args, **kwargs)
        usuario = usuario_de(request.user)
        if usuario and usuario.eh_dp_ou_rh():
            messages.error(request, MENSAGEM_RELOGIO_SO_TI)
            return redirect('ponto:listar_equipamentos')
        messages.error(request, 'Você não tem permissão para acessar essa página.')
        return redirect('dashboard')
    return wrapper


@login_required
@papel_required('rh', 'dp', ou_administrador=True)
def listar_equipamentos_view(request):
    equipamentos = Equipamento.objects.all()
    desde = services.inicio_da_revinculacao()
    return render(request, 'ponto/listar_equipamentos.html', {
        'equipamentos': equipamentos,
        'sem_funcionario_desde': desde,
        'sem_funcionario': services.resumo_marcacoes_sem_funcionario(desde),
    })


@login_required
@_so_ti
def cadastrar_equipamento_view(request):
    if request.method == 'POST':
        form = EquipamentoForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Equipamento cadastrado com sucesso.')
            return redirect('ponto:listar_equipamentos')
    else:
        form = EquipamentoForm()

    return render(request, 'ponto/form_equipamento.html', {'form': form, 'equipamento': None})


@login_required
@_so_ti
def editar_equipamento_view(request, equipamento_id):
    equipamento = get_object_or_404(Equipamento, id=equipamento_id)

    if request.method == 'POST':
        form = EquipamentoForm(request.POST, instance=equipamento)
        if form.is_valid():
            form.save()
            messages.success(request, 'Equipamento atualizado com sucesso.')
            return redirect('ponto:listar_equipamentos')
    else:
        form = EquipamentoForm(instance=equipamento)

    return render(request, 'ponto/form_equipamento.html', {'form': form, 'equipamento': equipamento})


@login_required
@_so_ti
@require_POST
def testar_conexao_equipamento_view(request, equipamento_id):
    equipamento = get_object_or_404(Equipamento, id=equipamento_id)

    ok, erro = services.testar_conexao(equipamento)
    if ok:
        messages.success(request, f'Conexão com "{equipamento.nome}" funcionando normalmente.')
    else:
        messages.error(request, f'Não foi possível conectar a "{equipamento.nome}": {erro}')

    return redirect('ponto:listar_equipamentos')


@login_required
@_so_ti
@require_POST
def alternar_status_equipamento_view(request, equipamento_id):
    equipamento = get_object_or_404(Equipamento, id=equipamento_id)
    equipamento.ativo = not equipamento.ativo
    equipamento.save(update_fields=['ativo', 'atualizado_em'])

    if equipamento.ativo:
        messages.success(request, f'"{equipamento.nome}" reativado. Volta a receber sincronização automática.')
    else:
        messages.success(request, f'"{equipamento.nome}" desativado. Não recebe mais sincronizações novas.')

    return redirect('ponto:listar_equipamentos')


@login_required
@_so_ti
@require_POST
def excluir_equipamento_view(request, equipamento_id):
    equipamento = get_object_or_404(Equipamento, id=equipamento_id)
    nome = equipamento.nome

    try:
        equipamento.delete()
        messages.success(request, f'"{nome}" excluído.')
    except ProtectedError:
        messages.error(
            request,
            f'Não é possível excluir "{nome}": já existem marcações coletadas dele. '
            'Desative o equipamento em vez de excluir, para preservar o histórico de ponto.',
        )

    return redirect('ponto:listar_equipamentos')


@login_required
@papel_required('rh', 'dp', ou_administrador=True)
@require_POST
def enviar_equipamento_view(request, equipamento_id):
    """
    "Enviar": só processa os cadastros pendentes desse equipamento (igual ao
    Enviar do Secullum) -- separado de "Receber" pra quem só quer ver as
    marcações novas não precisar esperar o envio de cadastro, que pode
    demorar bem mais quando tem muita pendência acumulada.
    """
    equipamento = get_object_or_404(Equipamento, id=equipamento_id)
    processadas, sucesso = services.processar_pendencias(equipamento=equipamento)

    if not processadas:
        messages.success(request, f'"{equipamento.nome}": nenhum cadastro pendente.')
    elif sucesso < processadas:
        messages.error(request, f'"{equipamento.nome}": {sucesso}/{processadas} cadastro(s) enviado(s). O restante será tentado de novo automaticamente.')
    else:
        messages.success(request, f'"{equipamento.nome}": {sucesso}/{processadas} cadastro(s) enviado(s).')

    return redirect('ponto:listar_equipamentos')


@login_required
@papel_required('rh', 'dp', ou_administrador=True)
@require_POST
def receber_equipamento_view(request, equipamento_id):
    """"Receber": só puxa as marcações novas desse equipamento (igual ao Receber do Secullum)."""
    equipamento = get_object_or_404(Equipamento, id=equipamento_id)
    marcacoes_novas = services.coletar_marcacoes(equipamento)
    messages.success(request, f'"{equipamento.nome}": {marcacoes_novas} marcação(ões) nova(s).')
    return redirect('ponto:listar_equipamentos')


@login_required
@papel_required('rh', 'dp', ou_administrador=True)
@require_POST
def enviar_todos_view(request):
    processadas, sucesso = services.processar_pendencias()

    if not processadas:
        messages.success(request, 'Nenhum cadastro pendente.')
    elif sucesso < processadas:
        messages.error(request, f'{sucesso}/{processadas} cadastro(s) enviado(s). O restante será tentado de novo automaticamente.')
    else:
        messages.success(request, f'{sucesso}/{processadas} cadastro(s) enviado(s).')

    return redirect('ponto:listar_equipamentos')


@login_required
@papel_required('rh', 'dp', ou_administrador=True)
@require_POST
def receber_todos_view(request):
    total_marcacoes = sum(services.coletar_marcacoes(e) for e in Equipamento.objects.filter(ativo=True))
    messages.success(request, f'{total_marcacoes} marcação(ões) nova(s).')
    return redirect('ponto:listar_equipamentos')


@login_required
@papel_required('rh', 'dp')
def listar_marcacoes_view(request):
    funcionario_id = request.GET.get('funcionario')
    data = request.GET.get('data')

    marcacoes = MarcacaoRelogio.objects.select_related('funcionario', 'equipamento')
    if funcionario_id:
        marcacoes = marcacoes.filter(funcionario_id=funcionario_id)
    if data:
        inicio, fim = intervalo_do_dia(date.fromisoformat(data))
        marcacoes = marcacoes.filter(momento__gte=inicio, momento__lt=fim)

    return render(request, 'ponto/listar_marcacoes.html', {
        'marcacoes': marcacoes[:500],
        'funcionario_id': funcionario_id or '',
        'data': data or '',
    })


@login_required
@papel_required('rh', 'dp')
def listar_horarios_view(request):
    horarios = Horario.objects.prefetch_related('dias')
    feriados = Feriado.objects.all()
    return render(request, 'ponto/listar_horarios.html', {'horarios': horarios, 'feriados': feriados})


def _com_parametro(url, nome, valor):
    """`url` com o parâmetro `nome` trocado (ou acrescentado) para `valor`."""
    partes = urlsplit(url)
    parametros = [(chave, v) for chave, v in parse_qsl(partes.query, keep_blank_values=True) if chave != nome]
    parametros.append((nome, str(valor)))
    return urlunsplit(partes._replace(query=urlencode(parametros)))


@login_required
@papel_required('rh', 'dp')
def cadastrar_horario_view(request):
    # A janela "Novo horário" do Espelho e cálculo também posta aqui, com
    # `proxima`: salvo, volta para o espelho com o horário novo já escolhido em
    # "Nova jornada". Com erro, cai nesta página (com o que foi digitado) e,
    # corrigido, volta para lá do mesmo jeito.
    proxima = request.POST.get('proxima') or request.GET.get('proxima')
    if not (proxima and url_has_allowed_host_and_scheme(proxima, allowed_hosts={request.get_host()}, require_https=request.is_secure())):
        proxima = None

    if request.method == 'POST':
        form = HorarioForm(request.POST)
        formset = HorarioDiaFormSet(request.POST, instance=form.instance)
        if form.is_valid() and formset.is_valid():
            with transaction.atomic():
                horario = form.save()
                formset.instance = horario
                formset.save()
                if not horario.nome:
                    horario.nome = miniatura_horario.nome_padrao(horario)
                    horario.save(update_fields=['nome'])
            messages.success(request, f'Horário {horario} cadastrado com sucesso.')
            if proxima:
                return redirect(_com_parametro(proxima, 'novo_horario', horario.id))
            return redirect('ponto:listar_horarios')
    else:
        form = HorarioForm(initial={'numero': miniatura_horario.proximo_numero()})
        formset = HorarioDiaFormSet(initial=DIAS_SEMANA_INICIAIS)

    return render(request, 'ponto/form_horario.html', {
        'form': form, 'formset': formset, 'horario': None, 'dias_com_forms': _dias_com_forms(formset),
        'proxima': proxima,
    })


@login_required
@papel_required('rh', 'dp')
def editar_horario_view(request, horario_id):
    horario = get_object_or_404(Horario, id=horario_id)

    if request.method == 'POST':
        form = HorarioForm(request.POST, instance=horario)
        formset = HorarioDiaFormSet(request.POST, instance=horario)
        if form.is_valid() and formset.is_valid():
            form.save()
            formset.save()
            messages.success(request, f'Horário {horario.numero} atualizado com sucesso.')
            return redirect('ponto:listar_horarios')
    else:
        form = HorarioForm(instance=horario)
        initial = DIAS_SEMANA_INICIAIS if not horario.dias.exists() else None
        formset = HorarioDiaFormSet(instance=horario, initial=initial)

    # O horário não guarda histórico: o espelho de qualquer dia é calculado com
    # os horários atuais. Quem usa ou já usou este horário tem os dias passados
    # recalculados se ele for alterado -- a tela avisa antes de salvar.
    pessoas_vinculadas = FuncionarioJornada.objects.filter(horario=horario).values('funcionario').distinct().count()

    return render(request, 'ponto/form_horario.html', {
        'form': form, 'formset': formset, 'horario': horario, 'dias_com_forms': _dias_com_forms(formset),
        'pessoas_vinculadas': pessoas_vinculadas,
    })


@login_required
@papel_required('rh', 'dp')
@require_POST
def excluir_horario_view(request, horario_id):
    horario = get_object_or_404(Horario, id=horario_id)
    numero = horario.numero
    horario.delete()
    messages.success(request, f'Horário {numero} excluído.')
    return redirect('ponto:listar_horarios')


@login_required
@papel_required('rh', 'dp', 'gestor')
def ajustar_marcacao_view(request, funcionario_id, data):
    """
    Lançamento manual de uma marcação (batida esquecida ou correção de uma
    batida errada), a partir de um clique num Entrada/Saída do espelho de
    Cálculo. Nunca mexe na MarcacaoRelogio original -- só cria um AjustePonto
    que o motor de cálculo passa a considerar no lugar dela (ou a mais, se
    for uma batida que faltou por completo).

    A `data` da URL é a linha do espelho (dia em que o turno começou) e só
    serve de sugestão: o ajuste guarda a data e a hora REAIS da batida, que o
    RH confirma ou troca no formulário. O gestor lança do mesmo jeito, só
    para a equipe dele, e o lançamento espera a aprovação do RH.
    """
    funcionario = get_object_or_404(_funcionarios_permitidos(request), id=funcionario_id)
    data_convertida = date.fromisoformat(data)

    marcacao_original = None
    marcacao_original_id = request.GET.get('marcacao_original') or request.POST.get('marcacao_original')
    if marcacao_original_id:
        marcacao_original = get_object_or_404(MarcacaoRelogio, id=marcacao_original_id, funcionario=funcionario)

    voltar = request.GET.get('voltar') or request.POST.get('voltar')
    url_voltar = voltar if voltar and url_has_allowed_host_and_scheme(
        voltar, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ) else f"{reverse('ponto:listar_calculo')}?funcionario={funcionario.id}"
    bloqueio = _bloqueio_se_nao_altera(request, funcionario, url_voltar)
    if bloqueio:
        return bloqueio

    if request.method == 'POST':
        form = AjustarMarcacaoForm(request.POST)
        if form.is_valid():
            ajuste = form.save(commit=False)
            ajuste.funcionario = funcionario
            ajuste.marcacao_original = marcacao_original

            ja_existe_aprovado = AjustePonto.objects.filter(
                funcionario=funcionario, data=ajuste.data, tipo_evento=ajuste.tipo_evento, status='aprovado',
            ).exists()
            if ja_existe_aprovado:
                messages.error(
                    request,
                    f'Já existe um ajuste aprovado pra {funcionario.nome} em {ajuste.data.strftime("%d/%m/%Y")} '
                    f'({ajuste.get_tipo_evento_display()}). Corrija ou remova o ajuste existente antes de lançar outro.',
                )
                return redirect(url_voltar)

            momento = timezone.make_aware(datetime.combine(ajuste.data, ajuste.horario_ajustado))
            if edicao_espelho.ja_existe_batida(
                funcionario, momento, ignorar_marcacoes=[marcacao_original.id] if marcacao_original else (),
            ):
                messages.error(request, edicao_espelho.mensagem_horario_repetido(momento))
                return redirect(url_voltar)

            # A linha do espelho e a data real podem cair em meses diferentes (saída da madrugada do dia 1º).
            bloqueio = edicao_espelho.bloqueio_de_mes_fechado(data_convertida, ajuste.data)
            if bloqueio:
                messages.error(request, bloqueio)
                return redirect(url_voltar)

            chave = f'batida:l:{ajuste.data:%Y-%m-%d}:{ajuste.tipo_evento}'
            evento = None
            if marcacao_original:
                evento = _Evento(momento=marcacao_original.momento, manual=False, marcacao_id=marcacao_original.id)
                chave = edicao_espelho.chave_da_caixa(evento, data_convertida, None)
            if aprovacao.precisa_do_rh(request.user):
                aprovacao.registrar_batida(
                    request.user, funcionario,
                    edicao_espelho.Operacao('lancar', evento, ajuste.tipo_evento, momento),
                    ajuste.motivo[:500], dia=data_convertida, chave=chave,
                )
                messages.success(
                    request,
                    f'Ajuste de ponto de {funcionario.nome} enviado ao RH: {ajuste.get_tipo_evento_display()} às '
                    f'{ajuste.horario_ajustado:%H:%M} de {ajuste.data:%d/%m/%Y}. Só vale depois da aprovação.',
                )
                return redirect(url_voltar)
            aprovacao.superar(funcionario, [chave], request.user)

            # Lançado direto pelo RH/DP: já sai aprovado, sem passar por fila.
            # Quem lançou fica em `analisado_por`.
            ajuste.usuario = request.user
            ajuste.status = 'aprovado'
            ajuste.solicitado_por = request.user
            ajuste.analisado_por = request.user
            ajuste.analisado_em = timezone.now()
            ajuste.save()
            # Diz exatamente o que foi gravado, pro RH conferir a data na hora.
            messages.success(
                request,
                f'Ajuste de ponto de {funcionario.nome} registrado: {ajuste.get_tipo_evento_display()} às '
                f'{ajuste.horario_ajustado.strftime("%H:%M")} de {ajuste.data.strftime("%d/%m/%Y")}.',
            )
            return redirect(url_voltar)
    else:
        inicial = {'tipo_evento': request.GET.get('tipo') or 'entrada', 'data': data_convertida}
        if marcacao_original:
            momento_original = timezone.localtime(marcacao_original.momento)
            inicial['data'] = momento_original.date()
            inicial['horario_ajustado'] = momento_original.time()
        form = AjustarMarcacaoForm(initial=inicial)

    return render(request, 'ponto/form_ajuste.html', {
        'form': form,
        'funcionario': funcionario,
        'data': data_convertida,
        'marcacao_original': marcacao_original,
        'voltar': url_voltar,
    })


def _periodo_do_espelho(request, hoje):
    """Período da URL; data malformada volta para o padrão (dia 1º do mês até hoje) com aviso, sem erro 500."""
    padrao = (hoje.replace(day=1), hoje)
    try:
        return (
            date.fromisoformat(request.GET.get('data_inicio') or padrao[0].isoformat()),
            date.fromisoformat(request.GET.get('data_fim') or padrao[1].isoformat()),
        )
    except ValueError:
        messages.warning(request, 'Data inválida no endereço: mostrando do dia 1º do mês até hoje.')
        return padrao


@login_required
@papel_required('rh', 'dp', 'gestor')
def listar_calculo_view(request):
    usuario = request.user.usuario
    hoje = timezone.now().date()
    data_inicio, data_fim = _periodo_do_espelho(request, hoje)
    # Acima de 5 anos não calcula (nem o funcionário, nem o setor): avisa e deixa as datas para ajustar.
    periodo_ok = not periodo_longo_demais(data_inicio, data_fim)
    if not periodo_ok:
        messages.error(request, MENSAGEM_PERIODO_LONGO)

    funcionario_id = request.GET.get('funcionario')
    funcionario = None
    resultado = None
    valores = None
    jornada_vigente = None
    atestados = []
    justificativas_do_periodo = []
    numeros_dos_pares = []
    alteracoes_pendentes = []
    extras = {'do_rh': set()}
    meses_fechados = set()

    filtro = request.GET.get('filtro') or 'funcionario'
    if funcionario_id and filtro == 'funcionario' and periodo_ok:
        funcionario = get_object_or_404(usuario.funcionarios_que_opera(), id=funcionario_id)
        resultado = calcular_periodo(funcionario, data_inicio, data_fim)
        valores = valores_do_periodo(resultado['totais'], funcionario.salario)
        jornada_vigente = FuncionarioJornada.vigente_em(funcionario, data_fim)
        # Atestados que tocam o período: é o abono dos dias (sem falta, sem perder a assiduidade).
        atestados = funcionario.atestados.filter(data_inicio__lte=data_fim, data_fim__gte=data_inicio).select_related(
            'lancado_por__usuario__funcionario',
        )
        # Afastamento, férias, licença, suspensão... lançados em massa na aba Justificativas do fechamento.
        justificativas_do_periodo = funcionario.periodos_justificados.filter(
            data_inicio__lte=data_fim, data_fim__gte=data_inicio,
        ).select_related('justificativa').order_by('data_inicio')
        numeros_dos_pares = list(range(1, resultado['pares_no_periodo'] + 1))
        # Caixas de texto das batidas; depois de um "Salvar" com erro, voltam com o que foi digitado.
        digitados = request.session.pop(_chave_digitados(funcionario), {})
        alteracoes_pendentes = list(aprovacao.pendentes_do_periodo(funcionario, data_inicio, data_fim))
        for alteracao in alteracoes_pendentes:
            alteracao.quem = _nome_de_quem_lancou(alteracao.solicitado_por)
        extras = _situacao_das_caixas(request, funcionario, alteracoes_pendentes)
        meses_fechados = _meses_fechados(data_inicio, data_fim)
        excluidas = edicao_espelho.batidas_excluidas(funcionario, data_inicio, data_fim)
        for dia in resultado['dias']:
            dia['excluidas'] = excluidas.get(dia['data'], [])
            dia['mes_fechado'] = dia['data'].replace(day=1) in meses_fechados
            dia['celulas'] = edicao_espelho.celulas_do_dia(
                dia, digitados, mes_fechado=dia['mes_fechado'], **extras,
            )
        for item in resultado['totais']['trocas_de_dia']:
            item['troca'].lancado_por_nome = _nome_de_quem_lancou(item['troca'].lancado_por)

    # Miniatura do horário (Seg a Dom) da jornada e de qualquer horário escolhido
    # em "Nova jornada", e a janela "Novo horário" (cadastrar horário é do DP/RH,
    # como em Horários e Feriados). Voltando dela, o horário criado já vem
    # escolhido em "Nova jornada" (`novo_horario`).
    miniaturas = []
    novo_horario = None
    novo_horario_form = None
    novo_horario_grade = None
    pode_criar_horario = usuario.eh_dp_ou_rh()
    if funcionario:
        miniaturas = miniatura_horario.miniaturas()
        novo_horario_id = request.GET.get('novo_horario') or ''
        if re.fullmatch(r'[0-9]{1,9}', novo_horario_id):
            novo_horario = Horario.objects.filter(id=novo_horario_id).first()
        if pode_criar_horario:
            novo_horario_form = HorarioForm(
                initial={'numero': miniatura_horario.proximo_numero()}, auto_id='novo_horario_%s',
            )
            formset = HorarioDiaFormSet(initial=DIAS_SEMANA_INICIAIS)
            novo_horario_grade = {
                'management_form': formset.management_form,
                'dias': [
                    {
                        'nome': nome,
                        'sigla': nome[:3],
                        'dia_semana': dia_form['dia_semana'],
                        'campos': [
                            {'nome': dia_form[campo].html_name, 'rotulo': f'{rotulo} de {nome.lower()}'}
                            for campo, rotulo in zip(miniatura_horario.CAMPOS_DO_DIA, miniatura_horario.ROTULOS_DOS_CAMPOS)
                        ],
                    }
                    for nome, dia_form in _dias_com_forms(formset)
                ],
            }

    # O filtro da tela serve aos dois botões: Calcular (este espelho na tela) e
    # Gerar PDF (o mesmo funcionário, ou o setor inteiro -- ver exportar_espelho_view).
    filtro_form = ExportarEspelhoForm(usuario=usuario, initial={
        'data_inicio': data_inicio, 'data_fim': data_fim, 'filtro': filtro,
        'funcionario': funcionario_id or None, 'setor': request.GET.get('setor') or None,
    })

    # Setor: a mesma tela de ajuste, mas um dia por "página", com todos do setor.
    setor_id = request.GET.get('setor')
    espelho_setor = None
    if filtro == 'setor' and setor_id and data_inicio <= data_fim and periodo_ok:
        setor = get_object_or_404(filtro_form.fields['setor'].queryset, id=setor_id)
        dia = min(max(_data_do_get(request, 'dia', data_inicio), data_inicio), data_fim)
        espelho_setor = _espelho_do_setor_no_dia(request, setor, dia, data_inicio, data_fim)
    return render(request, 'ponto/calculo.html', {
        'filtro_form': filtro_form,
        'funcionarios_busca': [
            {
                'id': f.id, 'nome': f.nome if f.status != 'inativo' else f'{f.nome} (inativo)',
                'matricula': f.matricula or '', 'cpf': f.cpf or '',
            }
            for f in filtro_form.fields['funcionario'].queryset.only('id', 'nome', 'matricula', 'cpf', 'status')
        ],
        'funcionario': funcionario,
        'funcionario_id': funcionario_id or '',
        'data_inicio': data_inicio.isoformat(),
        'data_fim': data_fim.isoformat(),
        'resultado': resultado,
        'valores': valores,
        'jornada_vigente': jornada_vigente,
        'jornada_form': FuncionarioJornadaForm(initial={'horario': novo_horario} if novo_horario else None),
        'miniaturas': miniaturas,
        'novo_horario': novo_horario,
        'pode_criar_horario': pode_criar_horario,
        'novo_horario_form': novo_horario_form,
        'novo_horario_grade': novo_horario_grade,
        'atestados': atestados,
        'justificativas_do_periodo': justificativas_do_periodo,
        'atestado_form': AtestadoForm(auto_id='atestado_%s', funcionario=funcionario),  # a jornada também tem `data_inicio`
        'abono_form': AbonoHorasForm(auto_id='abono_%s'),
        'troca_form': TrocaDeDiaForm(auto_id='troca_%s'),
        'compensar_extras': resultado and compensar_extras.contexto_do_espelho(
            request, funcionario, resultado, meses_fechados,
        ),
        'numeros_dos_pares': numeros_dos_pares,
        'pode_alterar': bool(funcionario) and usuario.pode_alterar_ponto_e_folha_de(funcionario),
        'motivo_padrao': edicao_espelho.MOTIVO_PADRAO,
        'espelho_setor': espelho_setor,
        'alteracoes_pendentes': alteracoes_pendentes,
        'depende_do_rh': aprovacao.precisa_do_rh(request.user),
        'ajustes_do_rh': extras['do_rh'],
        'tem_mes_fechado': bool(meses_fechados),
    })


def _situacao_das_caixas(request, funcionario, pendentes):
    """Para `edicao_espelho.celulas_do_dia`: o que espera o RH e o que o gestor não pode mudar."""
    return {
        'pendentes': {alteracao.chave: alteracao for alteracao in pendentes},
        'do_rh': aprovacao.ajustes_do_rh(funcionario) if aprovacao.precisa_do_rh(request.user) else set(),
    }


def _meses_fechados(data_inicio, data_fim):
    """Competências (dia 1º) com a folha fechada no período: nelas o espelho é só leitura."""
    return set(competencias_fechadas((data_inicio, data_fim)).values_list('competencia', flat=True))


def _chave_digitados(funcionario):
    return f'espelho_digitado_{funcionario.id}'


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def salvar_espelho_view(request, funcionario_id):
    """
    "Salvar" do Espelho dia a dia: grava de uma vez todas as batidas digitadas
    (ver `edicao_espelho`). Com erro, nada é gravado e o que foi digitado volta
    para a tela.
    """
    funcionario = get_object_or_404(_funcionarios_permitidos(request), id=funcionario_id)
    voltar = request.POST.get('proxima')
    if not (voltar and url_has_allowed_host_and_scheme(voltar, allowed_hosts={request.get_host()}, require_https=request.is_secure())):
        voltar = f"{reverse('ponto:listar_calculo')}?funcionario={funcionario.id}"
    bloqueio = _bloqueio_se_nao_altera(request, funcionario, voltar)
    if bloqueio:
        return bloqueio

    para_gestor = aprovacao.precisa_do_rh(request.user)
    operacoes, erros = edicao_espelho.conferir_batidas(funcionario, request.POST, traz_a_mais=not para_gestor)
    if para_gestor and not erros:
        erros = aprovacao.erros_de_batida_do_rh(funcionario, operacoes)
    if not erros:
        with transaction.atomic():
            aprovacao.salvar_batidas(request.user, funcionario, operacoes, request.POST.get('motivo', '')[:500])
    salvas = len(operacoes)
    if erros:
        request.session[_chave_digitados(funcionario)] = {
            chave: valor for chave, valor in request.POST.items() if chave.startswith('b_')
        }
        for erro in erros:
            messages.error(request, erro)
        messages.error(request, 'Nada foi salvo. O que você digitou continua na tela: corrija e salve de novo.')
    elif salvas and para_gestor:
        messages.success(
            request,
            f'{salvas} alteraç{"ões" if salvas > 1 else "ão"} de batida de {funcionario.nome} '
            f'enviada{"s" if salvas > 1 else ""} ao RH. Só vale{"m" if salvas > 1 else ""} depois da aprovação.',
        )
    elif salvas:
        messages.success(
            request,
            f'{salvas} alteraç{"ões" if salvas > 1 else "ão"} de batida salva{"s" if salvas > 1 else ""} '
            f'no ponto de {funcionario.nome}.',
        )
    else:
        messages.warning(request, 'Nenhuma batida foi alterada.')
    return redirect(voltar)


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def excluir_ajuste_view(request, ajuste_id):
    """Lixeira das batidas "a mais" do espelho: exclui um lançamento manual, que não tem caixa para apagar."""
    ajuste = get_object_or_404(
        AjustePonto, id=ajuste_id, status='aprovado', funcionario__in=_funcionarios_permitidos(request),
    )
    voltar = request.POST.get('proxima')
    if not (voltar and url_has_allowed_host_and_scheme(voltar, allowed_hosts={request.get_host()}, require_https=request.is_secure())):
        voltar = f"{reverse('ponto:listar_calculo')}?funcionario={ajuste.funcionario_id}"
    bloqueio = _bloqueio_se_nao_altera(request, ajuste.funcionario, voltar)
    if bloqueio:
        return bloqueio
    dia = edicao_espelho.dia_do_espelho(ajuste.funcionario, ajuste.data, ajuste.tipo_evento, ajuste_id=ajuste.id)
    fechado = edicao_espelho.bloqueio_de_mes_fechado(dia)
    if fechado:
        messages.error(request, fechado)
        return redirect(voltar)
    momento = timezone.make_aware(datetime.combine(ajuste.data, ajuste.horario_ajustado))
    operacao = edicao_espelho.Operacao(
        'remover', _Evento(momento=momento, manual=True, ajuste_id=ajuste.id), None, None, dia,
    )
    if aprovacao.precisa_do_rh(request.user):
        erros = aprovacao.erros_de_batida_do_rh(ajuste.funcionario, [operacao])
        if erros:
            messages.error(request, erros[0])
        else:
            aprovacao.registrar_batida(request.user, ajuste.funcionario, operacao)
            messages.success(
                request,
                f'Exclusão do lançamento das {ajuste.horario_ajustado:%H:%M} de {ajuste.data:%d/%m/%Y} enviada ao RH. '
                'Só vale depois da aprovação.',
            )
        return redirect(voltar)
    with transaction.atomic():
        aprovacao.salvar_batidas(request.user, ajuste.funcionario, [operacao])
    messages.success(
        request,
        f'Lançamento das {ajuste.horario_ajustado:%H:%M} de {ajuste.data:%d/%m/%Y} excluído do ponto de {ajuste.funcionario.nome}.',
    )
    return redirect(voltar)


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def excluir_batida_view(request, marcacao_id, data):
    """
    Lixeira de uma batida do relógio em "a mais", que não tem caixa para apagar.
    `data` é a linha do espelho. A do gestor espera o RH, como no Salvar.
    """
    marcacao = get_object_or_404(MarcacaoRelogio, id=marcacao_id, funcionario__in=_funcionarios_permitidos(request))
    funcionario = marcacao.funcionario
    espelho = f"{reverse('ponto:listar_calculo')}?funcionario={funcionario.id}"
    bloqueio = _bloqueio_se_nao_altera(request, funcionario, espelho)
    if bloqueio:
        return bloqueio
    try:
        dia = date.fromisoformat(data)
    except ValueError:
        raise Http404
    fechado = edicao_espelho.bloqueio_de_mes_fechado(dia)
    if fechado:
        messages.error(request, fechado)
        return _voltar_para(request, espelho)
    eventos = calcular_periodo(funcionario, dia, dia)['dias'][0]['marcacoes']
    evento = next((evento for evento in eventos if evento.marcacao_id == marcacao.id), None)
    if evento is None:
        messages.error(request, 'Esta batida não está mais neste dia do espelho. Confira e tente de novo.')
        return _voltar_para(request, espelho)
    with transaction.atomic():
        aprovacao.salvar_batidas(request.user, funcionario, [edicao_espelho.Operacao('remover', evento, None, None, dia)])
    batida = f'a batida das {timezone.localtime(marcacao.momento):%H:%M} de {dia:%d/%m/%Y}'
    if aprovacao.precisa_do_rh(request.user):
        messages.success(request, f'Pedido para excluir {batida} enviado ao RH. Só vale depois da aprovação.')
    else:
        messages.success(request, f'Você excluiu {batida} do ponto de {funcionario.nome}.')
    return _voltar_para(request, espelho)


@login_required
@papel_required('rh', 'dp')
@require_POST
def restaurar_batida_view(request, exclusao_id):
    """Só DP/RH: a batida do relógio excluída no espelho volta a contar."""
    exclusao = get_object_or_404(
        BatidaExcluida.objects.select_related('marcacao__funcionario'),
        id=exclusao_id, marcacao__funcionario__in=_funcionarios_permitidos(request),
    )
    marcacao = exclusao.marcacao
    funcionario = marcacao.funcionario
    espelho = f"{reverse('ponto:listar_calculo')}?funcionario={funcionario.id}"
    bloqueio = _bloqueio_se_nao_altera(request, funcionario, espelho)
    if bloqueio:
        return bloqueio
    fechado = edicao_espelho.bloqueio_de_mes_fechado(exclusao.data)
    if fechado:
        messages.error(request, fechado)
    elif edicao_espelho.ja_existe_batida(funcionario, marcacao.momento):
        messages.error(request, edicao_espelho.mensagem_horario_repetido(marcacao.momento))
    else:
        exclusao.delete()
        messages.success(
            request,
            f'A batida das {timezone.localtime(marcacao.momento):%H:%M} de {exclusao.data:%d/%m/%Y} '
            f'voltou para o ponto de {funcionario.nome}.',
        )
    return _voltar_para(request, espelho)


def _chave_digitados_setor(setor):
    return f'espelho_setor_digitado_{setor.id}'


_PREFIXO_DE_FUNCIONARIO = re.compile(r'^f(\d+)_b_')


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def salvar_espelho_setor_view(request, setor_id):
    """
    "Salvar" do espelho do setor (um dia, várias pessoas): confere as caixas de
    todo mundo e só grava se ninguém tiver erro (ver `edicao_espelho`).
    """
    usuario = request.user.usuario
    setor = get_object_or_404(ExportarEspelhoForm(usuario=usuario).fields['setor'].queryset, id=setor_id)
    voltar = request.POST.get('proxima')
    if not (voltar and url_has_allowed_host_and_scheme(voltar, allowed_hosts={request.get_host()}, require_https=request.is_secure())):
        voltar = f"{reverse('ponto:listar_calculo')}?filtro=setor&setor={setor.id}"

    _salvar_batidas_de_varios(request, usuario.funcionarios_que_opera(), _chave_digitados_setor(setor))
    return redirect(voltar)


def _salvar_batidas_de_varios(request, permitidos, chave_digitados):
    """
    As caixas de várias pessoas (só de `permitidos`): grava todo mundo ou, com
    qualquer erro, ninguém -- o digitado volta para a tela por `chave_digitados`.
    """
    usuario = request.user.usuario
    ids = {int(m[1]) for m in map(_PREFIXO_DE_FUNCIONARIO.match, request.POST) if m}
    pessoas = list(usuario.funcionarios_que_altera().filter(
        id__in=permitidos.filter(id__in=ids).values('id'),
    ).order_by('nome'))
    erros = []
    if len(pessoas) != len(ids):
        erros.append(MENSAGEM_ALTERACAO_RESTRITA)
    para_gestor = aprovacao.precisa_do_rh(request.user)
    conferidos = []
    for funcionario in pessoas:
        operacoes, erros_da_pessoa = edicao_espelho.conferir_batidas(
            funcionario, request.POST, edicao_espelho.prefixo_do_funcionario(funcionario), traz_a_mais=not para_gestor,
        )
        if para_gestor:
            erros_da_pessoa = erros_da_pessoa + aprovacao.erros_de_batida_do_rh(funcionario, operacoes)
        erros += [f'{funcionario.nome} — {erro}' for erro in erros_da_pessoa]
        if operacoes:
            conferidos.append((funcionario, operacoes))

    if erros:
        request.session[chave_digitados] = {
            chave: valor for chave, valor in request.POST.items() if _PREFIXO_DE_FUNCIONARIO.match(chave)
        }
        for erro in erros:
            messages.error(request, erro)
        messages.error(request, 'Nada foi salvo. O que você digitou continua na tela: corrija e salve de novo.')
    elif conferidos:
        motivo = request.POST.get('motivo', '')[:500]
        with transaction.atomic():
            for funcionario, operacoes in conferidos:
                aprovacao.salvar_batidas(request.user, funcionario, operacoes, motivo)
        total = sum(len(operacoes) for _, operacoes in conferidos)
        feito = 'enviada' if para_gestor else 'salva'
        messages.success(
            request,
            f'{total} alteraç{"ões" if total > 1 else "ão"} de batida {feito}{"s" if total > 1 else ""} '
            f'({len(conferidos)} pessoa{"s" if len(conferidos) > 1 else ""})'
            + (' ao RH. Só valem depois da aprovação.' if para_gestor else '.'),
        )
    else:
        messages.warning(request, 'Nenhuma batida foi alterada.')


def _nome_de_quem_lancou(user):
    if user is None:
        return ''
    funcionario = getattr(getattr(user, 'usuario', None), 'funcionario', None)
    return funcionario.nome if funcionario else user.username


# Um setor de 40 pessoas num mês dá 30 "páginas"; acima disso a fileira de dias fica comprida demais.
MAX_DIAS_ESPELHO_SETOR = 62


def _atestados_enviados(pessoas):
    """{funcionario_id: [atestados que a pessoa enviou e o RH validou]}, para reaproveitar em "Lançar atestado"."""
    enviados = defaultdict(list)
    for documento in Documento.atestados_validados(pessoas.values('id')):
        enviados[documento.funcionario_id].append(documento)
    return enviados


def _espelho_de_varios_no_dia(request, pessoas, dia, chave_digitados):
    """As batidas de `pessoas` num dia, em caixas, para `ponto/_espelho_setor_dia.html`."""
    hoje = timezone.localdate()
    alteraveis = set(
        request.user.usuario.funcionarios_que_altera().filter(id__in=pessoas.values('id')).values_list('id', flat=True)
    )
    # Depois de um "Salvar" com erro, as caixas voltam com o que foi digitado.
    digitados = request.session.pop(chave_digitados, {})
    mes_fechado = bool(_meses_fechados(dia, dia))
    atestados_enviados = _atestados_enviados(pessoas)
    linhas = []
    for funcionario in pessoas:
        extras = _situacao_das_caixas(request, funcionario, aprovacao.pendentes_do_periodo(funcionario, dia, dia))
        resultado_dia = calcular_periodo(funcionario, dia, dia)['dias'][0]
        resultado_dia['excluidas'] = edicao_espelho.batidas_excluidas(funcionario, dia, dia).get(dia, [])
        texto, cor, _ = situacao_do_dia(resultado_dia, hoje)
        if resultado_dia['dia_falta']:
            texto = 'Dia falta'
        linhas.append({
            'funcionario': funcionario,
            'dia': resultado_dia,
            'situacao': texto,
            'cor': cor,
            # Abono por atestado só faz sentido em dia de trabalho ainda não abonado. No
            # dia da suspensão (justificativa que não abona) o atestado não valeria.
            'atestados_enviados': atestados_enviados.get(funcionario.id, []),
            'pode_abonar': (
                not mes_fechado and bool(resultado_dia['segundos_esperados']) and not resultado_dia['atestado']
                and not resultado_dia['justificativa']
            ),
            'pode_trocar': (
                bool(resultado_dia['segundos_esperados']) and not resultado_dia['troca']
                and not resultado_dia['compensacao_extras']
            ),
            'pode_alterar': funcionario.id in alteraveis,
            'celulas': edicao_espelho.celulas_do_dia(
                resultado_dia, digitados, edicao_espelho.prefixo_do_funcionario(funcionario),
                mes_fechado=mes_fechado, **extras,
            ),
            'ajustes_do_rh': extras['do_rh'],
            'outras_pendentes': [
                alteracao for alteracao in extras['pendentes'].values()
                if alteracao.tipo != 'batida' or alteracao.chave.startswith('batida:l:')
            ],
        })
    return {
        'dia': dia,
        'mes_fechado': mes_fechado,
        'linhas': linhas,
        'numeros_dos_pares': range(1, MAX_PARES_EXIBIDOS + 1),
        'algum_alteravel': bool(alteraveis),
        'motivo_padrao': edicao_espelho.MOTIVO_PADRAO,
        'pendencias': sum(1 for linha in linhas if linha['cor'] in ('pendente', 'rejeitado')),
    }


def _espelho_do_setor_no_dia(request, setor, dia, data_inicio, data_fim):
    """
    Batidas de um dia de todos do setor que batem ponto (os mesmos do PDF do
    setor), para o RH corrigir pessoa por pessoa sem trocar de funcionário. Só
    o dia escolhido é calculado: o período inteiro é só a navegação entre dias.
    O gestor vê só quem é da equipe dele.
    """
    pessoas = espelho_pdf.funcionarios_do_setor(setor).filter(
        id__in=request.user.usuario.funcionarios_que_opera().values('id'),
    )

    def url_do_dia(outro_dia):
        parametros = request.GET.copy()
        parametros['dia'] = outro_dia.isoformat()
        return f"{reverse('ponto:listar_calculo')}?{parametros.urlencode()}"

    total_dias = (data_fim - data_inicio).days + 1
    dias = []
    if total_dias <= MAX_DIAS_ESPELHO_SETOR:
        dias = [
            {'data': d, 'url': url_do_dia(d), 'atual': d == dia}
            for d in (data_inicio + timedelta(days=n) for n in range(total_dias))
        ]
    anterior = dia - timedelta(days=1)
    seguinte = dia + timedelta(days=1)
    return {
        **_espelho_de_varios_no_dia(request, pessoas, dia, _chave_digitados_setor(setor)),
        'setor': setor,
        'titulo': setor.nome,
        'url_salvar': reverse('ponto:salvar_espelho_setor', args=[setor.id]),
        'dias': dias,
        'url_anterior': url_do_dia(anterior) if anterior >= data_inicio else None,
        'url_seguinte': url_do_dia(seguinte) if seguinte <= data_fim else None,
        'posicao': (dia - data_inicio).days + 1,
        'total_dias': total_dias,
    }


@login_required
@papel_required('rh', 'dp', 'gestor')
def exportar_espelho_view(request):
    """
    Espelho de ponto em PDF de um funcionário ou do setor inteiro, no período
    escolhido -- o botão Gerar PDF da tela Espelho e cálculo, que abre o
    arquivo em outra aba (para imprimir ou baixar). Com o filtro incompleto,
    volta para a tela com o motivo.
    """
    form = ExportarEspelhoForm(request.GET, usuario=request.user.usuario)
    if form.is_valid():
        dados = form.cleaned_data
        try:
            gerado_por = request.user.usuario.funcionario.nome
        except Usuario.DoesNotExist:
            gerado_por = request.user.get_username()
        pdf = espelho_pdf.gerar_pdf(dados['funcionarios'], dados['data_inicio'], dados['data_fim'], gerado_por)
        if pdf is not None:
            alvo = dados['setor'].nome if dados['filtro'] == 'setor' else dados['funcionario'].nome
            nome = f'espelho_ponto_{slugify(alvo)}_{dados["data_inicio"]:%d-%m-%Y}_a_{dados["data_fim"]:%d-%m-%Y}.pdf'
            resposta = HttpResponse(pdf, content_type='application/pdf')
            resposta['Content-Disposition'] = f'inline; filename="{nome}"'
            return resposta
        messages.error(request, 'Não foi possível gerar o PDF. Tente novamente.')
    else:
        # O aviso de período longo a própria tela mostra ao voltar -- sem repetir aqui.
        erros = [erro for lista in form.errors.values() for erro in lista if erro != MENSAGEM_PERIODO_LONGO]
        if erros:
            messages.error(request, 'Não foi possível gerar o PDF: ' + ' '.join(erros))
    return redirect(f"{reverse('ponto:listar_calculo')}?{request.GET.urlencode()}")


@login_required
@papel_required('rh', 'dp', 'gestor')
def atribuir_jornada_view(request, funcionario_id):
    funcionario = get_object_or_404(_funcionarios_permitidos(request), id=funcionario_id)
    bloqueio = _bloqueio_se_nao_altera(request, funcionario, f"{reverse('ponto:listar_calculo')}?funcionario={funcionario.id}")
    if bloqueio:
        return bloqueio

    if request.method == 'POST':
        form = FuncionarioJornadaForm(request.POST)
        if form.is_valid():
            data_inicio = form.cleaned_data['data_inicio']
            horario = form.cleaned_data['horario']
            data_formatada = data_inicio.strftime('%d/%m/%Y')
            chave = f'jornada:{data_inicio:%Y-%m-%d}'
            if aprovacao.precisa_do_rh(request.user):
                vigente = FuncionarioJornada.vigente_em(funcionario, data_inicio)
                aprovacao.registrar(
                    request.user, 'jornada', funcionario, chave, f'Jornada a partir de {data_formatada}',
                    valor_anterior=str(vigente.horario) if vigente else 'sem jornada', valor_novo=str(horario),
                    data_inicio=data_inicio, dados={'horario_id': horario.id},
                )
                messages.success(
                    request,
                    f'Jornada de {funcionario.nome} a partir de {data_formatada} (horário {horario}) enviada ao RH. '
                    'Só vale depois da aprovação.',
                )
                return _depois_da_jornada(request, funcionario)
            aprovacao.superar(funcionario, [chave], request.user)
            # Só pode haver uma jornada por funcionário por data (constraint do
            # model). Mandar a mesma data de novo é o jeito de corrigir um horário
            # escolhido errado: troca o horário daquela jornada em vez de dar erro.
            # `get_or_create` também segura o clique duplo no botão.
            jornada, criada = FuncionarioJornada.objects.get_or_create(
                funcionario=funcionario, data_inicio=data_inicio, defaults={'horario': horario},
            )
            if criada:
                messages.success(request, f'Jornada de {funcionario.nome} definida a partir de {data_formatada}: horário {horario}.')
            elif jornada.horario_id == horario.id:
                messages.success(request, f'A jornada de {funcionario.nome} a partir de {data_formatada} já era o horário {horario}. Nada mudou.')
            else:
                anterior = jornada.horario
                jornada.horario = horario
                jornada.save(update_fields=['horario'])
                messages.success(
                    request,
                    f'Jornada de {funcionario.nome} a partir de {data_formatada}: horário trocado de {anterior} para {horario}.',
                )
        else:
            messages.error(request, 'Não foi possível salvar: confira o horário e a data informados.')

    return _depois_da_jornada(request, funcionario)


def _depois_da_jornada(request, funcionario):
    proxima = request.POST.get('proxima')
    if proxima and url_has_allowed_host_and_scheme(proxima, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(proxima)

    url = f"{reverse('ponto:listar_calculo')}?funcionario={funcionario.id}"
    data_inicio = request.POST.get('data_inicio')
    data_fim = request.POST.get('data_fim')
    if data_inicio and data_fim:
        url += f'&data_inicio={data_inicio}&data_fim={data_fim}'

    return redirect(url)


@login_required
@papel_required('rh', 'dp')
def listar_feriados_view(request):
    return render(request, 'ponto/listar_feriados.html', {'feriados': Feriado.objects.all()})


@login_required
@papel_required('rh', 'dp')
def cadastrar_feriado_view(request):
    if request.method == 'POST':
        form = FeriadoForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Feriado cadastrado com sucesso.')
            return redirect('ponto:listar_horarios')
    else:
        form = FeriadoForm()

    return render(request, 'ponto/form_feriado.html', {'form': form})


@login_required
@papel_required('rh', 'dp')
@require_POST
def excluir_feriado_view(request, feriado_id):
    feriado = get_object_or_404(Feriado, id=feriado_id)
    feriado.delete()
    messages.success(request, 'Feriado excluído.')
    return redirect('ponto:listar_horarios')


# ---------- Colaborador: Meu Ponto ----------
# Sem @papel_required de propósito -- é autoatendimento igual meu_perfil_view/
# solicitar_ferias_view em funcionarios/views.py, disponível pra qualquer
# Usuario que bate ponto (RH e DP também batem). Gestor não: todo gerente tem
# cargo de confiança e não registra ponto, então ele cai no ponto da equipe.

def _eh_gestor(request):
    try:
        return request.user.usuario.papel == 'gestor'
    except Usuario.DoesNotExist:
        return False


def _periodo_meu_ponto(request):
    hoje = timezone.now().date()
    data_fim = min(_data_do_get(request, 'data_fim', hoje), hoje)
    data_inicio = _data_do_get(request, 'data_inicio', data_fim - timedelta(days=JANELA_MEU_PONTO_DIAS - 1))
    if data_inicio > data_fim:
        data_inicio = data_fim - timedelta(days=JANELA_MEU_PONTO_DIAS - 1)
    if (data_fim - data_inicio).days > JANELA_MEU_PONTO_MAXIMA_DIAS:
        data_inicio = data_fim - timedelta(days=JANELA_MEU_PONTO_MAXIMA_DIAS)
    return hoje, data_inicio, data_fim


def _navegacao_periodo(data_inicio, data_fim, hoje):
    periodo_anterior = {
        'data_inicio': (data_inicio - timedelta(days=JANELA_MEU_PONTO_DIAS)).isoformat(),
        'data_fim': (data_inicio - timedelta(days=1)).isoformat(),
    }
    periodo_seguinte = None
    if data_fim < hoje:
        nova_data_inicio = data_fim + timedelta(days=1)
        periodo_seguinte = {
            'data_inicio': nova_data_inicio.isoformat(),
            'data_fim': min(nova_data_inicio + timedelta(days=JANELA_MEU_PONTO_DIAS - 1), hoje).isoformat(),
        }
    return {'periodo_anterior': periodo_anterior, 'periodo_seguinte': periodo_seguinte}


@login_required
def meu_ponto_view(request):
    if _eh_gestor(request):
        return redirect('ponto:ponto_equipe')
    try:
        funcionario = request.user.usuario.funcionario
    except Usuario.DoesNotExist:
        return render(request, 'funcionarios/sem_perfil.html')

    hoje, data_inicio, data_fim = _periodo_meu_ponto(request)
    resultado = calcular_periodo(funcionario, data_inicio, data_fim)
    for dia in resultado['dias']:
        texto, cor, pode_solicitar = situacao_do_dia(dia, hoje)
        dia['situacao_texto'] = texto
        dia['situacao_cor'] = cor
        dia['pode_solicitar'] = pode_solicitar
        dia['tipo_sugerido'] = 'saida' if dia['marcacao_impar'] else 'entrada'

    return render(request, 'ponto/meu_ponto.html', {
        'funcionario': funcionario,
        'resultado': resultado,
        'data_inicio': data_inicio,
        'data_fim': data_fim,
        **_navegacao_periodo(data_inicio, data_fim, hoje),
        'numeros_dos_pares': list(range(1, resultado['pares_no_periodo'] + 1)),
    })


@login_required
def solicitar_ajuste_ponto_view(request):
    if _eh_gestor(request):
        return redirect('ponto:ponto_equipe')
    try:
        funcionario = request.user.usuario.funcionario
    except Usuario.DoesNotExist:
        return render(request, 'funcionarios/sem_perfil.html')

    if request.method == 'POST':
        form = SolicitarAjusteForm(request.POST, funcionario=funcionario)
        if form.is_valid():
            ajuste = form.save(commit=False)
            ajuste.funcionario = funcionario
            ajuste.usuario = request.user
            ajuste.solicitado_por = request.user
            # O gestor analisa primeiro e depois o RH confirma; quem não tem gestor vai direto ao RH.
            tem_gestor = Usuario.gestores_de(funcionario).exists()
            ajuste.status = 'pendente' if tem_gestor else 'pendente_rh'
            ajuste.save()
            notificacoes.ajuste_ponto_solicitado(ajuste)
            messages.success(
                request,
                'Solicitação enviada. Acompanhe em "Meus Ajustes" -- '
                + ('o seu gestor analisa e, depois, o RH confirma.' if tem_gestor else 'o RH vai analisar.'),
            )
            return redirect('ponto:meus_ajustes')
    else:
        inicial = {
            'data': request.GET.get('data') or timezone.now().date().isoformat(),
            'tipo_evento': request.GET.get('tipo') or 'entrada',
        }
        marcacao_original_id = request.GET.get('marcacao_original')
        if marcacao_original_id:
            inicial['marcacao_original'] = marcacao_original_id
        form = SolicitarAjusteForm(initial=inicial, funcionario=funcionario)

    return render(request, 'ponto/form_solicitar_ajuste.html', {'form': form, 'funcionario': funcionario})


@login_required
def meus_ajustes_view(request):
    if _eh_gestor(request):
        return redirect('ponto:ponto_equipe')
    try:
        funcionario = request.user.usuario.funcionario
    except Usuario.DoesNotExist:
        return render(request, 'funcionarios/sem_perfil.html')

    ajustes = AjustePonto.objects.filter(funcionario=funcionario).select_related('analisado_por')
    return render(request, 'ponto/meus_ajustes.html', {'ajustes': ajustes})


# ---------- Gestor: ponto da equipe ----------
# Gestor não bate ponto (cargo de confiança) -- no lugar do "Meu Ponto" ele vê
# as batidas de quem trabalha nos setores dele (`Usuario.equipe`). E opera o
# ponto da equipe como o RH: corrige batidas e analisa os pedidos de ajuste
# nas mesmas telas (Espelho e cálculo, Ajustes pendentes), que só mostram a
# equipe dele (`Usuario.funcionarios_que_opera`). O que ele muda ou aprova só
# vale depois que o RH aprova (`folha.aprovacao` e `AjustePonto.para_analisar`).

def _funcionarios_da_equipe(usuario):
    return usuario.equipe().filter(status='ativo').select_related('setor').order_by('nome')


def _com_correcao(dia, hoje):
    """Situação do dia e, se tiver o que corrigir, o tipo de batida que provavelmente falta."""
    dia['situacao_texto'], dia['situacao_cor'], dia['pode_corrigir'] = situacao_do_dia(dia, hoje)
    dia['tipo_sugerido'] = 'saida' if dia['marcacao_impar'] else 'entrada'
    return dia


_CHAVE_DIGITADOS_EQUIPE = 'espelho_equipe_digitado'


@login_required
@papel_required('gestor')
def ponto_equipe_view(request):
    hoje = timezone.now().date()
    data = min(_data_do_get(request, 'data', hoje), hoje)

    # Gestor com acesso de RH (a gestora do RH fecha o ponto da própria equipe): o dia
    # inteiro editável, como o espelho do setor, com todos os setores dele juntos.
    if request.user.usuario.eh_dp_ou_rh():
        def url_do_dia(outro_dia):
            return f"{reverse('ponto:ponto_equipe')}?data={outro_dia.isoformat()}"
        return render(request, 'ponto/ponto_equipe.html', {
            'data': data,
            'data_inicio': data.replace(day=1).isoformat(),
            'data_fim': data.isoformat(),
            'depende_do_rh': False,
            'esp': {
                **_espelho_de_varios_no_dia(
                    request, _funcionarios_da_equipe(request.user.usuario), data, _CHAVE_DIGITADOS_EQUIPE,
                ),
                'equipe': True,
                'titulo': 'Minha equipe',
                'url_salvar': reverse('ponto:salvar_ponto_equipe'),
                'url_anterior': url_do_dia(data - timedelta(days=1)),
                'url_seguinte': url_do_dia(data + timedelta(days=1)) if data < hoje else None,
            },
        })

    linhas = []
    for funcionario in _funcionarios_da_equipe(request.user.usuario):
        dia = _com_correcao(calcular_periodo(funcionario, data, data)['dias'][0], hoje)
        linhas.append({
            'funcionario': funcionario, 'dia': dia,
            'situacao_texto': dia['situacao_texto'], 'situacao_cor': dia['situacao_cor'],
        })

    return render(request, 'ponto/ponto_equipe.html', {
        'data': data,
        'linhas': linhas,
        'dia_anterior': (data - timedelta(days=1)).isoformat(),
        'dia_seguinte': (data + timedelta(days=1)).isoformat() if data < hoje else None,
        'eh_hoje': data == hoje,
    })


@login_required
@papel_required('gestor')
@require_POST
def salvar_ponto_equipe_view(request):
    """"Salvar alterações" do Ponto da Equipe: só quem é da equipe, mesmo para quem tem acesso de RH."""
    _salvar_batidas_de_varios(request, _funcionarios_da_equipe(request.user.usuario), _CHAVE_DIGITADOS_EQUIPE)
    return _voltar_para(request, 'ponto:ponto_equipe')


@login_required
@papel_required('gestor')
def ponto_equipe_funcionario_view(request, funcionario_id):
    funcionario = get_object_or_404(_funcionarios_da_equipe(request.user.usuario), id=funcionario_id)

    hoje, data_inicio, data_fim = _periodo_meu_ponto(request)
    resultado = calcular_periodo(funcionario, data_inicio, data_fim)
    for dia in resultado['dias']:
        _com_correcao(dia, hoje)

    return render(request, 'ponto/ponto_equipe_funcionario.html', {
        'funcionario': funcionario,
        'resultado': resultado,
        'data_inicio': data_inicio,
        'data_fim': data_fim,
        **_navegacao_periodo(data_inicio, data_fim, hoje),
    })


# ---------- RH e gestor: troca de dia ----------
# "Faltei hoje, compenso vindo no sábado": o dia da falta não desconta o dia
# nem o DSR, e as horas dele são pagas pelas extras do dia combinado (ver
# `calculos._aplicar_trocas_de_dia`). Quem lança é quem corrige o ponto: o RH
# para todos, o gestor para a equipe.

def _voltar_para(request, padrao):
    proxima = request.POST.get('proxima')
    if proxima and url_has_allowed_host_and_scheme(proxima, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(proxima)
    return redirect(padrao)


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def lancar_troca_de_dia_view(request, funcionario_id):
    funcionario = get_object_or_404(_funcionarios_permitidos(request), id=funcionario_id)
    espelho = f"{reverse('ponto:listar_calculo')}?funcionario={funcionario.id}"
    if not request.user.usuario.pode_alterar_ponto_e_folha_de(funcionario):
        messages.error(request, MENSAGEM_ALTERACAO_RESTRITA)
        return _voltar_para(request, espelho)

    form = TrocaDeDiaForm(request.POST, funcionario=funcionario)
    if form.is_valid() and aprovacao.precisa_do_rh(request.user):
        falta, compensa = form.cleaned_data['data_falta'], form.cleaned_data['data_compensacao']
        aprovacao.registrar(
            request.user, 'troca_lancar', funcionario, f'troca:{falta:%Y-%m-%d}',
            f'Compensação da falta de {falta:%d/%m/%Y}', valor_novo=f'compensa em {compensa:%d/%m/%Y}',
            motivo=form.cleaned_data['motivo'], data_inicio=min(falta, compensa), data_fim=max(falta, compensa),
            dados={'data_falta': falta.isoformat(), 'data_compensacao': compensa.isoformat()},
        )
        messages.success(
            request,
            f'Compensação de {funcionario.nome} ({falta:%d/%m/%Y}, a pagar em {compensa:%d/%m/%Y}) enviada ao RH. '
            'Só vale depois da aprovação.',
        )
    elif form.is_valid():
        aprovacao.superar(funcionario, [f"troca:{form.cleaned_data['data_falta']:%Y-%m-%d}"], request.user)
        troca = form.save(commit=False)
        troca.funcionario = funcionario
        troca.lancado_por = request.user
        troca.save()
        messages.success(
            request,
            f'Compensação de {funcionario.nome} lançada: as horas que faltaram em {troca.data_falta:%d/%m/%Y} serão '
            f'pagas com as horas extras de {troca.data_compensacao:%d/%m/%Y}. O dia não conta como Dia falta, não '
            'desconta DSR nem tira a assiduidade; o que as horas desse dia não cobrirem é descontado em horas.',
        )
    else:
        erros = ' '.join(erro for lista in form.errors.values() for erro in lista)
        messages.error(request, f'Não foi possível lançar a compensação. {erros}')
    return _voltar_para(request, espelho)


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def excluir_troca_de_dia_view(request, troca_id):
    troca = get_object_or_404(TrocaDeDia, id=troca_id, funcionario__in=_funcionarios_permitidos(request))
    funcionario = troca.funcionario
    espelho = f"{reverse('ponto:listar_calculo')}?funcionario={funcionario.id}"
    if not request.user.usuario.pode_alterar_ponto_e_folha_de(funcionario):
        messages.error(request, MENSAGEM_ALTERACAO_RESTRITA)
        return _voltar_para(request, espelho)

    bloqueio = troca.bloqueio_por_fechamento()
    if bloqueio:
        messages.error(request, bloqueio)
        return _voltar_para(request, espelho)

    chave = f'troca:{troca.data_falta:%Y-%m-%d}'
    if aprovacao.precisa_do_rh(request.user):
        if aprovacao.foi_o_rh(troca.lancado_por):
            messages.error(request, 'Esta compensação foi lançada pelo RH. Para excluir, fale com o RH.')
            return _voltar_para(request, espelho)
        dias = sorted((troca.data_falta, troca.data_compensacao))
        aprovacao.registrar(
            request.user, 'troca_excluir', funcionario, chave, f'Compensação da falta de {troca.data_falta:%d/%m/%Y}',
            valor_anterior=f'compensa em {troca.data_compensacao:%d/%m/%Y}', valor_novo='excluir',
            data_inicio=dias[0], data_fim=dias[1], dados={'troca_id': troca.id},
        )
        messages.success(
            request,
            f'Exclusão da compensação de {funcionario.nome} em {troca.data_falta:%d/%m/%Y} enviada ao RH. '
            'Só vale depois da aprovação.',
        )
        return _voltar_para(request, espelho)
    aprovacao.superar(funcionario, [chave], request.user)

    troca.delete()
    messages.success(
        request,
        f'Compensação de {funcionario.nome} em {troca.data_falta:%d/%m/%Y} excluída: o dia volta ao cálculo normal.',
    )
    return _voltar_para(request, espelho)


# ---------- RH e gestor: ajustes diários ----------
# Primeira sub-aba de "Ajustes pendentes": o RH escolhe um dia e vê só quem
# ficou com o ponto a corrigir naquele dia (marcação ímpar, sem batidas,
# falta/atraso -- o mesmo critério do "Pedir correção" do colaborador, ver
# `situacao_do_dia`). Dali mesmo lança a batida, corrige uma existente ou
# lança atestado no dia. Hoje não entra: o dia ainda
# não terminou e `situacao_do_dia` nunca o marca como pendência.

def _pendencias_do_dia(request, dia, setor=None):
    hoje = timezone.localdate()
    pessoas = espelho_pdf.funcionarios_que_batem_ponto().filter(
        id__in=_funcionarios_permitidos(request).values('id'),
    ).select_related('setor').order_by('nome')
    if setor is not None:
        pessoas = pessoas.filter(setor=setor)

    # Pedido do colaborador ainda na fila para este dia: o RH vê antes de lançar em dobro.
    com_pedido = set(
        AjustePonto.objects.filter(status__in=AjustePonto.STATUS_EM_ANALISE, data=dia, funcionario__in=pessoas)
        .values_list('funcionario_id', flat=True)
    )
    esperando_rh = {}
    for alteracao in AlteracaoGestor.objects.filter(
        status='pendente', funcionario__in=pessoas, fechamento__isnull=True, data_inicio__lte=dia, data_fim__gte=dia,
    ).order_by('id'):
        esperando_rh.setdefault(alteracao.funcionario_id, []).append(alteracao)
    alteraveis = set(
        request.user.usuario.funcionarios_que_altera()
        .filter(id__in=pessoas.values('id')).values_list('id', flat=True)
    )

    atestados_enviados = _atestados_enviados(pessoas)
    linhas = []
    for funcionario in pessoas:
        resultado_dia = _com_correcao(calcular_periodo(funcionario, dia, dia)['dias'][0], hoje)
        if not resultado_dia['pode_corrigir']:
            continue
        if resultado_dia['dia_falta']:
            resultado_dia['situacao_texto'] = 'Dia falta'
        linhas.append({
            'funcionario': funcionario,
            'dia': resultado_dia,
            'tem_pedido': funcionario.id in com_pedido,
            'esperando_rh': esperando_rh.get(funcionario.id, []),
            'atestados_enviados': atestados_enviados.get(funcionario.id, []),
            'pode_alterar': funcionario.id in alteraveis,
        })
    return linhas


@login_required
@papel_required('rh', 'dp', 'gestor')
def ajustes_diarios_view(request):
    ontem = timezone.localdate() - timedelta(days=1)
    dia = min(_data_do_get(request, 'data', ontem), ontem)

    usuario = request.user.usuario
    setores = ExportarEspelhoForm(usuario=usuario).fields['setor'].queryset
    setor_id = request.GET.get('setor', '')
    setor = setores.filter(id=setor_id).first() if setor_id.isdigit() else None

    linhas = _pendencias_do_dia(request, dia, setor)
    parametros_setor = f'&setor={setor.id}' if setor else ''
    return render(request, 'ponto/ajustes_diarios.html', {
        'dia': dia,
        'ontem': ontem,
        'setores': setores,
        'setor': setor,
        'linhas': linhas,
        'mes_fechado': bool(_meses_fechados(dia, dia)),
        'url_dia_anterior': f'?data={(dia - timedelta(days=1)).isoformat()}{parametros_setor}',
        'url_dia_seguinte': f'?data={(dia + timedelta(days=1)).isoformat()}{parametros_setor}' if dia < ontem else None,
        # O espelho do mês do dia, para quem quiser ver o contexto da pessoa.
        'mes_inicio': dia.replace(day=1).isoformat(),
    })


# ---------- RH e gestor: fila de aprovação de ajustes ----------
# O pedido do colaborador tem duas etapas (regra de 28/12/2026): o gestor da
# equipe aprova ou rejeita; aprovado, aparece para o RH confirmar ou rejeitar.
# Só o RH faz valer no espelho. Ver `AjustePonto.para_analisar`.

@login_required
@papel_required('rh', 'dp', 'gestor')
def ajustes_pendentes_view(request):
    usuario = request.user.usuario
    ajustes = (
        AjustePonto.para_analisar(usuario)
        .select_related('funcionario', 'solicitado_por', 'analisado_por_gestor__usuario__funcionario')
        .order_by('criado_em')
    )
    # Quem analisa cada pedido: `Usuario.funcionarios_que_altera`.
    alteraveis = set(
        request.user.usuario.funcionarios_que_altera()
        .filter(id__in=ajustes.values('funcionario_id')).values_list('id', flat=True)
    )
    ajustes = list(ajustes)
    for ajuste in ajustes:
        ajuste.pode_analisar = ajuste.funcionario_id in alteraveis
        ajuste.gestor_nome = _nome_de_quem_lancou(ajuste.analisado_por_gestor)
    return render(request, 'ponto/ajustes_pendentes.html', {
        'ajustes': ajustes,
        'atestados': Documento.atestados_para_o_gestor(usuario).select_related('funcionario').order_by('data_upload'),
        # Já aprovados pelo gestor, à espera do RH: ele acompanha, sem agir.
        'com_o_rh': (
            AjustePonto.objects.filter(status='pendente_rh', funcionario__in=usuario.equipe())
            .select_related('funcionario').order_by('criado_em')
            if aprovacao.precisa_do_rh(request.user) else []
        ),
        'form_rejeicao': RejeitarAjusteForm(),
    })


def _pode_analisar_agora(request, ajuste):
    """Se é a vez desta conta no pedido; senão, avisa o porquê."""
    if AjustePonto.para_analisar(request.user.usuario).filter(id=ajuste.id).exists():
        return True
    messages.error(request, {
        'pendente': 'Este pedido ainda está com o gestor da equipe. Ele aparece aqui depois que o gestor aprovar.',
        'pendente_rh': 'Este pedido já foi aprovado pelo gestor e está com o RH.',
    }.get(ajuste.status, 'Este ajuste já foi analisado.'))
    return False


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def aprovar_ajuste_view(request, ajuste_id):
    ajuste = get_object_or_404(AjustePonto, id=ajuste_id, funcionario__in=_funcionarios_permitidos(request))
    bloqueio = _bloqueio_se_nao_altera(request, ajuste.funcionario, 'ponto:ajustes_pendentes')
    if bloqueio:
        return bloqueio

    if not _pode_analisar_agora(request, ajuste):
        return redirect('ponto:ajustes_pendentes')

    dia = edicao_espelho.dia_do_espelho(
        ajuste.funcionario, ajuste.data, ajuste.tipo_evento, marcacao_id=ajuste.marcacao_original_id,
    )
    fechado = edicao_espelho.bloqueio_de_mes_fechado(dia)
    if fechado:
        messages.error(request, fechado)
        return redirect('ponto:ajustes_pendentes')

    ja_existe_aprovado = AjustePonto.objects.filter(
        funcionario=ajuste.funcionario, data=ajuste.data, tipo_evento=ajuste.tipo_evento, status='aprovado',
    ).exists()
    if ja_existe_aprovado:
        messages.error(
            request,
            f'Já existe um ajuste aprovado pra {ajuste.funcionario.nome} em {ajuste.data.strftime("%d/%m/%Y")} '
            f'({ajuste.get_tipo_evento_display()}). Rejeite este pedido ou resolva a duplicidade antes de aprovar.',
        )
        return redirect('ponto:ajustes_pendentes')

    momento = timezone.make_aware(datetime.combine(ajuste.data, ajuste.horario_ajustado))
    if edicao_espelho.ja_existe_batida(
        ajuste.funcionario, momento,
        ignorar_marcacoes=[ajuste.marcacao_original_id] if ajuste.marcacao_original_id else (),
    ):
        messages.error(request, f'{edicao_espelho.mensagem_horario_repetido(momento)} Rejeite este pedido.')
        return redirect('ponto:ajustes_pendentes')

    if aprovacao.precisa_do_rh(request.user):
        ajuste.status = 'pendente_rh'
        ajuste.analisado_por_gestor = request.user
        ajuste.analisado_gestor_em = timezone.now()
        ajuste.save()
        notificacoes.ajuste_ponto_aguardando_rh(ajuste)
        messages.success(request, f'Ajuste de {ajuste.funcionario.nome} aprovado e enviado ao RH para confirmação.')
        return redirect('ponto:ajustes_pendentes')

    ajuste.status = 'aprovado'
    ajuste.analisado_por = request.user
    ajuste.analisado_em = timezone.now()
    ajuste.save()
    recalcular_ao_abrir(ajuste.funcionario, dia, dia)
    notificacoes.ajuste_ponto_analisado(ajuste)
    messages.success(request, f'Ajuste de {ajuste.funcionario.nome} aprovado.')
    return redirect('ponto:ajustes_pendentes')


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def rejeitar_ajuste_view(request, ajuste_id):
    ajuste = get_object_or_404(AjustePonto, id=ajuste_id, funcionario__in=_funcionarios_permitidos(request))
    bloqueio = _bloqueio_se_nao_altera(request, ajuste.funcionario, 'ponto:ajustes_pendentes')
    if bloqueio:
        return bloqueio

    if not _pode_analisar_agora(request, ajuste):
        return redirect('ponto:ajustes_pendentes')

    form = RejeitarAjusteForm(request.POST)
    if form.is_valid():
        ajuste.status = 'rejeitado'
        ajuste.observacao_rh = form.cleaned_data['observacao_rh']
        ajuste.analisado_por = request.user
        ajuste.analisado_em = timezone.now()
        ajuste.save()
        notificacoes.ajuste_ponto_analisado(ajuste)
        messages.success(request, f'Ajuste de {ajuste.funcionario.nome} rejeitado.')
    else:
        messages.error(request, 'Informe o motivo da rejeição.')

    return redirect('ponto:ajustes_pendentes')
