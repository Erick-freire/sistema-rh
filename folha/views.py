from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from funcionarios.arquivos import resposta_de_arquivo
from funcionarios.decorators import papel_required
from funcionarios.models import MENSAGEM_ALTERACAO_RESTRITA, Usuario
from funcionarios.utils import formatar_moeda

from . import aprovacao, colunas, exportacao, premios, services
from .forms import RegraPremioForm, RegraProgramaForm, RegraSafraForm
from .models import (
    AlteracaoCelula, AlteracaoGestor, Fechamento, LinhaFechamento, MembroPremioPrograma, MembroPremioSafra, RegraPremio,
    RegraPremioPrograma, RegraPremioSafra, normalizar_cargo,
)


def _competencia_do_post(texto):
    """'2026-09-17' (qualquer dia do mês, vindo do calendário) ou '2026-09' -> date(2026, 9, 1); None se inválido."""
    try:
        ano, mes, *_ = map(int, (texto or '').split('-'))
        return date(ano, mes, 1)
    except ValueError:
        return None


def _quem(user):
    """Primeiro nome de quem alterou (o username é o CPF)."""
    if user is None:
        return 'conta removida'
    try:
        return user.usuario.funcionario.nome.split()[0].title()
    except Usuario.DoesNotExist:
        return user.get_full_name() or user.username


def _rastro(alteracao):
    """'Gil (gestor) marcou em 17/11 14:30': a última alteração, como a aba de vale-alimentação mostra."""
    if alteracao is None:
        return ''
    quem = _quem(alteracao.alterado_por)
    try:
        quem = f'{quem} ({alteracao.alterado_por.usuario.get_papel_display().lower()})'
    except (AttributeError, Usuario.DoesNotExist):
        pass
    acao = {'SIM': 'marcou', 'NÃO': 'desmarcou'}.get(alteracao.valor_novo, f'mudou para {alteracao.valor_novo or "em branco"}')
    aprovacao_do_rh = f', aprovado por {_quem(alteracao.aprovado_por)}' if alteracao.aprovado_por_id else ''
    return f'{quem} {acao} em {timezone.localtime(alteracao.alterado_em):%d/%m %H:%M}{aprovacao_do_rh}'


def _celula(linha, coluna, alteracao=None, pendente=None, para_gestor=False):
    """
    `alteracao`: a última `AlteracaoCelula` desta célula, se houver -- vira o texto
    do mouse. `pendente`: a `AlteracaoGestor` que espera o RH, mostrada ao lado do
    valor atual. `para_gestor`: trava o que o RH/DP definiu.
    """
    celula = {
        'pendente': pendente,
        'do_rh': para_gestor and aprovacao.alteracao_do_rh(alteracao),
        'coluna': coluna,
        'texto': colunas.exibir_da_linha(linha, coluna),
        'marcado': bool(colunas.valor_bruto(linha, coluna)) if coluna.tipo in ('sim', 'sim_nao') else False,
        # Hora do ponto ou prêmio das regras que o RH mudou à mão (o recálculo não mexe).
        'editado': coluna.origem in ('ponto', 'regra') and linha.editado_pelo_rh(coluna.campo),
        'titulo': '',
        # Quem respondeu em Meu Perfil que não usa VT não pode ter desconto.
        'bloqueado': coluna.tipo == 'vale_transporte' and services.nao_usa_vale_transporte(linha.funcionario),
    }
    if celula['editado']:
        automatico = colunas.exibir(coluna, linha.valor_automatico(coluna.campo)) or 'em branco'
        de_onde = 'calculado pelo ponto' if coluna.origem == 'ponto' else 'pela regra de prêmios'
        celula['titulo'] = f'Ajustado à mão. Valor {de_onde}: {automatico}.'
    if alteracao is not None:
        quando = timezone.localtime(alteracao.alterado_em)
        rastro = (
            f'Alterado por {_quem(alteracao.alterado_por)} em {quando:%d/%m %H:%M} '
            f'(antes: {alteracao.valor_anterior or "em branco"}).'
        )
        if alteracao.aprovado_por_id:
            rastro += f' Aprovado por {_quem(alteracao.aprovado_por)}.'
        celula['titulo'] = f"{celula['titulo']} {rastro}".strip()
    if celula['do_rh']:
        celula['titulo'] += ' Definido pelo RH: para mudar, fale com o RH.'
    return celula


def _ultimas_alteracoes(linhas):
    """{(linha_id, campo): última AlteracaoCelula} das linhas da grade, numa consulta só."""
    ultimas = {}
    alteracoes = (
        AlteracaoCelula.objects.filter(linha__in=linhas)
        .select_related('alterado_por__usuario__funcionario', 'aprovado_por__usuario__funcionario')
        .order_by('-alterado_em', '-id')
    )
    for alteracao in alteracoes:
        ultimas.setdefault((alteracao.linha_id, alteracao.campo), alteracao)
    return ultimas


def _celulas_pendentes(linhas):
    """{(linha_id, campo): AlteracaoGestor} que esperam o RH nas linhas da grade."""
    return {
        (alteracao.linha_id, alteracao.dados['campo']): alteracao
        for alteracao in AlteracaoGestor.objects.filter(linha__in=linhas, tipo='celula', status='pendente')
    }


# O gestor opera a folha da equipe dele nas mesmas telas do RH (lança, corrige,
# recalcula, inclui e remove), só nas linhas da equipe (`Usuario.equipe`), e o
# que ele muda espera a aprovação do RH (`folha.aprovacao`). Abrir, fechar,
# reabrir, excluir, baixar o arquivo da contabilidade e as regras de prêmios
# valem para a empresa toda e continuam só com o DP/RH.

def _da_equipe(request, linhas):
    """As linhas que este usuário opera: todas para DP/RH, só as da equipe para o gestor."""
    usuario = request.user.usuario
    if usuario.eh_dp_ou_rh():
        return linhas
    return linhas.filter(funcionario__in=usuario.equipe())


def _linha_ou_404(request, linha_id):
    linhas = LinhaFechamento.objects.select_related('fechamento', 'funcionario')
    return get_object_or_404(_da_equipe(request, linhas), id=linha_id)


def _funcionarios_da_folha(request):
    """Quem pode ser incluído num fechamento (os ativos); para o gestor, só os da equipe."""
    funcionarios = services.funcionarios_da_folha()
    usuario = request.user.usuario
    if usuario.eh_dp_ou_rh():
        return funcionarios
    return funcionarios.filter(id__in=usuario.equipe())


def _bloqueado_se_fechado(request, fechamento):
    """Redirect de volta com aviso quando o fechamento já foi fechado; None se pode editar."""
    if fechamento.aberto:
        return None
    messages.error(request, f'O fechamento de {fechamento.competencia_extenso} já foi fechado. Reabra para alterar.')
    return redirect('folha:detalhe', fechamento_id=fechamento.id)


def _bloqueado_se_calculando(request, fechamento):
    """Não deixa fechar nem baixar com parte do ponto ainda por calcular; None se está tudo calculado."""
    if not fechamento.linhas_pendentes().exists():
        return None
    messages.error(request, 'O ponto ainda está sendo calculado. Aguarde terminar e tente de novo.')
    return redirect('folha:detalhe', fechamento_id=fechamento.id)


@login_required
@papel_required('rh', 'dp', 'gestor')
def listar_fechamentos_view(request):
    este_mes = timezone.localdate().replace(day=1)
    # Sugere o mês seguinte ao último fechamento (sem passar do mês atual); sem nenhum, o mês passado.
    ultimo = Fechamento.objects.order_by('-competencia').first()
    if ultimo is None:
        sugestao = (este_mes - timedelta(days=1)).replace(day=1)
    else:
        sugestao = min((ultimo.competencia + timedelta(days=31)).replace(day=1), este_mes)
    usuario = request.user.usuario
    if usuario.eh_dp_ou_rh():
        total_linhas = Count('linhas')
    else:
        total_linhas = Count('linhas', filter=Q(linhas__funcionario__in=usuario.equipe()))
    return render(request, 'folha/listar.html', {
        'fechamentos': Fechamento.objects.annotate(total_linhas=total_linhas),
        'sugestao': sugestao.isoformat(),
        'maximo': timezone.localdate().isoformat(),
    })


@login_required
@papel_required('rh', 'dp')
@require_POST
def abrir_fechamento_view(request):
    competencia = _competencia_do_post(request.POST.get('competencia'))
    if competencia is None:
        messages.error(request, 'Informe o mês da competência.')
        return redirect('folha:listar')
    if competencia > timezone.localdate().replace(day=1):
        messages.error(request, 'Não é possível abrir o fechamento de um mês que ainda não começou.')
        return redirect('folha:listar')

    existente = Fechamento.objects.filter(competencia=competencia).first()
    if existente is None:
        try:
            fechamento = services.abrir_fechamento(competencia, request.user)
        except IntegrityError:  # clique duplo: o outro pedido criou primeiro
            existente = Fechamento.objects.get(competencia=competencia)
        else:
            messages.success(
                request,
                f'Fechamento de {fechamento.competencia_extenso} aberto com {fechamento.linhas.count()} funcionário(s).',
            )
            return redirect('folha:detalhe', fechamento_id=fechamento.id)  # a tela calcula o ponto em seguida

    messages.info(request, f'O fechamento de {existente.competencia_extenso} já existe.')
    return redirect('folha:detalhe', fechamento_id=existente.id)


@login_required
@papel_required('rh', 'dp', 'gestor')
def detalhe_fechamento_view(request, fechamento_id):
    fechamento = get_object_or_404(Fechamento, id=fechamento_id)
    linhas = list(_da_equipe(request, fechamento.linhas.select_related('funcionario')))
    pendentes = sum(1 for linha in linhas if linha.ponto_pendente)
    # Enquanto o ponto é calculado, a tela só mostra o progresso (a grade estaria pela metade).
    ultimas = {} if pendentes else _ultimas_alteracoes(linhas)
    # Linhas que esta conta só vê, sem alterar (`Usuario.funcionarios_que_altera`).
    alteraveis = set(
        request.user.usuario.funcionarios_que_altera()
        .filter(id__in=[linha.funcionario_id for linha in linhas]).values_list('id', flat=True)
    )
    esperando_rh = {} if pendentes else _celulas_pendentes(linhas)
    para_gestor = aprovacao.precisa_do_rh(request.user)
    grade = [] if pendentes else [
        {
            'linha': linha,
            'celulas': [
                _celula(
                    linha, coluna, ultimas.get((linha.id, coluna.campo)), esperando_rh.get((linha.id, coluna.campo)),
                    para_gestor,
                )
                for coluna in colunas.COLUNAS
            ],
            'avisos': services.avisos(linha),
            'editavel': linha.funcionario_id in alteraveis,
        }
        for linha in linhas
    ]
    no_fechamento = {linha.funcionario_id for linha in linhas}
    _, fim = services.periodo_da_competencia(fechamento.competencia)

    return render(request, 'folha/fechamento.html', {
        'fechamento': fechamento,
        'colunas': colunas.COLUNAS,
        'grade': grade,
        'total_linhas': len(linhas),
        'pendentes': pendentes,
        'com_avisos': sum(1 for item in grade if item['avisos']),
        'fora_do_fechamento': [f for f in _funcionarios_da_folha(request) if f.id not in no_fechamento],
        'tem_regras_de_premio': (
            RegraPremioPrograma.objects.exists() or RegraPremioSafra.objects.exists() or RegraPremio.objects.exists()
        ),
        'anterior': services.fechamento_anterior(fechamento.competencia),
        'mes_em_andamento': fim >= timezone.localdate(),
        'alteracoes_a_aprovar': _total_a_aprovar(request, fechamento),
    })


def _total_a_aprovar(request, fechamento):
    """Quantas alterações de gestores esperam o RH neste fechamento; para o gestor, só as dele."""
    alteracoes, _ = aprovacao.pendentes_do_fechamento(fechamento)
    if aprovacao.precisa_do_rh(request.user):
        return alteracoes.filter(solicitado_por=request.user).count()
    return alteracoes.count() + aprovacao.advertencias_a_confirmar(fechamento).count()


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def salvar_celula_view(request, linha_id):
    """
    Grava uma célula da grade e guarda no histórico quem mudou, o valor antigo e
    o novo. A tela do fechamento manda as células mudadas, uma a uma, no "Salvar
    alterações" (RH/DP) ou "Enviar ao RH" (gestor); a do vale-alimentação, a cada
    clique. Do gestor, o valor novo fica pendente ao lado do atual até o RH aprovar.
    """
    linha = _linha_ou_404(request, linha_id)
    if not request.user.usuario.pode_alterar_ponto_e_folha_de(linha.funcionario):
        return JsonResponse({'erro': MENSAGEM_ALTERACAO_RESTRITA}, status=403)
    if not linha.fechamento.aberto:
        return JsonResponse({'erro': 'Este fechamento já foi fechado. Reabra para editar.'}, status=409)
    coluna = colunas.COLUNAS_POR_CAMPO.get(request.POST.get('campo'))
    if coluna is None or not coluna.editavel:
        return JsonResponse({'erro': 'Coluna inválida.'}, status=400)

    valor = request.POST.get('valor', '')
    para_gestor = aprovacao.precisa_do_rh(request.user)
    pendente = None
    try:
        if para_gestor:
            if aprovacao.celula_do_rh(linha, coluna.campo):
                return JsonResponse({'erro': aprovacao.MENSAGEM_DO_RH}, status=403)
            pendente = aprovacao.registrar_celula(request.user, linha, coluna, valor)
            alteracao = AlteracaoCelula.objects.filter(linha=linha, campo=coluna.campo).first()
        else:
            with transaction.atomic():
                alteracao = services.gravar_celula(linha, coluna, valor, request.user)
                aprovacao.superar(linha.funcionario, [aprovacao.chave_da_celula(linha, coluna.campo)], request.user)
    except colunas.ValorInvalido as erro:
        return JsonResponse({'erro': str(erro)}, status=400)
    celula = _celula(linha, coluna, alteracao, pendente, para_gestor)
    return JsonResponse({
        'pendente': _texto_pendente(pendente),
        'texto': celula['texto'],
        'marcado': celula['marcado'],
        'editado': celula['editado'],
        'titulo': celula['titulo'],
        'rastro': _rastro(alteracao),
        'avisos': services.avisos(linha),
    })


def _texto_pendente(alteracao):
    """O valor que o gestor pediu, ao lado do atual: '→ 150,00' (vazio se nada espera o RH)."""
    return f'→ {alteracao.valor_novo or "em branco"}' if alteracao else ''


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def recalcular_fechamento_view(request, fechamento_id):
    fechamento = get_object_or_404(Fechamento, id=fechamento_id)
    bloqueio = _bloqueado_se_fechado(request, fechamento)
    if bloqueio:
        return bloqueio
    services.marcar_para_recalcular(fechamento, _da_equipe(request, fechamento.linhas.all()))  # a tela recalcula em lotes
    messages.success(
        request,
        'Recalculando o ponto. As células corrigidas à mão são mantidas; as demais são atualizadas.',
    )
    return redirect('folha:detalhe', fechamento_id=fechamento.id)


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def calcular_lote_view(request, fechamento_id):
    """Um lote do cálculo do ponto; a tela chama de novo até `restantes` chegar a zero."""
    fechamento = get_object_or_404(Fechamento, id=fechamento_id)
    if not fechamento.aberto:
        return JsonResponse({'erro': 'Este fechamento já foi fechado.'}, status=409)
    linhas = _da_equipe(request, fechamento.linhas.all())
    restantes = services.calcular_pendentes(fechamento, linhas=linhas)
    return JsonResponse({'restantes': restantes, 'total': linhas.count()})


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def recalcular_linha_view(request, linha_id):
    linha = _linha_ou_404(request, linha_id)
    bloqueio = _bloqueado_se_fechado(request, linha.fechamento)
    if bloqueio:
        return bloqueio
    services.recalcular_linha(linha)
    messages.success(request, f'Ponto de {linha.nome} recalculado.')
    return redirect('folha:detalhe', fechamento_id=linha.fechamento_id)


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def incluir_funcionario_view(request, fechamento_id):
    fechamento = get_object_or_404(Fechamento, id=fechamento_id)
    bloqueio = _bloqueado_se_fechado(request, fechamento)
    if bloqueio:
        return bloqueio
    funcionario_id = request.POST.get('funcionario', '')
    funcionario = _funcionarios_da_folha(request).filter(id=funcionario_id).first() if funcionario_id.isdigit() else None
    if funcionario is None:
        messages.error(request, 'Selecione um funcionário ativo.')
    elif fechamento.linhas.filter(funcionario=funcionario).exists():
        messages.info(request, f'{funcionario.nome} já está neste fechamento.')
    elif aprovacao.precisa_do_rh(request.user):
        aprovacao.registrar(
            request.user, 'linha_incluir', funcionario, aprovacao.chave_da_linha(fechamento),
            f'Incluir em {fechamento.competencia_extenso}', valor_anterior='fora', valor_novo='incluir', fechamento=fechamento,
        )
        messages.success(request, f'Inclusão de {funcionario.nome} enviada ao RH para aprovação.')
    else:
        aprovacao.superar(funcionario, [aprovacao.chave_da_linha(fechamento)], request.user)
        services.nova_linha(fechamento, funcionario, services.linha_anterior(fechamento, funcionario))
        messages.success(request, f'{funcionario.nome} incluído(a) no fechamento.')
    return redirect('folha:detalhe', fechamento_id=fechamento.id)


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def remover_linha_view(request, linha_id):
    linha = _linha_ou_404(request, linha_id)
    if not request.user.usuario.pode_alterar_ponto_e_folha_de(linha.funcionario):
        messages.error(request, MENSAGEM_ALTERACAO_RESTRITA)
        return redirect('folha:detalhe', fechamento_id=linha.fechamento_id)
    bloqueio = _bloqueado_se_fechado(request, linha.fechamento)
    if bloqueio:
        return bloqueio
    if aprovacao.precisa_do_rh(request.user):
        aprovacao.registrar(
            request.user, 'linha_remover', linha.funcionario, aprovacao.chave_da_linha(linha.fechamento),
            f'Remover de {linha.fechamento.competencia_extenso}', valor_anterior='no fechamento', valor_novo='remover',
            fechamento=linha.fechamento,
        )
        messages.success(request, f'Remoção de {linha.nome} enviada ao RH para aprovação.')
        return redirect('folha:detalhe', fechamento_id=linha.fechamento_id)
    aprovacao.superar(linha.funcionario, [aprovacao.chave_da_linha(linha.fechamento)], request.user)
    aprovacao.remover_linha(linha, request.user)
    messages.success(request, f'{linha.nome} removido(a) deste fechamento.')
    return redirect('folha:detalhe', fechamento_id=linha.fechamento_id)


@login_required
@papel_required('rh', 'dp')
@require_POST
def fechar_fechamento_view(request, fechamento_id):
    fechamento = get_object_or_404(Fechamento, id=fechamento_id)
    bloqueio = _bloqueado_se_calculando(request, fechamento)
    if bloqueio:
        return bloqueio
    if fechamento.aberto:
        # Nada que um gestor mandou pode ficar sem resposta: depois de fechado, não daria mais para aplicar.
        alteracoes, pedidos = aprovacao.pendentes_do_fechamento(fechamento)
        advertencias = aprovacao.advertencias_a_confirmar(fechamento)
        if alteracoes.exists() or pedidos.exists() or advertencias.exists():
            partes = []
            if alteracoes.exists():
                partes.append(f'{alteracoes.count()} alteração(ões) de gestores')
            if pedidos.exists():
                partes.append(f'{pedidos.count()} correção(ões) de ponto já aprovadas pelo gestor')
            if advertencias.exists():
                partes.append(f'{advertencias.count()} advertência(s) de EPI aprovada(s) pelo gestor')
            messages.error(
                request,
                f'Não dá para fechar {fechamento.competencia_extenso}: {", ".join(partes)} esperando o RH. '
                'Aprove ou rejeite antes.',
            )
            return redirect('folha:alteracoes' if alteracoes.exists() or advertencias.exists() else 'ponto:ajustes_pendentes')
        services.fechar(fechamento, request.user)
        messages.success(request, f'Fechamento de {fechamento.competencia_extenso} fechado. Os valores estão travados.')
        com_o_gestor = aprovacao.pedidos_com_o_gestor(fechamento).count()
        if com_o_gestor:
            messages.warning(
                request,
                f'{com_o_gestor} pedido(s) de correção de ponto do mês ainda estavam com o gestor. '
                'Para aprovar algum deles, é preciso reabrir o fechamento.',
            )
    return redirect('folha:detalhe', fechamento_id=fechamento.id)


@login_required
@papel_required('rh', 'dp')
@require_POST
def reabrir_fechamento_view(request, fechamento_id):
    fechamento = get_object_or_404(Fechamento, id=fechamento_id)
    if not fechamento.aberto:
        services.reabrir(fechamento)
        messages.success(request, f'Fechamento de {fechamento.competencia_extenso} reaberto para edição.')
    return redirect('folha:detalhe', fechamento_id=fechamento.id)


# ---------- Alterações dos gestores ----------

@login_required
@papel_required('rh', 'dp', 'gestor')
def alteracoes_view(request):
    """
    O que os gestores mudaram no ponto e na folha: o RH/DP aprova ou rejeita, uma
    a uma ou em lote. O gestor vê as próprias, com a resposta do RH.
    """
    para_gestor = aprovacao.precisa_do_rh(request.user)
    alteracoes = AlteracaoGestor.objects.select_related(
        'funcionario__setor', 'fechamento', 'linha__fechamento', 'solicitado_por__usuario__funcionario',
        'analisado_por__usuario__funcionario',
    )
    if para_gestor:
        alteracoes = alteracoes.filter(solicitado_por=request.user)
    pendentes = list(alteracoes.filter(status='pendente').order_by('solicitado_por', 'funcionario__nome', 'id'))
    for alteracao in pendentes:
        alteracao.quem = _quem(alteracao.solicitado_por)
        # O automático pode ter mudado num recálculo depois do pedido: mostra o que vale agora.
        if alteracao.tipo == 'celula' and alteracao.linha is not None:
            coluna = colunas.COLUNAS_POR_CAMPO[alteracao.dados['campo']]
            alteracao.valor_anterior = colunas.exibir_da_linha(alteracao.linha, coluna)
    analisadas = list(alteracoes.exclude(status='pendente').order_by('-analisado_em', '-id')[:50])
    for alteracao in analisadas:
        alteracao.quem = _quem(alteracao.solicitado_por)
        alteracao.quem_analisou = _quem(alteracao.analisado_por)
    return render(request, 'folha/alteracoes.html', {
        'pendentes': pendentes,
        'analisadas': analisadas,
        'pode_aprovar': not para_gestor,
        'advertencias': [] if para_gestor else aprovacao.advertencias_a_confirmar().select_related(
            'funcionario__setor', 'item_catalogo', 'decidido_por__usuario__funcionario',
        ).order_by('criado_em'),
    })


@login_required
@papel_required('rh', 'dp', 'gestor')
def ver_arquivo_da_alteracao_view(request, alteracao_id):
    """O atestado que o gestor anexou: o RH/DP confere antes de aprovar; o gestor vê só o que ele mandou."""
    alteracoes = AlteracaoGestor.objects.exclude(arquivo='')
    if aprovacao.precisa_do_rh(request.user):
        alteracoes = alteracoes.filter(solicitado_por=request.user)
    return resposta_de_arquivo(get_object_or_404(alteracoes, id=alteracao_id).arquivo)


@login_required
@papel_required('rh', 'dp')
@require_POST
def analisar_alteracoes_view(request):
    """`um` = o botão de uma linha; senão, as marcadas (`alteracao`). `acao`: aprovar ou rejeitar (com motivo)."""
    acao, _, um = request.POST.get('acao', '').partition(':')
    ids = [valor for valor in ([um] if um else request.POST.getlist('alteracao')) if valor.isdigit()]
    motivo = ' '.join(request.POST.get('motivo', '').split())
    if not ids:
        messages.error(request, 'Marque pelo menos uma alteração.')
    elif acao == 'aprovar':
        aprovadas, erros = aprovacao.aprovar_em_lote(ids, request.user)
        if aprovadas:
            messages.success(request, f'{len(aprovadas)} alteração(ões) aprovada(s). Já valem no ponto e na folha.')
        for alteracao, erro in erros[:10]:
            messages.error(request, f'{alteracao.funcionario.nome}, {alteracao.descricao}: {erro}')
        if len(erros) > 10:
            messages.error(request, f'E mais {len(erros) - 10} que não puderam ser aplicadas e continuam na lista.')
    elif acao == 'rejeitar' and not motivo:
        messages.error(request, 'Informe o motivo da rejeição: o gestor recebe esse texto.')
    elif acao == 'rejeitar':
        rejeitadas = aprovacao.rejeitar_em_lote(ids, request.user, motivo)
        messages.success(request, f'{len(rejeitadas)} alteração(ões) rejeitada(s). Nada mudou no ponto nem na folha.')
    return redirect('folha:alteracoes')


@login_required
@papel_required('rh', 'dp')
@require_POST
def excluir_fechamento_view(request, fechamento_id):
    fechamento = get_object_or_404(Fechamento, id=fechamento_id)
    bloqueio = _bloqueado_se_fechado(request, fechamento)
    if bloqueio:
        return bloqueio
    competencia = fechamento.competencia_extenso
    fechamento.delete()
    messages.success(request, f'Fechamento de {competencia} excluído.')
    return redirect('folha:listar')


def _baixar(conteudo, nome, tipo):
    resposta = HttpResponse(conteudo, content_type=tipo)
    resposta['Content-Disposition'] = f'attachment; filename="{nome}"'
    return resposta


@login_required
@papel_required('rh', 'dp')
def exportar_xlsx_view(request, fechamento_id):
    fechamento = get_object_or_404(Fechamento, id=fechamento_id)
    bloqueio = _bloqueado_se_calculando(request, fechamento)
    if bloqueio:
        return bloqueio
    return _baixar(
        exportacao.gerar_xlsx(fechamento),
        exportacao.nome_arquivo(fechamento, 'xlsx'),
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


@login_required
@papel_required('rh', 'dp')
def exportar_pdf_view(request, fechamento_id):
    fechamento = get_object_or_404(Fechamento, id=fechamento_id)
    bloqueio = _bloqueado_se_calculando(request, fechamento)
    if bloqueio:
        return bloqueio
    try:
        gerado_por = request.user.usuario.funcionario.nome
    except Usuario.DoesNotExist:
        gerado_por = request.user.get_username()
    pdf = exportacao.gerar_pdf(fechamento, gerado_por)
    if pdf is None:
        messages.error(request, 'Não foi possível gerar o PDF. Tente novamente.')
        return redirect('folha:detalhe', fechamento_id=fechamento.id)
    return _baixar(pdf, exportacao.nome_arquivo(fechamento, 'pdf'), 'application/pdf')


# ---------- Vale-alimentação ----------
# Quem recebe o V.A no mês é a coluna `vale_alimentacao` do fechamento: começa
# pela regra da assiduidade (faltou, perdeu), o gestor marca de novo quem
# recebe mesmo com falta e o RH confere e baixa a lista para a empresa que
# credita o vale. A aba é outra vista da mesma coluna: grava pela grade
# (`salvar_celula_view`), com as mesmas permissões e o mesmo histórico.

CAMPO_VA = 'vale_alimentacao'


def _fechamento_do_va(fechamento_id):
    """O fechamento pedido, ou o aberto mais recente (sem nenhum aberto, o último)."""
    if fechamento_id is not None:
        return get_object_or_404(Fechamento, id=fechamento_id)
    return Fechamento.objects.filter(status='aberto').first() or Fechamento.objects.first()


def _sem_va_pela_regra(linha):
    """Pela regra (a da assiduidade), não receberia: teve falta ou advertência no mês. É o que o gestor confere."""
    automaticos = linha.valores_automaticos(CAMPO_VA)
    if automaticos and CAMPO_VA in automaticos:
        return not automaticos[CAMPO_VA]
    return linha.faltas_dias > 0  # linha importada da planilha: nada nela é automático


@login_required
@papel_required('rh', 'dp', 'gestor')
def vale_alimentacao_view(request, fechamento_id=None):
    fechamento = _fechamento_do_va(fechamento_id)
    contexto = {'fechamento': fechamento, 'fechamentos': Fechamento.objects.all()}
    if fechamento is None:
        return render(request, 'folha/vale_alimentacao.html', contexto)

    linhas = list(_da_equipe(request, fechamento.linhas.select_related('funcionario__setor')))
    pendentes = sum(1 for linha in linhas if linha.ponto_pendente)
    coluna = colunas.COLUNAS_POR_CAMPO[CAMPO_VA]
    ultimas = {} if pendentes else _ultimas_alteracoes(linhas)
    esperando_rh = {} if pendentes else _celulas_pendentes(linhas)
    para_gestor = aprovacao.precisa_do_rh(request.user)
    alteraveis = set(
        request.user.usuario.funcionarios_que_altera()
        .filter(id__in=[linha.funcionario_id for linha in linhas]).values_list('id', flat=True)
    )
    lista = [] if pendentes else [
        {
            'linha': linha,
            'celula': _celula(
                linha, coluna, ultimas.get((linha.id, CAMPO_VA)), esperando_rh.get((linha.id, CAMPO_VA)), para_gestor,
            ),
            'rastro': _rastro(ultimas.get((linha.id, CAMPO_VA))),
            'perderia': _sem_va_pela_regra(linha),
            'editavel': linha.funcionario_id in alteraveis,
        }
        for linha in linhas
    ]
    contexto.update({
        'lista': lista,
        'total_linhas': len(linhas),
        'pendentes': pendentes,
        'marcados': sum(1 for linha in linhas if linha.vale_alimentacao),
        'com_falta': sum(1 for item in lista if item['perderia']),
        'alterados': sum(1 for item in lista if item['rastro']),
    })
    return render(request, 'folha/vale_alimentacao.html', contexto)


@login_required
@papel_required('rh', 'dp')
def exportar_vale_alimentacao_view(request, fechamento_id):
    """A lista de quem recebe (os marcados), para a empresa que credita o vale."""
    fechamento = get_object_or_404(Fechamento, id=fechamento_id)
    if fechamento.linhas_pendentes().exists():
        messages.error(request, 'O ponto ainda está sendo calculado. Aguarde terminar e tente de novo.')
        return redirect('folha:vale_alimentacao_do_mes', fechamento_id=fechamento.id)
    return _baixar(
        exportacao.gerar_xlsx_vale_alimentacao(fechamento),
        exportacao.nome_arquivo_vale_alimentacao(fechamento),
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


# ---------- Regras de prêmios ----------

# Os prêmios das `RegraPremio` (setor, cargo ou pessoa). Programa e safra têm
# telas próprias: regras com a lista de quem recebe.
DESCRICAO_PREMIO = {
    'premio_incentivo': 'Valor fixo por cargo e setor, ou para pessoas específicas.',
}


def _valor_texto(tipo, valor):
    if not valor:
        return 'não recebe'
    return colunas.exibir(colunas.COLUNAS_POR_CAMPO[tipo], valor)


def _fechamento_base():
    """O último fechamento fechado: é com ele que a tela confere as regras."""
    return Fechamento.objects.filter(status='fechado').order_by('-competencia').first()


def _cargos_existentes(funcionarios):
    return sorted({' '.join(f.cargo.split()) for f in funcionarios if f.cargo})


def _secoes_de_premios():
    """Uma seção por prêmio: as regras, quem recebe neste mês e a conferência com o último fechamento."""
    competencia = timezone.localdate().replace(day=1)
    regras_do_mes = premios.RegrasDoMes(competencia)
    ativos = list(services.funcionarios_da_folha().select_related('setor'))
    base = _fechamento_base()

    secoes = []
    for tipo, rotulo in RegraPremio.TIPO_CHOICES:
        quem_recebe, vencedoras = [], Counter()
        for funcionario in ativos:
            regra = regras_do_mes.regra_para(funcionario, tipo)
            if regra is None:
                continue
            vencedoras[regra.id] += 1
            if regra.valor:
                quem_recebe.append({'funcionario': funcionario, 'regra': regra, 'valor': _valor_texto(tipo, regra.valor)})

        regras = list(RegraPremio.objects.filter(tipo=tipo).select_related('setor', 'funcionario'))
        for regra in regras:
            regra.valor_texto = _valor_texto(tipo, regra.valor)
            regra.pessoas_no_mes = vencedoras[regra.id]
            regra.vale_neste_mes = regra.vale_em(competencia)

        diferencas = premios.diferencas(base, tipo) if base else []
        for item in diferencas:
            item['no_fechamento_texto'] = _valor_texto(tipo, item['no_fechamento'])
            item['pela_regra_texto'] = _valor_texto(tipo, item['pela_regra'])

        secoes.append({
            'tipo': tipo,
            'rotulo': rotulo,
            'rubrica': colunas.COLUNAS_POR_CAMPO[tipo].rubrica,
            'descricao': DESCRICAO_PREMIO[tipo],
            'regras': regras,
            'quem_recebe': quem_recebe,
            'diferencas': diferencas,
            'sugestoes': premios.sugestoes_por_setor_e_cargo(base, tipo) if base else [],
        })
    return competencia, base, secoes, ativos


def _mensagem_regra(request, regra, acao):
    pessoas = sum(1 for f in services.funcionarios_da_folha() if regra.atinge(f))
    messages.success(
        request,
        f'Regra {acao}: {regra.get_tipo_display().lower()} de {regra.descricao_alvo} '
        f'({_valor_texto(regra.tipo, regra.valor)}, {regra.descricao_vigencia}). Atinge {pessoas} pessoa(s) ativa(s). '
        'Fechamentos abertos pegam a mudança ao recalcular.',
    )


def _voltar_para_premios(tipo):
    return redirect(reverse('folha:premios') + f'#{tipo}')


# ---------- Prêmios com a lista de quem recebe (programa e safra) ----------
# `relacionado` é o nome do vínculo no Funcionario: 'membro_premio_programa' ou 'membro_premio_safra'.

AVISO_RECALCULAR = 'Fechamentos abertos pegam a mudança ao recalcular; os já fechados não mudam.'


def _regra_de(funcionario, relacionado):
    """A regra do prêmio em que a pessoa está, ou None."""
    membro = getattr(funcionario, relacionado, None)  # sem vínculo, o Django levanta um AttributeError
    return membro.regra if membro else None


def _resumir(regra):
    """Quantos ativos a regra tem e de quais setores (as listas guardam também quem saiu da empresa)."""
    ativos = [membro.funcionario for membro in regra.membros.all() if membro.funcionario.status == 'ativo']
    regra.total_ativos = len(ativos)
    regra.setores = sorted({funcionario.setor.nome for funcionario in ativos if funcionario.setor})


def _candidatos(regra, relacionado, descrever, sugerido):
    """
    Quem pode entrar na regra, na ordem em que costuma ser escolhido: os
    `sugerido` sem regra, os outros sem regra e, por último, quem já está em
    outra regra do mesmo prêmio (e sai de lá se for colocado nesta).
    """
    candidatos = []
    for funcionario in services.funcionarios_da_folha().select_related('setor', f'{relacionado}__regra'):
        atual = _regra_de(funcionario, relacionado)
        if atual == regra:
            continue
        candidatos.append({
            'funcionario': funcionario,
            'regra_atual': descrever(atual) if atual else '',
            'ordem': 2 if atual else (0 if sugerido(funcionario) else 1),
        })
    candidatos.sort(key=lambda item: item['ordem'])
    return candidatos


def _colocar_na_regra(request, regra, relacionado, descrever):
    """Coloca os marcados na regra; quem estava em outra regra do mesmo prêmio sai de lá."""
    ids = [valor for valor in request.POST.getlist('funcionario') if valor.isdigit()]
    funcionarios = list(services.funcionarios_da_folha().filter(id__in=ids).select_related(f'{relacionado}__regra'))
    if not funcionarios:
        messages.error(request, 'Selecione ao menos um colaborador ativo.')
        return
    incluidos, movidos = 0, []
    with transaction.atomic():
        for funcionario in funcionarios:
            anterior = _regra_de(funcionario, relacionado)
            if anterior == regra:
                continue
            if anterior:
                getattr(funcionario, relacionado).delete()
                movidos.append(f'{funcionario.nome} (saiu de {descrever(anterior)})')
            regra.membros.create(funcionario=funcionario, incluido_por=request.user)
            incluidos += 1
    texto = f'{incluidos} pessoa(s) colocada(s) em {descrever(regra)}.'
    if movidos:
        texto += ' Mudaram de regra: ' + '; '.join(movidos) + '.'
    messages.success(request, f'{texto} {AVISO_RECALCULAR}')


def _secao_programa(base, ativos):
    """As regras de programa (cargo = valor, com quem recebe), quem está sem regra e a conferência com `base`."""
    regras = list(RegraPremioPrograma.objects.prefetch_related('membros__funcionario__setor'))
    regras_do_cargo = defaultdict(list)
    na_lista = set()
    for regra in regras:
        _resumir(regra)
        regra.valor_texto = formatar_moeda(regra.valor)
        regras_do_cargo[normalizar_cargo(regra.cargo)].append(regra)
        na_lista.update(membro.funcionario_id for membro in regra.membros.all())

    # Primeiro quem tem cargo que já tem regra: é o caso do contratado novo, que só falta colocar.
    sem_regra = sorted(
        (
            {'funcionario': funcionario, 'regras_do_cargo': regras_do_cargo.get(normalizar_cargo(funcionario.cargo), [])}
            for funcionario in ativos if funcionario.id not in na_lista
        ),
        key=lambda item: not item['regras_do_cargo'],
    )

    # Todo mês começa com o valor cheio da regra e a redução (atestado, faltas) é lançada à mão na grade:
    # receber menos que a regra é o normal. Só interessa quem recebeu sem estar numa regra ou acima dela.
    diferencas = [
        item for item in (premios.diferencas(base, 'premio_programa') if base else [])
        if item['regra'] is None or item['no_fechamento'] > item['pela_regra']
    ]
    for item in diferencas:
        item['no_fechamento_texto'] = _valor_texto('premio_programa', item['no_fechamento'])
        item['pela_regra_texto'] = _valor_texto('premio_programa', item['pela_regra'])
    return {
        'regras': regras,
        'recebem': sum(regra.total_ativos for regra in regras),
        'sem_regra': sem_regra,
        'sem_regra_com_cargo': sum(1 for item in sem_regra if item['regras_do_cargo']),
        'diferencas': diferencas,
        'rubrica': colunas.COLUNAS_POR_CAMPO['premio_programa'].rubrica,
    }


def _secao_safra(base, competencia):
    """As regras de safra (meses e % do salário, com quem recebe) e quem recebeu em `base` sem estar em nenhuma."""
    regras = list(RegraPremioSafra.objects.prefetch_related('membros__funcionario__setor'))
    for regra in regras:
        _resumir(regra)
        regra.percentual_texto = _valor_texto('premio_safra', regra.percentual)
        regra.vale_neste_mes = regra.vale_em(competencia)
    # Quem só falta colocar numa regra: em set/2026, os 5 que receberam 10% pela planilha.
    na_lista = set(MembroPremioSafra.objects.values_list('funcionario_id', flat=True))
    linhas = base.linhas.select_related('funcionario__setor') if base else []
    receberam_sem_regra = [
        {'linha': linha, 'texto': _valor_texto('premio_safra', linha.premio_safra)}
        for linha in linhas
        if linha.premio_safra and linha.funcionario.status == 'ativo' and linha.funcionario_id not in na_lista
    ]
    return {
        'regras': regras,
        'recebem': sum(regra.total_ativos for regra in regras if regra.vale_neste_mes),
        'receberam_sem_regra': receberam_sem_regra,
    }


def _pagina_de_premios(request, form=None, form_programa=None, form_safra=None):
    competencia, base, secoes, ativos = _secoes_de_premios()
    return render(request, 'folha/premios.html', {
        'form': form or RegraPremioForm(),
        'form_programa': form_programa or RegraProgramaForm(),
        'form_safra': form_safra or RegraSafraForm(),
        'programa': _secao_programa(base, ativos),
        'safra': _secao_safra(base, competencia),
        'secoes': secoes,
        'competencia': competencia,
        'base': base,
        'cargos_existentes': _cargos_existentes(ativos),
        'fechamento_aberto': Fechamento.objects.filter(status='aberto').order_by('-competencia').first(),
    })


@login_required
@papel_required('rh', 'dp')
def premios_view(request):
    form = None
    if request.method == 'POST':
        form = RegraPremioForm(request.POST)
        if form.is_valid():
            regra = form.save(commit=False)
            regra.atualizado_por = request.user
            regra.save()
            _mensagem_regra(request, regra, 'criada')
            return _voltar_para_premios(regra.tipo)
    return _pagina_de_premios(request, form=form)


# ---------- Prêmio programa: regra por cargo, com a lista de quem recebe ----------

def _descricao_regra_programa(regra):
    return f'{regra.cargo} · {formatar_moeda(regra.valor)}'


@login_required
@papel_required('rh', 'dp')
@require_POST
def criar_regra_programa_view(request):
    form = RegraProgramaForm(request.POST)
    if not form.is_valid():
        return _pagina_de_premios(request, form_programa=form)
    regra = form.save(commit=False)
    regra.atualizado_por = request.user
    regra.save()
    messages.success(request, f'Regra criada: {_descricao_regra_programa(regra)}. Agora coloque nela quem recebe.')
    return redirect('folha:regra_programa', regra_id=regra.id)


@login_required
@papel_required('rh', 'dp')
def regra_programa_view(request, regra_id):
    """A regra (cargo e valor, editáveis), quem está nela e a escolha de quem colocar."""
    regra = get_object_or_404(RegraPremioPrograma, id=regra_id)
    if request.method == 'POST':
        form = RegraProgramaForm(request.POST, instance=regra)
        if form.is_valid():
            regra = form.save(commit=False)
            regra.atualizado_por = request.user
            regra.save()
            messages.success(request, f'Regra atualizada: {_descricao_regra_programa(regra)}. {AVISO_RECALCULAR}')
            return redirect('folha:regra_programa', regra_id=regra.id)
        regra.refresh_from_db()  # o título da página fica com o que está gravado
    else:
        form = RegraProgramaForm(instance=regra)

    cargo = normalizar_cargo(regra.cargo)
    membros = list(regra.membros.select_related('funcionario__setor'))
    for membro in membros:
        if normalizar_cargo(membro.funcionario.cargo) != cargo:
            membro.aviso, membro.aviso_titulo = 'outro cargo', 'O cargo no cadastro não é o desta regra'

    candidatos = _candidatos(
        regra, 'membro_premio_programa', _descricao_regra_programa,
        sugerido=lambda funcionario: normalizar_cargo(funcionario.cargo) == cargo,
    )
    sugeridos = sum(1 for item in candidatos if item['ordem'] == 0)
    return render(request, 'folha/regra_programa.html', {
        'regra': regra,
        'valor_texto': formatar_moeda(regra.valor),
        'form': form,
        'membros': membros,
        'candidatos': candidatos,
        'ajuda_escolha': f'No topo, {sugeridos} pessoa(s) com o cargo desta regra e sem regra nenhuma.' if sugeridos else '',
        'cargos_existentes': _cargos_existentes(services.funcionarios_da_folha()),
    })


@login_required
@papel_required('rh', 'dp')
@require_POST
def incluir_no_programa_view(request, regra_id):
    """Coloca uma ou mais pessoas na regra; quem estava em outra regra de programa sai de lá."""
    regra = get_object_or_404(RegraPremioPrograma, id=regra_id)
    _colocar_na_regra(request, regra, 'membro_premio_programa', _descricao_regra_programa)
    if request.POST.get('voltar') == 'premios':
        return redirect(reverse('folha:premios') + '#premio_programa')
    return redirect('folha:regra_programa', regra_id=regra.id)


@login_required
@papel_required('rh', 'dp')
@require_POST
def remover_do_programa_view(request, regra_id, funcionario_id):
    membro = get_object_or_404(
        MembroPremioPrograma.objects.select_related('funcionario', 'regra'), regra_id=regra_id, funcionario_id=funcionario_id,
    )
    membro.delete()
    messages.success(
        request,
        f'{membro.funcionario.nome} saiu de {_descricao_regra_programa(membro.regra)} e fica sem prêmio programa. {AVISO_RECALCULAR}',
    )
    return redirect('folha:regra_programa', regra_id=regra_id)


@login_required
@papel_required('rh', 'dp')
@require_POST
def excluir_regra_programa_view(request, regra_id):
    regra = get_object_or_404(RegraPremioPrograma, id=regra_id)
    descricao, pessoas = _descricao_regra_programa(regra), regra.membros.count()
    regra.delete()  # as pessoas da lista saem junto
    messages.success(
        request, f'Regra excluída: {descricao}. {pessoas} pessoa(s) ficaram sem prêmio programa. {AVISO_RECALCULAR}',
    )
    return _voltar_para_premios('premio_programa')


# ---------- Bônus safra: % do salário nos meses da safra, com a lista de quem recebe ----------

def _descricao_regra_safra(regra):
    return f'{regra.nome} · {_valor_texto("premio_safra", regra.percentual)}'


@login_required
@papel_required('rh', 'dp')
@require_POST
def criar_regra_safra_view(request):
    form = RegraSafraForm(request.POST)
    if not form.is_valid():
        return _pagina_de_premios(request, form_safra=form)
    regra = form.save(commit=False)
    regra.atualizado_por = request.user
    regra.save()
    messages.success(request, f'Regra criada: {_descricao_regra_safra(regra)}. Agora coloque nela quem recebe.')
    return redirect('folha:regra_safra', regra_id=regra.id)


@login_required
@papel_required('rh', 'dp')
def regra_safra_view(request, regra_id):
    """A regra (nome, percentual e meses, editáveis), quem está nela e a escolha de quem colocar."""
    regra = get_object_or_404(RegraPremioSafra, id=regra_id)
    if request.method == 'POST':
        form = RegraSafraForm(request.POST, instance=regra)
        if form.is_valid():
            regra = form.save(commit=False)
            regra.atualizado_por = request.user
            regra.save()
            messages.success(request, f'Regra atualizada: {_descricao_regra_safra(regra)}. {AVISO_RECALCULAR}')
            return redirect('folha:regra_safra', regra_id=regra.id)
        regra.refresh_from_db()  # o título da página fica com o que está gravado
    else:
        form = RegraSafraForm(instance=regra)

    membros = list(regra.membros.select_related('funcionario__setor'))
    # O safra é de setores específicos: no topo, quem é dos setores de quem já está na regra.
    setores = {membro.funcionario.setor_id for membro in membros if membro.funcionario.setor_id}
    candidatos = _candidatos(
        regra, 'membro_premio_safra', _descricao_regra_safra,
        sugerido=lambda funcionario: funcionario.setor_id in setores,
    )
    sugeridos = sum(1 for item in candidatos if item['ordem'] == 0)
    return render(request, 'folha/regra_safra.html', {
        'regra': regra,
        'percentual_texto': _valor_texto('premio_safra', regra.percentual),
        'vale_neste_mes': regra.vale_em(timezone.localdate().replace(day=1)),
        'form': form,
        'membros': membros,
        'candidatos': candidatos,
        'ajuda_escolha': f'No topo, {sugeridos} pessoa(s) dos setores desta regra e sem regra nenhuma.' if sugeridos else '',
    })


@login_required
@papel_required('rh', 'dp')
@require_POST
def incluir_na_safra_view(request, regra_id):
    """Coloca uma ou mais pessoas na regra; quem estava em outra regra de safra sai de lá."""
    regra = get_object_or_404(RegraPremioSafra, id=regra_id)
    _colocar_na_regra(request, regra, 'membro_premio_safra', _descricao_regra_safra)
    if request.POST.get('voltar') == 'premios':
        return redirect(reverse('folha:premios') + '#premio_safra')
    return redirect('folha:regra_safra', regra_id=regra.id)


@login_required
@papel_required('rh', 'dp')
@require_POST
def remover_da_safra_view(request, regra_id, funcionario_id):
    membro = get_object_or_404(
        MembroPremioSafra.objects.select_related('funcionario', 'regra'), regra_id=regra_id, funcionario_id=funcionario_id,
    )
    membro.delete()
    messages.success(
        request,
        f'{membro.funcionario.nome} saiu de {_descricao_regra_safra(membro.regra)} e fica sem bônus safra. {AVISO_RECALCULAR}',
    )
    return redirect('folha:regra_safra', regra_id=regra_id)


@login_required
@papel_required('rh', 'dp')
@require_POST
def excluir_regra_safra_view(request, regra_id):
    regra = get_object_or_404(RegraPremioSafra, id=regra_id)
    descricao, pessoas = _descricao_regra_safra(regra), regra.membros.count()
    regra.delete()  # as pessoas da lista saem junto
    messages.success(
        request, f'Regra excluída: {descricao}. {pessoas} pessoa(s) ficaram sem bônus safra. {AVISO_RECALCULAR}',
    )
    return _voltar_para_premios('premio_safra')


@login_required
@papel_required('rh', 'dp')
def editar_regra_view(request, regra_id):
    regra = get_object_or_404(RegraPremio, id=regra_id)
    if request.method == 'POST':
        form = RegraPremioForm(request.POST, instance=regra)
        if form.is_valid():
            regra = form.save(commit=False)
            regra.atualizado_por = request.user
            regra.save()
            _mensagem_regra(request, regra, 'atualizada')
            return _voltar_para_premios(regra.tipo)
    else:
        form = RegraPremioForm(instance=regra)
    return render(request, 'folha/regra_form.html', {
        'form': form,
        'regra': regra,
        'cargos_existentes': _cargos_existentes(services.funcionarios_da_folha()),
    })


@login_required
@papel_required('rh', 'dp')
@require_POST
def excluir_regra_view(request, regra_id):
    regra = get_object_or_404(RegraPremio, id=regra_id)
    tipo, descricao = regra.tipo, f'{regra.get_tipo_display().lower()} de {regra.descricao_alvo}'
    regra.delete()
    messages.success(request, f'Regra excluída: {descricao}. Fechamentos abertos pegam a mudança ao recalcular.')
    return _voltar_para_premios(tipo)


@login_required
@papel_required('rh', 'dp')
@require_POST
def sugerir_regras_view(request):
    """Cria as regras de setor e cargo sugeridas a partir do último fechamento fechado."""
    tipo = request.POST.get('tipo')
    base = _fechamento_base()
    if tipo not in DESCRICAO_PREMIO or base is None:
        messages.error(request, 'Não há sugestões para criar.')
        return redirect('folha:premios')
    criadas = 0
    for sugestao in premios.sugestoes_por_setor_e_cargo(base, tipo):
        regra = RegraPremio(
            tipo=tipo, setor=sugestao['setor'], cargo=sugestao['cargo'], valor=sugestao['valor'],
            atualizado_por=request.user,
        )
        try:
            regra.full_clean()
        except ValidationError:
            continue  # já existe regra para esse alvo: a que o RH cadastrou prevalece
        regra.save()
        criadas += 1
    messages.success(
        request,
        f'{criadas} regra(s) de setor e cargo criada(s) a partir de {base.competencia_extenso}. '
        'Confira as diferenças: quem recebeu outro valor não virou regra.',
    )
    return _voltar_para_premios(tipo)


@login_required
@papel_required('rh', 'dp')
@require_POST
def fixar_regra_view(request):
    """Regra de pessoa com o valor que ela recebeu no último fechamento (zero = "não recebe")."""
    tipo = request.POST.get('tipo')
    funcionario_id = request.POST.get('funcionario', '')
    funcionario = services.funcionarios_da_folha().filter(id=funcionario_id).first() if funcionario_id.isdigit() else None
    try:
        valor = Decimal(request.POST.get('valor', ''))
    except InvalidOperation:
        valor = None
    if tipo not in DESCRICAO_PREMIO or funcionario is None or valor is None:
        messages.error(request, 'Não foi possível criar a regra.')
        return redirect('folha:premios')
    regra = RegraPremio(tipo=tipo, funcionario=funcionario, valor=valor, atualizado_por=request.user)
    try:
        regra.full_clean()
    except ValidationError as erro:
        messages.error(request, ' '.join(erro.messages))
        return _voltar_para_premios(tipo)
    regra.save()
    _mensagem_regra(request, regra, 'criada')
    return _voltar_para_premios(tipo)
