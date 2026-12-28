import io
import os
import secrets
from datetime import date, timedelta

import requests
from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.auth.forms import SetPasswordForm
from django.contrib import messages
from django.core.cache import cache
from django.db import transaction
from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.core.paginator import Paginator
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.utils import timezone
from django.template.loader import render_to_string
from django.http import Http404, HttpResponse, JsonResponse
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.views.decorators.http import require_POST
from xhtml2pdf import pisa

from . import notificacoes
from .arquivos import resposta_de_arquivo, resposta_de_arquivo_revalidada, validar_upload
from .decorators import papel_required
from .models import (
    Atestado, Usuario, Funcionario, Documento, TipoDocumento, SolicitacaoFerias, AvisoFerias,
    TermoComodato, ItemCatalogoComodato, SolicitacaoSenha, FichaEPI, MENSAGEM_ALTERACAO_RESTRITA, Setor,
)
from .perfis import TIPO_TERCEIRO, perfil_de_acesso, usuario_de
from .pwa_views import desvincular_push_da_sessao
from .forms import (
    MeuPerfilForm, FotoPerfilForm, EnviarDocumentoForm, FuncionarioForm, PreCadastroFuncionarioForm,
    DadosCadastraisForm, SolicitarFeriasForm, ProporOutraDataForm, SugerirAlteracaoForm, AvisoFeriasForm,
    RejeitarDocumentoForm, AbonoHorasForm, AtestadoForm, EnviarAtestadoForm, TermoComodatoForm, ItemComodatoFormSet, SetorForm,
)
from .utils import formatar_cpf, formatar_moeda, salario_por_extenso, data_por_extenso, data_curta_por_extenso

# Só pra mostrar/atribuir a jornada de ponto na ficha do funcionário -- a
# atribuição em si continua sendo feita pela view do app `ponto`.
from folha import aprovacao
from folha.models import competencias_fechadas, mensagem_folha_fechada
from ponto.forms import FuncionarioJornadaForm, JornadaOpcionalForm
from ponto.models import AjustePonto, FuncionarioJornada
from ponto.calculos import calcular_periodo, situacao_do_dia


LIMITE_DIAS_ALERTA_FERIAS = 60

STATUS_ONBOARDING = ['pendente_documentos', 'aguardando_contrato', 'aguardando_assinatura', 'em_validacao']

LIMITE_TENTATIVAS_LOGIN_USUARIO = 5
LIMITE_TENTATIVAS_LOGIN_IP = 20
JANELA_BLOQUEIO_LOGIN = 15 * 60  # segundos

MENSAGEM_BLOQUEIO_LOGIN = 'Muitas tentativas de login. Tente novamente em alguns minutos.'
MENSAGEM_CREDENCIAL_INVALIDA = 'Usuário ou senha inválidos.'
MENSAGEM_RECAPTCHA_INVALIDO = 'Não foi possível confirmar o reCAPTCHA. Marque a caixa novamente e envie o formulário.'


# ---------- Autenticação ----------

def _recaptcha_valido(request):
    """Confere o desafio do reCAPTCHA v2 na API do Google.

    Sem RECAPTCHA_SECRET_KEY configurada (nenhum site cadastrado ainda), o
    desafio não é exigido. Se o Google ficar inacessível, deixa passar --
    uma instabilidade externa não pode travar o login de todo mundo -- mas
    uma reprovação explícita da API bloqueia o envio.
    """
    secret = settings.RECAPTCHA_SECRET_KEY
    if not secret:
        return True

    token = request.POST.get('g-recaptcha-response', '')
    if not token:
        return False

    try:
        resposta = requests.post(
            'https://www.google.com/recaptcha/api/siteverify',
            data={
                'secret': secret,
                'response': token,
                'remoteip': request.META.get('REMOTE_ADDR'),
            },
            timeout=5,
        )
        return resposta.json().get('success', False)
    except requests.RequestException:
        return True


def login_view(request):
    if request.user.is_authenticated:
        return redirect('dashboard')

    contexto = {'recaptcha_site_key': settings.RECAPTCHA_SITE_KEY}

    if request.method == 'POST':
        username = request.POST.get('username', '')
        password = request.POST.get('password')
        ip = request.META.get('REMOTE_ADDR', 'desconhecido')

        chave_usuario = f'login_falhas:usuario:{username}'
        chave_ip = f'login_falhas:ip:{ip}'

        if cache.get(chave_usuario, 0) >= LIMITE_TENTATIVAS_LOGIN_USUARIO or \
           cache.get(chave_ip, 0) >= LIMITE_TENTATIVAS_LOGIN_IP:
            contexto['erro'] = MENSAGEM_BLOQUEIO_LOGIN
            return render(request, 'funcionarios/login.html', contexto)

        if not _recaptcha_valido(request):
            contexto['erro'] = MENSAGEM_RECAPTCHA_INVALIDO
            return render(request, 'funcionarios/login.html', contexto)

        user = authenticate(request, username=username, password=password)

        if user is not None:
            cache.delete(chave_usuario)
            login(request, user)
            return redirect('dashboard')
        else:
            cache.set(chave_usuario, cache.get(chave_usuario, 0) + 1, JANELA_BLOQUEIO_LOGIN)
            cache.set(chave_ip, cache.get(chave_ip, 0) + 1, JANELA_BLOQUEIO_LOGIN)
            contexto['erro'] = MENSAGEM_CREDENCIAL_INVALIDA
            return render(request, 'funcionarios/login.html', contexto)

    return render(request, 'funcionarios/login.html', contexto)


LIMITE_PEDIDOS_SENHA_IP = 5
MENSAGEM_PEDIDO_SENHA_ENVIADO = (
    'Pedido enviado. Se o CPF estiver cadastrado, o RH vai gerar uma nova senha '
    'provisória e entregar a você.'
)


def recuperar_acesso_view(request):
    """Tela pública do "Recuperar acesso": registra o pedido para o RH/DP.

    A resposta é a mesma exista o CPF ou não -- a tela não pode servir para
    descobrir quem tem cadastro.
    """
    if request.user.is_authenticated:
        return redirect('dashboard')

    contexto = {'recaptcha_site_key': settings.RECAPTCHA_SITE_KEY}

    if request.method == 'POST':
        ip = request.META.get('REMOTE_ADDR', 'desconhecido')
        chave_ip = f'pedido_senha:ip:{ip}'

        if cache.get(chave_ip, 0) >= LIMITE_PEDIDOS_SENHA_IP:
            contexto['erro'] = 'Muitos pedidos seguidos. Tente novamente em alguns minutos.'
            return render(request, 'funcionarios/recuperar_acesso.html', contexto)

        if not _recaptcha_valido(request):
            contexto['erro'] = MENSAGEM_RECAPTCHA_INVALIDO
            return render(request, 'funcionarios/recuperar_acesso.html', contexto)

        cache.set(chave_ip, cache.get(chave_ip, 0) + 1, JANELA_BLOQUEIO_LOGIN)

        cpf = ''.join(filter(str.isdigit, request.POST.get('cpf', '')))
        usuario = Usuario.objects.filter(user__username=cpf).first() if cpf else None
        if usuario and not SolicitacaoSenha.pendentes().filter(usuario=usuario).exists():
            SolicitacaoSenha.objects.create(usuario=usuario)

        contexto['enviado'] = True
        contexto['mensagem'] = MENSAGEM_PEDIDO_SENHA_ENVIADO

    return render(request, 'funcionarios/recuperar_acesso.html', contexto)


@login_required
@papel_required('rh', 'dp')
def pedidos_senha_view(request):
    # usuario__user: a tela confere, por pedido, se a conta é de administrador.
    pedidos = SolicitacaoSenha.pendentes().select_related('usuario__funcionario__setor', 'usuario__user')
    return render(request, 'funcionarios/rh/pedidos_senha.html', {'pedidos': pedidos})


@require_POST
def logout_view(request):
    desvincular_push_da_sessao(request)
    logout(request)
    return redirect('login')


@login_required
def trocar_senha_view(request):
    # Serve os dois tipos de conta (colaborador CLT e responsável de empresa
    # terceira) -- os dois têm `senha_provisoria`. Ver `funcionarios/perfis.py`.
    tipo, perfil = perfil_de_acesso(request.user)
    if perfil is None:
        return redirect('dashboard')

    # O corpo do formulário é o mesmo para os dois; só o shell muda, porque o
    # `base.html` só monta a sidebar quando existe `usuario_atual` e um
    # responsável terceiro não tem `Usuario` -- sem isso a tela sai em branco.
    template = (
        'terceiros/trocar_senha.html' if tipo == TIPO_TERCEIRO
        else 'funcionarios/trocar_senha.html'
    )

    if request.method == 'POST':
        form = SetPasswordForm(request.user, request.POST)
        if form.is_valid():
            form.save()
            if perfil.senha_provisoria:
                perfil.senha_provisoria = False
                perfil.save()
            update_session_auth_hash(request, request.user)
            messages.success(request, 'Senha alterada com sucesso.')
            return redirect('dashboard')
    else:
        form = SetPasswordForm(request.user)

    return render(request, template, {
        'form': form,
        'senha_provisoria': perfil.senha_provisoria,
    })


# ---------- Dashboard ----------

@login_required
def dashboard_view(request):
    # Porta de entrada única do sistema: o `login_view` e todo `redirect('dashboard')`
    # espalhado pelo código caem aqui, então é aqui que a conta de responsável de
    # empresa terceira é desviada para o painel dela -- em vez de espalhar a
    # checagem de tipo de conta pelo fluxo de login.
    tipo, perfil = perfil_de_acesso(request.user)

    if tipo == TIPO_TERCEIRO:
        return redirect('terceiros:painel')

    if perfil is None:
        return render(request, 'funcionarios/sem_perfil.html')

    usuario = perfil

    # Colaborador ou Segurança do Trabalho com `acesso_rh` (ex.: analista de DP,
    # estagiário do RH) entra como o RH: painel de RH, não o pessoal.
    if usuario.papel == 'colaborador' and not usuario.eh_rh():
        funcionario = usuario.funcionario
        tipos_iniciais = funcionario.tipos_documentos_iniciais()
        tipos_pendentes = funcionario.tipos_documentos_nunca_enviados()
        total_obrigatorios = len(tipos_iniciais)
        documentos_rejeitados = funcionario.documentos.filter(status='rejeitado')

        solicitacao_ferias = funcionario.solicitacoes_ferias.order_by('-criado_em').first()
        tem_ativa = funcionario.solicitacoes_ferias.exclude(status__in=['aprovada', 'adiada', 'cancelada']).exists()
        aviso_pendente = funcionario.aviso_ferias_pendente_acao()

        hoje = timezone.now().date()
        resultado_ponto = calcular_periodo(funcionario, hoje - timedelta(days=6), hoje)
        for dia in resultado_ponto['dias']:
            texto, cor, pode_solicitar = situacao_do_dia(dia, hoje)
            dia['situacao_texto'] = texto
            dia['situacao_cor'] = cor

        return render(request, 'funcionarios/colaborador/dashboard.html', {
            'funcionario': funcionario,
            'tipos_pendentes': tipos_pendentes,
            'total_obrigatorios': total_obrigatorios,
            'total_enviados': total_obrigatorios - len(tipos_pendentes),
            'documentos_rejeitados': documentos_rejeitados,
            'solicitacao_ferias': solicitacao_ferias,
            'hoje': hoje,
            'tem_ativa': tem_ativa,
            'aviso_pendente': aviso_pendente,
            'ultimos_dias_ponto': resultado_ponto['dias'],
        })

    # Segurança do Trabalho não tem painel de RH: a tela inicial é a fila de fichas.
    if usuario.papel == 'seguranca_trabalho' and not usuario.eh_rh():
        return redirect('listar_fichas_epi')

    return dashboard_rh_view(request)


@login_required
@papel_required('rh', 'dp', 'gestor')
def dashboard_rh_view(request):
    usuario = request.user.usuario
    funcionario_atual = usuario.funcionario

    funcionarios_do_escopo = usuario.funcionarios_que_opera()

    agora = timezone.localtime(timezone.now())
    hoje = agora.date()

    # Férias que vencem em até 30 dias, sem solicitação: único aviso que a tela inicial mantém.
    avisos_sem_solicitacao = AvisoFerias.objects.filter(
        funcionario__in=funcionarios_do_escopo, solicitacoes_geradas__isnull=True,
    )

    if agora.hour < 12:
        saudacao = 'Bom dia'
    elif agora.hour < 18:
        saudacao = 'Boa tarde'
    else:
        saudacao = 'Boa noite'

    return render(request, 'funcionarios/rh/dashboard.html', {
        'saudacao': saudacao,
        'nome_usuario': funcionario_atual.primeiro_nome,
        'data_extenso': data_curta_por_extenso(hoje),
        'avisos_vencendo_30_dias': avisos_sem_solicitacao.filter(data_prevista__lte=hoje + timedelta(days=30)).count(),
        **_contexto_gerir_setores(request, usuario),
    })


# ---------- Gráficos da tela inicial ----------

def _semestre_de(dia):
    return f'{dia.year}-{1 if dia.month <= 6 else 2}'


def _rotulo_semestre(chave):
    ano, semestre = chave.split('-')
    return f'{semestre}º semestre de {ano}'


def _intervalo_semestre(chave):
    """'2026-2' -> (1º/jul/2026, 31/dez/2026). None se a chave for inválida."""
    try:
        ano, semestre = chave.split('-')
        ano, semestre = int(ano), int(semestre)
    except ValueError:
        return None
    if semestre not in (1, 2) or not 2000 <= ano <= 2100:
        return None
    if semestre == 1:
        return date(ano, 1, 1), date(ano, 6, 30)
    return date(ano, 7, 1), date(ano, 12, 31)


def _semestres_disponiveis(escopo, hoje, maximo=12):
    """Do semestre atual para trás, até o primeiro com admissão no escopo (no máximo `maximo`)."""
    primeira = escopo.filter(data_admissao__isnull=False).order_by('data_admissao').values_list('data_admissao', flat=True).first()
    ano, semestre = hoje.year, 1 if hoje.month <= 6 else 2
    limite = _semestre_de(primeira) if primeira else f'{ano}-{semestre}'
    chaves = []
    while len(chaves) < maximo:
        chave = f'{ano}-{semestre}'
        chaves.append(chave)
        if chave <= limite:
            break
        ano, semestre = (ano, 1) if semestre == 2 else (ano - 1, 2)
    return [{'valor': c, 'rotulo': _rotulo_semestre(c)} for c in chaves]


@login_required
@papel_required('rh', 'dp', 'gestor')
def dashboard_dados_view(request):
    """
    Dados dos gráficos da tela inicial, direto do banco e já recortados pelo
    escopo de quem pede (DP/RH: todos; gestor: a equipe).

    grafico=funcionarios_por_setor  -> ativos hoje por setor
    grafico=movimentacao            -> admissões e demissões por setor num semestre
    Filtros: busca (nome do setor), limite (0 = todos), semestre (AAAA-S), serie.
    """
    escopo = request.user.usuario.funcionarios_que_opera()
    hoje = timezone.localdate()
    busca = (request.GET.get('busca') or '').strip()
    try:
        limite = max(0, min(int(request.GET.get('limite', 10)), 200))
    except ValueError:
        limite = 10
    grafico = request.GET.get('grafico')

    if busca:
        escopo = escopo.filter(setor__nome__icontains=busca)

    if grafico == 'funcionarios_por_setor':
        linhas = escopo.filter(status='ativo').values('setor__nome').annotate(total=Count('id')).order_by('-total', 'setor__nome')
        if limite:
            linhas = linhas[:limite]
        return JsonResponse({'setores': [{'nome': l['setor__nome'], 'total': l['total']} for l in linhas]})

    if grafico == 'movimentacao':
        semestres = _semestres_disponiveis(request.user.usuario.funcionarios_que_opera(), hoje)
        chave = request.GET.get('semestre') or semestres[0]['valor']
        intervalo = _intervalo_semestre(chave)
        if intervalo is None:
            return JsonResponse({'erro': 'Semestre inválido.'}, status=400)
        inicio, fim = intervalo
        serie = request.GET.get('serie', 'ambos')
        if serie not in ('ambos', 'admissoes', 'demissoes'):
            serie = 'ambos'

        por_setor = {}
        for campo, nome in (('data_admissao', 'admissoes'), ('data_demissao', 'demissoes')):
            contagem = escopo.filter(**{f'{campo}__range': (inicio, fim)}).values('setor__nome').annotate(total=Count('id'))
            for linha in contagem:
                por_setor.setdefault(linha['setor__nome'], {'admissoes': 0, 'demissoes': 0})[nome] = linha['total']

        def peso(item):
            valores = item[1]
            return valores['admissoes'] + valores['demissoes'] if serie == 'ambos' else valores[serie]

        ordenados = sorted(((n, v) for n, v in por_setor.items() if peso((n, v)) > 0), key=lambda i: (-peso(i), i[0]))
        if limite:
            ordenados = ordenados[:limite]
        return JsonResponse({
            'semestre': chave,
            'rotulo': _rotulo_semestre(chave),
            'semestres': semestres,
            'setores': [{'nome': n, **v} for n, v in ordenados],
            'total_admissoes': sum(v['admissoes'] for v in por_setor.values()),
            'total_demissoes': sum(v['demissoes'] for v in por_setor.values()),
        })

    return JsonResponse({'erro': 'Gráfico desconhecido.'}, status=400)


# ---------- Gerir setores (janela da tela inicial) ----------

def _contexto_gerir_setores(request, usuario):
    """Dados da janela "Gerir setores" -- só para quem tem acesso de RH."""
    if not usuario.eh_rh():
        return {}
    setores = Setor.objects.select_related('gestor').annotate(
        total_ativos=Count('funcionarios', filter=Q(funcionarios__status='ativo'), distinct=True),
    ).order_by('nome')
    return {
        'setores_gerir': setores,
        'gestores_possiveis': Funcionario.objects.filter(status='ativo').order_by('nome'),
        'abrir_gerir_setores': request.GET.get('gerir_setores') == '1',
    }


def _voltar_para_gerir_setores():
    return redirect(f"{reverse('dashboard')}?gerir_setores=1")


def _erros_do_form(form):
    return ' '.join(erro for lista in form.errors.values() for erro in lista)


@login_required
@papel_required('rh')
@require_POST
def criar_setor_view(request):
    form = SetorForm(request.POST)
    if form.is_valid():
        setor = form.save()
        messages.success(request, f'Setor "{setor.nome}" criado.')
    else:
        messages.error(request, _erros_do_form(form))
    return _voltar_para_gerir_setores()


@login_required
@papel_required('rh')
@require_POST
def editar_setor_view(request, setor_id):
    setor = get_object_or_404(Setor, id=setor_id)
    form = SetorForm(request.POST, instance=setor)
    if form.is_valid():
        setor = form.save()
        messages.success(request, f'Setor "{setor.nome}" atualizado.')
    else:
        messages.error(request, _erros_do_form(form))
    return _voltar_para_gerir_setores()


@login_required
@papel_required('rh')
@require_POST
def excluir_setor_view(request, setor_id):
    setor = get_object_or_404(Setor, id=setor_id)
    # A exclusão apagaria em cascata a matriz de EPI e as regras de prêmio do
    # setor, e as pessoas (de qualquer status) são protegidas pelo banco.
    if setor.funcionarios.exists():
        messages.error(request, f'O setor "{setor.nome}" tem funcionários vinculados. Mude-os de setor antes de excluir.')
    elif setor.regras_premio.exists():
        messages.error(request, f'O setor "{setor.nome}" tem regras de prêmio da folha. Remova-as antes de excluir.')
    else:
        nome = setor.nome
        setor.delete()
        messages.success(request, f'Setor "{nome}" excluído.')
    return _voltar_para_gerir_setores()


# ---------- Meu Perfil ----------

@login_required
def meu_perfil_view(request):
    try:
        funcionario = request.user.usuario.funcionario
    except Usuario.DoesNotExist:
        return render(request, 'funcionarios/sem_perfil.html')

    tipos_documentos_filho = TipoDocumento.objects.filter(condicao='filho_menor_idade', obrigatorio=True)

    if request.method == 'POST':
        form = MeuPerfilForm(request.POST, request.FILES, instance=funcionario)

        # Os documentos do filho chegam fora do form: conferidos antes de
        # gravar qualquer coisa, para um arquivo recusado não deixar o perfil
        # salvo pela metade.
        arquivos_filho = {}
        erros_arquivo = []
        for tipo in tipos_documentos_filho:
            arquivo = request.FILES.get(f'documento_filho_{tipo.id}')
            if arquivo:
                try:
                    arquivos_filho[tipo] = validar_upload(arquivo)
                except ValidationError as erro:
                    erros_arquivo.append(f'{tipo.nome}: {erro.messages[0]}')

        if form.is_valid() and not erros_arquivo:
            form.save()

            for tipo, arquivo in arquivos_filho.items():
                Documento.substituir_ou_criar(
                    funcionario=funcionario,
                    tipo_documento=tipo,
                    arquivo=arquivo,
                    enviado_por=request.user,
                )

            avancar_status_por_documentos(funcionario)
            messages.success(request, 'Perfil atualizado com sucesso.')

            return redirect('meu_perfil')

        for erro in erros_arquivo:
            messages.error(request, erro)
    else:
        form = MeuPerfilForm(instance=funcionario)

    tipos_documentos_filho_enviados = set(
        funcionario.documentos.filter(
            tipo_documento__in=tipos_documentos_filho
        ).values_list('tipo_documento_id', flat=True)
    )

    return render(request, 'funcionarios/meu_perfil.html', {
        'atestados_enviados': _atestados_enviados(funcionario),
        'atestado_form': EnviarAtestadoForm(auto_id='envio_atestado_%s'),
        'form': form,
        'foto_form': FotoPerfilForm(instance=funcionario),
        'funcionario': funcionario,
        'tipos_documentos_filho': tipos_documentos_filho,
        'tipos_documentos_filho_enviados': tipos_documentos_filho_enviados,
    })


def _atestados_enviados(funcionario):
    """Os atestados que o colaborador enviou (mais recentes primeiro), com a situação da análise do RH."""
    return funcionario.documentos.filter(tipo_documento__nome=TipoDocumento.NOME_ATESTADO).order_by('-data_upload')[:10]


@login_required
@require_POST
def enviar_atestado_view(request):
    """
    Envio do atestado pelo Meu Perfil: o arquivo e o dia a que ele se refere. O
    gestor confere e encaminha ao RH, que valida (regra de 28/12/2026); quem não
    tem gestor manda direto ao RH. O abono no ponto continua sendo lançado à
    parte (`lancar_atestado`).
    """
    try:
        funcionario = request.user.usuario.funcionario
    except Usuario.DoesNotExist:
        return render(request, 'funcionarios/sem_perfil.html')

    form = EnviarAtestadoForm(request.POST, request.FILES)
    if form.is_valid():
        tipo, _ = TipoDocumento.objects.get_or_create(
            nome=TipoDocumento.NOME_ATESTADO, defaults={'permite_varios': True},
        )
        tem_gestor = Usuario.gestores_de(funcionario).exists()
        documento = Documento.substituir_ou_criar(
            funcionario=funcionario,
            tipo_documento=tipo,
            arquivo=form.cleaned_data['arquivo'],
            enviado_por=request.user,
            data_referencia=form.cleaned_data['data_referencia'],
            status='pendente_gestor' if tem_gestor else 'pendente',
        )
        notificacoes.atestado_enviado(documento)
        messages.success(
            request,
            'Atestado enviado. O seu gestor vai conferir e encaminhar ao RH.' if tem_gestor
            else 'Atestado enviado. O RH vai conferir.',
        )
    else:
        erros = ' '.join(erro for lista in form.errors.values() for erro in lista)
        messages.error(request, f'Não foi possível enviar o atestado. {erros}')
    return redirect(reverse('meu_perfil') + '#atestados')


@login_required
def atualizar_foto_view(request):
    try:
        funcionario = request.user.usuario.funcionario
    except Usuario.DoesNotExist:
        return render(request, 'funcionarios/sem_perfil.html')

    if request.method == 'POST':
        form = FotoPerfilForm(request.POST, request.FILES, instance=funcionario)
        if form.is_valid():
            form.save()
            messages.success(request, 'Foto atualizada com sucesso.')
        else:
            messages.error(request, 'Não foi possível atualizar a foto. Verifique o arquivo enviado.')

    return redirect('meu_perfil')


@login_required
def ver_foto_funcionario_view(request, funcionario_id):
    """
    Foto de perfil: o próprio colaborador, quem opera ele (DP/RH, gestor da
    equipe) e a Segurança do Trabalho, que abre a ficha de EPI de qualquer um
    -- a mesma regra das fichas. Para os demais, 404 em vez de redirect com
    mensagem: quem pede a foto é um <img>, não uma pessoa.
    """
    funcionario = get_object_or_404(Funcionario, id=funcionario_id)
    usuario = usuario_de(request.user)
    if usuario is None or not funcionario.foto:
        raise Http404
    if not (usuario.funcionario_id == funcionario.id or usuario.opera(funcionario) or usuario.eh_seguranca_ou_rh()):
        raise Http404
    return resposta_de_arquivo_revalidada(request, funcionario.foto)


# ---------- Documentos ----------

def avancar_status_por_documentos(funcionario):
    if funcionario.status == 'pendente_documentos' and funcionario.documentos_iniciais_completos():
        funcionario.status = 'aguardando_contrato'
        funcionario.save()
    elif funcionario.status == 'aguardando_assinatura' and funcionario.todos_documentos_enviados():
        funcionario.status = 'em_validacao'
        funcionario.save()


@login_required
def enviar_documento_view(request):
    try:
        funcionario = request.user.usuario.funcionario
    except Usuario.DoesNotExist:
        return render(request, 'funcionarios/sem_perfil.html')

    if request.method == 'POST':
        form = EnviarDocumentoForm(request.POST, request.FILES, funcionario=funcionario)
        if form.is_valid():
            documento = Documento.substituir_ou_criar(
                funcionario=funcionario,
                tipo_documento=form.cleaned_data['tipo_documento'],
                arquivo=form.cleaned_data['arquivo'],
                enviado_por=request.user,
            )
            avancar_status_por_documentos(funcionario)
            if documento.tipo_documento.eh_contrato:
                notificacoes.contrato_assinado_enviado(documento)
            messages.success(request, 'Documento enviado com sucesso.')

            if request.POST.get('origem') == 'meus_documentos':
                return redirect('meus_documentos')
            elif request.POST.get('origem') == 'assinatura_gov':
                return redirect('minhas_assinaturas')
            return redirect('enviar_documento')
        tipo_preselecionado = False
    else:
        tipo_id = request.GET.get('tipo')
        form = EnviarDocumentoForm(funcionario=funcionario, initial={'tipo_documento': tipo_id} if tipo_id else None)
        tipo_preselecionado = bool(tipo_id)

    return render(request, 'funcionarios/enviar_documento.html', {
        'form': form,
        'tipo_preselecionado': tipo_preselecionado,
    })


@login_required
def meus_documentos_view(request):
    try:
        funcionario = request.user.usuario.funcionario
    except Usuario.DoesNotExist:
        return render(request, 'funcionarios/sem_perfil.html')

    # O atestado fica no Meu Perfil.
    documentos = (
        funcionario.documentos.exclude(tipo_documento__eh_contrato=True)
        .exclude(tipo_documento__nome=TipoDocumento.NOME_ATESTADO).order_by('-data_upload')
    )
    contrato_documento = funcionario.documentos.filter(tipo_documento__eh_contrato=True).first()
    comodatos = funcionario.comodatos.exclude(status='aguardando_contrato').order_by('-gerado_em')
    # Só aparece para o colaborador depois que o PDF foi gerado.
    fichas_epi = funcionario.fichas_epi.exclude(arquivo_gerado='').exclude(arquivo_gerado__isnull=True).order_by('-gerado_em')
    # Termos de advertência de EPI aprovados pelo gestor, para assinar.
    advertencias_epi = (
        funcionario.ocorrencias_epi.filter(tipo='advertencia', status_advertencia='aprovada')
        .exclude(arquivo_advertencia='').exclude(arquivo_advertencia__isnull=True).order_by('-criado_em')
    )

    tipos_obrigatorios = funcionario.tipos_documentos_iniciais()
    tipos_pendentes = funcionario.tipos_documentos_nunca_enviados()
    total_obrigatorios = len(tipos_obrigatorios)
    total_enviados = total_obrigatorios - len(tipos_pendentes)
    tipos_opcionais = funcionario.tipos_documentos_opcionais()

    return render(request, 'funcionarios/meus_documentos.html', {
        'documentos': documentos,
        'tipos_pendentes': tipos_pendentes,
        'total_obrigatorios': total_obrigatorios,
        'total_enviados': total_enviados,
        'contrato_documento': contrato_documento,
        'tipos_opcionais': tipos_opcionais,
        'funcionario': funcionario,
        'comodatos':comodatos,
        'fichas_epi': fichas_epi,
        'advertencias_epi': advertencias_epi,
    })


@login_required
def assinatura_gov_view(request):
    try:
        funcionario = request.user.usuario.funcionario
    except Usuario.DoesNotExist:
        return render(request, 'funcionarios/sem_perfil.html')

    contrato_documento = funcionario.documentos.filter(tipo_documento__eh_contrato=True).first()
    # Termos e fichas só entram enquanto esperam a assinatura e já têm o PDF gerado.
    comodatos = (
        funcionario.comodatos.filter(status='aguardando_assinatura')
        .exclude(arquivo_gerado='').exclude(arquivo_gerado__isnull=True).order_by('-gerado_em')
    )
    fichas_epi = (
        funcionario.fichas_epi.filter(status='aguardando_assinatura')
        .exclude(arquivo_gerado='').exclude(arquivo_gerado__isnull=True).order_by('-gerado_em')
    )

    advertencias_epi = (
        funcionario.ocorrencias_epi.filter(status_assinatura='aguardando_assinatura')
        .exclude(arquivo_advertencia='').exclude(arquivo_advertencia__isnull=True).order_by('-criado_em')
    )

    return render(request, 'funcionarios/assinatura_gov.html', {
        'contrato_documento': contrato_documento,
        'comodatos': comodatos,
        'fichas_epi': fichas_epi,
        'advertencias_epi': advertencias_epi,
    })


@login_required
@xframe_options_sameorigin  # o detalhe do funcionário exibe o documento num popup (iframe), dentro do próprio sistema
def ver_documento_view(request, documento_id):
    documento = get_object_or_404(Documento, id=documento_id)

    if not _pode_ver_documentos_de(request.user, documento.funcionario):
        messages.error(request, 'Você não tem permissão para acessar este documento.')
        return redirect('dashboard')

    return resposta_de_arquivo(documento.arquivo, documento.nome_arquivo)


def _pode_ver_documentos_de(user, funcionario):
    """O dono, o RH/DP e o gestor da equipe."""
    usuario = Usuario.objects.filter(user=user).first()
    return usuario is not None and (
        usuario.funcionario_id == funcionario.id
        or usuario.eh_dp_ou_rh()
        or (usuario.papel == 'gestor' and usuario.opera(funcionario))
    )


@login_required
@xframe_options_sameorigin  # a tela de comodatos exibe o termo num iframe, dentro do próprio sistema
def ver_comodato_view(request, comodato_id, versao):
    """Serve o termo de comodato (gerado ou assinado) só para quem pode vê-lo."""
    if versao not in ('gerado', 'assinado'):
        raise Http404
    comodato = get_object_or_404(TermoComodato.objects.select_related('funcionario'), id=comodato_id)

    try:
        usuario = request.user.usuario
    except Usuario.DoesNotExist:
        messages.error(request, 'Você não tem permissão para acessar este termo.')
        return redirect('dashboard')

    eh_dono = usuario.funcionario_id == comodato.funcionario_id
    eh_rh = usuario.eh_dp_ou_rh()
    eh_gestor_da_equipe = usuario.papel == 'gestor' and usuario.opera(comodato.funcionario)

    if not (eh_dono or eh_rh or eh_gestor_da_equipe):
        messages.error(request, 'Você não tem permissão para acessar este termo.')
        return redirect('dashboard')

    arquivo = comodato.arquivo_assinado if versao == 'assinado' else comodato.arquivo_gerado
    if not arquivo:
        raise Http404('Termo não disponível.')

    return resposta_de_arquivo(arquivo)


# ---------- Funcionários (RH / Gestor) ----------

@login_required
@papel_required('rh', 'dp', 'gestor', 'seguranca_trabalho')
def listar_funcionarios_view(request):
    usuario = request.user.usuario
    tem_acesso_total = usuario.eh_dp_ou_rh()
    # Segurança do Trabalho: todos os funcionários, mas cada linha abre só a ficha de EPI.
    modo_epi = usuario.so_seguranca_trabalho()
    escopo = request.GET.get('escopo', 'todos') if tem_acesso_total else 'meu_setor'
    status_filtro = request.GET.get('status', 'ativo')
    busca = request.GET.get('busca', '').strip()

    if modo_epi:
        base_qs = Funcionario.objects.all()
    elif not tem_acesso_total:
        # O gestor vê a equipe: o setor dele e os setores em que é o responsável.
        base_qs = usuario.equipe()
    elif escopo == 'todos':
        base_qs = Funcionario.objects.all()
    else:
        base_qs = Funcionario.objects.filter(setor=usuario.funcionario.setor)

    contagem_ativos = base_qs.filter(status='ativo').count()
    contagem_pendentes = base_qs.filter(status__in=STATUS_ONBOARDING).count()
    contagem_inativos = base_qs.filter(status='inativo').count()

    if status_filtro == 'pendente':
        funcionarios = base_qs.filter(status__in=STATUS_ONBOARDING)
    else:
        funcionarios = base_qs.filter(status=status_filtro)

    if busca and modo_epi:
        # Sem CPF: a Segurança não vê o CPF, então também não o usa para achar alguém.
        funcionarios = funcionarios.filter(
            Q(nome__icontains=busca) | Q(matricula__icontains=busca) | Q(setor__nome__icontains=busca)
        )
    elif busca:
        funcionarios = funcionarios.filter(
            Q(nome__icontains=busca) | Q(cpf__icontains=busca)
        )

    funcionarios = funcionarios.select_related('setor').order_by('nome')

    paginator = Paginator(funcionarios, 50)
    numero_pagina = request.GET.get('page', 1)
    pagina = paginator.get_page(numero_pagina)

    intervalo_paginas = paginator.get_elided_page_range(
        pagina.number, on_each_side=2, on_ends=1
    )

    return render(request, 'funcionarios/rh/listar_funcionarios.html', {
        'pagina': pagina,
        'intervalo_paginas': intervalo_paginas,
        'status_filtro': status_filtro,
        'busca': busca,
        'contagem_ativos': contagem_ativos,
        'contagem_pendentes': contagem_pendentes,
        'contagem_inativos': contagem_inativos,
        'tem_acesso_total': tem_acesso_total,
        'modo_epi': modo_epi,
        'escopo': escopo,
    })


@login_required
@papel_required('rh', 'dp', 'gestor')
@never_cache  # mostra a senha gerada: o "voltar" do navegador não pode reexibi-la
def cadastrar_funcionario_view(request):
    if request.method == 'POST':
        form = PreCadastroFuncionarioForm(request.POST)
        jornada_form = JornadaOpcionalForm(request.POST)
        if form.is_valid() and jornada_form.is_valid():
            funcionario = form.save(commit=False)
            funcionario.status = 'pendente_documentos'
            funcionario.save()

            horario = jornada_form.cleaned_data.get('horario')
            if horario:
                FuncionarioJornada.objects.create(
                    funcionario=funcionario,
                    data_inicio=funcionario.data_admissao or timezone.now().date(),
                    horario=horario,
                )

            senha_gerada = secrets.token_urlsafe(9)

            user = User.objects.create_user(
                username=funcionario.cpf,
                password=senha_gerada,
            )

            Usuario.objects.create(
                user=user,
                funcionario=funcionario,
                papel='colaborador',
                senha_provisoria=True,
            )

            return render(request, 'funcionarios/rh/senha_gerada.html', {
                'funcionario': funcionario,
                'username': user.username,
                'senha_gerada': senha_gerada,
            })
    else:
        form = PreCadastroFuncionarioForm()
        jornada_form = JornadaOpcionalForm()

    return render(request, 'funcionarios/rh/cadastrar_funcionario.html', {
        'form': form,
        'jornada_form': jornada_form,
    })


@login_required
@papel_required('rh', 'dp', 'gestor')
def detalhe_funcionario_view(request, funcionario_id):
    usuario = request.user.usuario
    funcionario = get_object_or_404(Funcionario, id=funcionario_id)

    if not usuario.opera(funcionario):
        messages.error(request, 'Você não tem permissão para ver este funcionário.')
        return redirect('listar_funcionarios')

    avancar_status_por_documentos(funcionario)

    return render(
        request, 'funcionarios/rh/detalhe_funcionario.html', _contexto_detalhe_funcionario(funcionario, usuario),
    )


def _contexto_detalhe_funcionario(funcionario, usuario, dados_form=None):
    documentos = funcionario.documentos.all().order_by('-data_upload')

    tipos_obrigatorios = funcionario.tipos_documentos_obrigatorios()
    # ordenado do mais antigo pro mais novo: se sobrar mais de um Documento do mesmo tipo
    # (dados legados de antes da substituição por upsert), o dict fica com o mais recente.
    documentos_por_tipo = {
        documento.tipo_documento_id: documento
        for documento in funcionario.documentos.order_by('data_upload')
    }
    checklist_documentos = [
        {'tipo': tipo, 'documento': documentos_por_tipo.get(tipo.id)}
        for tipo in tipos_obrigatorios
    ]
    total_obrigatorios = len(tipos_obrigatorios)
    total_enviados_obrigatorios = sum(
        1 for item in checklist_documentos if item['documento'] and item['documento'].status != 'rejeitado'
    )
    pode_validar = funcionario.status == 'em_validacao' and funcionario.documentos_todos_aprovados()

    return {
        'funcionario': funcionario,
        'documentos': documentos,
        'checklist_documentos': checklist_documentos,
        'total_obrigatorios': total_obrigatorios,
        'total_enviados_obrigatorios': total_enviados_obrigatorios,
        'pode_validar': pode_validar,
        'jornada_vigente': FuncionarioJornada.vigente_em(funcionario, timezone.now().date()),
        'jornada_form': FuncionarioJornadaForm(),
        'dados_form': dados_form or DadosCadastraisForm(instance=funcionario),
        'atestados': funcionario.atestados.select_related('lancado_por__usuario__funcionario')[:10],
        'atestado_form': AtestadoForm(auto_id='atestado_%s', funcionario=funcionario),  # a jornada também tem `data_inicio`
        # Só termos já devolvidos assinados. Rejeitado volta a aguardar assinatura e sai
        # daqui até o colaborador reenviar; o acompanhamento completo fica na lista de comodatos.
        'comodatos': funcionario.comodatos.exclude(arquivo_assinado='').exclude(arquivo_assinado__isnull=True)
            .exclude(status='aguardando_assinatura')
            .prefetch_related('itens__item_catalogo').order_by('-gerado_em'),
        'motivo_nao_inativa': usuario.motivo_para_nao_inativar(funcionario),
    }


@login_required
@papel_required('rh', 'dp', 'gestor')
def editar_dados_funcionario_view(request, funcionario_id):
    usuario = request.user.usuario
    funcionario = get_object_or_404(Funcionario, id=funcionario_id)

    if not usuario.eh_dp_ou_rh():
        messages.error(request, 'Você não tem permissão para essa ação.')
        return redirect('detalhe_funcionario', funcionario_id=funcionario.id)

    # Salário, cargo e setor: segue quem altera o cadastro (`Usuario.funcionarios_que_altera`).
    if not usuario.pode_alterar_ponto_e_folha_de(funcionario):
        messages.error(request, MENSAGEM_ALTERACAO_RESTRITA)
        return redirect('detalhe_funcionario', funcionario_id=funcionario.id)

    if request.method == 'POST':
        form = DadosCadastraisForm(request.POST, instance=funcionario)
        if form.is_valid():
            form.save()
            messages.success(request, 'Dados atualizados com sucesso.')
        else:
            # Volta para a ficha com o form preenchido: o erro aparece ao lado do
            # campo e o que foi digitado não se perde (um redirect descartaria os dois).
            messages.error(request, 'Não foi possível salvar. Corrija o campo destacado.')
            funcionario.refresh_from_db()  # o form inválido já mexeu na instância
            return render(
                request, 'funcionarios/rh/detalhe_funcionario.html',
                _contexto_detalhe_funcionario(funcionario, usuario, dados_form=form),
            )

    return redirect('detalhe_funcionario', funcionario_id=funcionario.id)


@login_required
@papel_required('rh', 'dp', 'gestor')
def lancar_atestado_view(request, funcionario_id):
    """
    Abono por atestado: nos dias do período o espelho mostra "Atestado", sem
    falta nem desconto, e a assiduidade não se perde. O RH lança para todos; o
    gestor, para a equipe dele, e só vale depois que o RH aprova. Mês com a
    folha fechada não muda. Volta para `proxima` (o espelho) ou para a ficha.
    """
    usuario = request.user.usuario
    funcionario = get_object_or_404(Funcionario, id=funcionario_id)

    if not usuario.opera(funcionario):
        messages.error(request, 'Você não tem permissão para essa ação.')
        return redirect('dashboard')

    if request.method == 'POST' and not usuario.pode_alterar_ponto_e_folha_de(funcionario):
        messages.error(request, MENSAGEM_ALTERACAO_RESTRITA)
    elif request.method == 'POST':
        form = AtestadoForm(request.POST, request.FILES, funcionario=funcionario)
        fechados = (
            competencias_fechadas((form.cleaned_data['data_inicio'], form.cleaned_data['data_fim']))
            if form.is_valid() else ()
        )
        if fechados:
            messages.error(request, mensagem_folha_fechada(fechados))
        elif form.is_valid() and aprovacao.precisa_do_rh(request.user):
            atestado = form.save(commit=False)
            horas = f' ({atestado.horas_abonadas_texto} abonadas)' if atestado.minutos_abonados else ''
            periodo = f'{atestado.data_inicio:%d/%m/%Y} a {atestado.data_fim:%d/%m/%Y}'
            aprovacao.registrar(
                request.user, 'atestado_lancar', funcionario,
                f'atestado:{atestado.data_inicio:%Y-%m-%d}:{atestado.data_fim:%Y-%m-%d}',
                f'Atestado de {periodo}', valor_novo=f'abonar{horas}', motivo=atestado.motivo,
                data_inicio=atestado.data_inicio, data_fim=atestado.data_fim,
                dados={'minutos_abonados': atestado.minutos_abonados}, arquivo=form.cleaned_data['arquivo'],
            )
            messages.success(
                request, f'Atestado de {funcionario.nome} ({periodo}) enviado ao RH. Só vale depois da aprovação.',
            )
        elif form.is_valid():
            atestado = form.save(commit=False)
            atestado.funcionario = funcionario
            atestado.lancado_por = request.user
            atestado.save()
            aprovacao.superar(
                funcionario, [f'atestado:{atestado.data_inicio:%Y-%m-%d}:{atestado.data_fim:%Y-%m-%d}'], request.user,
            )
            if atestado.minutos_abonados:
                messages.success(
                    request,
                    f'Atestado de comparecimento de {funcionario.nome} lançado em {atestado.data_inicio:%d/%m/%Y}: '
                    f'{atestado.minutos_abonados // 60:02d}:{atestado.minutos_abonados % 60:02d} abonadas. '
                    'O resto da jornada do dia continua valendo.',
                )
            else:
                messages.success(
                    request,
                    f'Atestado de {funcionario.nome} lançado: {atestado.data_inicio:%d/%m/%Y} a {atestado.data_fim:%d/%m/%Y}. '
                    'Esses dias não contam como falta nem tiram a assiduidade.',
                )
        else:
            erros = ' '.join(erro for lista in form.errors.values() for erro in lista)
            messages.error(request, f'Não foi possível lançar o atestado. {erros}')

    return _voltar_do_atestado(request, funcionario)


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def abonar_horas_view(request, funcionario_id):
    """
    "Abonar horas" do Espelho e cálculo: num dia, abona as horas de falta por um
    motivo que não é atestado. Mesmas regras do atestado: o RH lança para todos;
    o do gestor só vale depois que o RH aprova; mês com a folha fechada não muda.
    """
    usuario = request.user.usuario
    funcionario = get_object_or_404(Funcionario, id=funcionario_id)

    if not usuario.opera(funcionario):
        messages.error(request, 'Você não tem permissão para essa ação.')
        return redirect('dashboard')

    form = AbonoHorasForm(request.POST)
    if not usuario.pode_alterar_ponto_e_folha_de(funcionario):
        messages.error(request, MENSAGEM_ALTERACAO_RESTRITA)
    elif not form.is_valid():
        erros = ' '.join(erro for lista in form.errors.values() for erro in lista)
        messages.error(request, f'Não foi possível abonar as horas. {erros}')
    elif fechados := competencias_fechadas((form.cleaned_data['data'], form.cleaned_data['data'])):
        messages.error(request, mensagem_folha_fechada(fechados))
    else:
        dia = form.cleaned_data['data']
        abono = Atestado(
            funcionario=funcionario, data_inicio=dia, data_fim=dia, motivo=form.cleaned_data['motivo'],
            minutos_abonados=form.cleaned_data['horas'], abono_de_horas=True, lancado_por=request.user,
        )
        chave = f'abono-horas:{dia:%Y-%m-%d}'
        if aprovacao.precisa_do_rh(request.user):
            aprovacao.registrar(
                request.user, 'horas_abonar', funcionario, chave, f'Abono de horas de {dia:%d/%m/%Y}',
                valor_novo=f'abonar {abono.horas_abonadas_texto}', motivo=abono.motivo, data_inicio=dia, data_fim=dia,
                dados={'minutos_abonados': abono.minutos_abonados},
            )
            messages.success(
                request,
                f'Abono de {abono.horas_abonadas_texto} de {funcionario.nome} em {dia:%d/%m/%Y} enviado ao RH. '
                'Só vale depois da aprovação.',
            )
        else:
            abono.save()
            aprovacao.superar(funcionario, [chave], request.user)
            messages.success(
                request, f'{abono.horas_abonadas_texto} abonadas para {funcionario.nome} em {dia:%d/%m/%Y}: {abono.motivo}.',
            )

    return _voltar_do_atestado(request, funcionario)


@login_required
def ver_atestado_view(request, atestado_id):
    """O arquivo anexado ao lançar o atestado: para quem pode ver os documentos da pessoa."""
    atestado = get_object_or_404(Atestado.objects.select_related('funcionario'), id=atestado_id)
    if not _pode_ver_documentos_de(request.user, atestado.funcionario):
        messages.error(request, 'Você não tem permissão para acessar este documento.')
        return redirect('dashboard')
    if not atestado.arquivo:
        raise Http404
    return resposta_de_arquivo(atestado.arquivo)


def _voltar_do_atestado(request, funcionario):
    proxima = request.POST.get('proxima')
    if proxima and url_has_allowed_host_and_scheme(proxima, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(proxima)
    return redirect('detalhe_funcionario', funcionario_id=funcionario.id)


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def excluir_atestado_view(request, atestado_id):
    """
    Apaga um atestado ou abono de horas lançado errado (data trocada, por exemplo); quem pode
    lançar para a pessoa pode excluir. Mês com a folha fechada não muda.
    """
    usuario = request.user.usuario
    atestado = get_object_or_404(Atestado.objects.select_related('funcionario'), id=atestado_id)
    funcionario = atestado.funcionario

    if not usuario.opera(funcionario):
        messages.error(request, 'Você não tem permissão para essa ação.')
        return redirect('dashboard')

    periodo = f'{atestado.data_inicio:%d/%m/%Y} a {atestado.data_fim:%d/%m/%Y}'
    if atestado.abono_de_horas:
        tipo, nome, periodo = 'horas_excluir', 'Abono de horas', f'{atestado.data_inicio:%d/%m/%Y}'
    else:
        tipo, nome = 'atestado_excluir', 'Atestado'

    fechados = competencias_fechadas((atestado.data_inicio, atestado.data_fim))
    if not usuario.pode_alterar_ponto_e_folha_de(funcionario):
        messages.error(request, MENSAGEM_ALTERACAO_RESTRITA)
    elif fechados:
        messages.error(request, mensagem_folha_fechada(fechados))
    elif aprovacao.precisa_do_rh(request.user) and aprovacao.foi_o_rh(atestado.lancado_por):
        messages.error(request, f'{nome} lançado pelo RH. Para excluir, fale com o RH.')
    elif aprovacao.precisa_do_rh(request.user):
        horas = f' {atestado.horas_abonadas_texto}' if atestado.abono_de_horas else ''
        aprovacao.registrar(
            request.user, tipo, funcionario, f'atestado-excluir:{atestado.id}', f'{nome} de {periodo}',
            valor_anterior=f'abonado{horas}', valor_novo='excluir', data_inicio=atestado.data_inicio, data_fim=atestado.data_fim,
            dados={'atestado_id': atestado.id},
        )
        messages.success(
            request, f'Exclusão do {nome.lower()} de {funcionario.nome} ({periodo}) enviada ao RH. Só vale depois da aprovação.',
        )
    else:
        aprovacao.superar(funcionario, [f'atestado-excluir:{atestado.id}'], request.user)
        atestado.delete()
        messages.success(
            request,
            f'{nome} de {funcionario.nome} ({periodo}) excluído. '
            'Se a folha do mês já foi calculada, recalcule o ponto da pessoa no fechamento.',
        )
    return _voltar_do_atestado(request, funcionario)


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
@never_cache  # mostra a senha gerada: o "voltar" do navegador não pode reexibi-la
def gerar_acesso_funcionario_view(request, funcionario_id):
    usuario = request.user.usuario
    funcionario = get_object_or_404(Funcionario, id=funcionario_id)

    if not usuario.opera(funcionario):
        messages.error(request, 'Você não tem permissão para essa ação.')
        return redirect('listar_funcionarios')

    if hasattr(funcionario, 'usuario'):
        messages.error(request, 'Este funcionário já possui acesso ao sistema.')
        return redirect('detalhe_funcionario', funcionario_id=funcionario.id)

    if not funcionario.cpf:
        messages.error(request, 'Este funcionário não tem CPF cadastrado. Preencha o CPF antes de gerar o acesso.')
        return redirect('detalhe_funcionario', funcionario_id=funcionario.id)

    senha_gerada = secrets.token_urlsafe(9)

    user = User.objects.create_user(
        username=funcionario.cpf,
        password=senha_gerada,
    )

    Usuario.objects.create(
        user=user,
        funcionario=funcionario,
        papel='colaborador',
        senha_provisoria=True,
    )

    return render(request, 'funcionarios/rh/senha_gerada.html', {
        'funcionario': funcionario,
        'username': user.username,
        'senha_gerada': senha_gerada,
    })


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
@never_cache  # mostra a senha gerada: o "voltar" do navegador não pode reexibi-la
def resetar_senha_funcionario_view(request, funcionario_id):
    usuario = request.user.usuario
    funcionario = get_object_or_404(Funcionario, id=funcionario_id)

    if not usuario.opera(funcionario):
        messages.error(request, 'Você não tem permissão para essa ação.')
        return redirect('listar_funcionarios')

    if not hasattr(funcionario, 'usuario'):
        messages.error(request, 'Este funcionário ainda não tem acesso ao sistema.')
        return redirect('detalhe_funcionario', funcionario_id=funcionario.id)

    if not usuario.pode_redefinir_senha_de(funcionario.usuario):
        messages.error(request, funcionario.usuario.aviso_senha_restrita())
        return redirect('detalhe_funcionario', funcionario_id=funcionario.id)

    senha_gerada = secrets.token_urlsafe(9)
    funcionario.usuario.user.set_password(senha_gerada)
    funcionario.usuario.user.save()
    funcionario.usuario.senha_provisoria = True
    funcionario.usuario.save()
    SolicitacaoSenha.pendentes().filter(usuario=funcionario.usuario).update(
        atendida_em=timezone.now(), atendida_por=request.user,
    )

    return render(request, 'funcionarios/rh/senha_gerada.html', {
        'funcionario': funcionario,
        'username': funcionario.usuario.user.username,
        'senha_gerada': senha_gerada,
        'reset_senha': True,
    })


@login_required
@papel_required('rh')  # conceder acesso_rh é exclusivo de RH: o DP não se promove sozinho
@require_POST
def alternar_acesso_rh_view(request, funcionario_id):
    funcionario = get_object_or_404(Funcionario, id=funcionario_id)

    if not hasattr(funcionario, 'usuario'):
        messages.error(request, 'Este funcionário ainda não tem acesso ao sistema.')
        return redirect('detalhe_funcionario', funcionario_id=funcionario.id)

    usuario = funcionario.usuario
    usuario.acesso_rh = not usuario.acesso_rh
    usuario.save()

    if usuario.acesso_rh:
        messages.success(request, f'Acesso ao RH concedido para {funcionario.nome}.')
    else:
        messages.success(request, f'Acesso ao RH removido de {funcionario.nome}.')

    return redirect('detalhe_funcionario', funcionario_id=funcionario.id)


@login_required
@papel_required('rh')  # como o acesso de RH: quem dá perfil no sistema é o RH, não o DP
@require_POST
def alternar_seguranca_trabalho_view(request, funcionario_id):
    """
    Liga/desliga o perfil de Segurança do Trabalho (`Usuario.so_seguranca_trabalho`).
    Só troca entre Colaborador e Segurança do Trabalho: gestor, DP e RH têm o
    papel definido em outro lugar e não são rebaixados por este botão.
    """
    funcionario = get_object_or_404(Funcionario, id=funcionario_id)

    if not hasattr(funcionario, 'usuario'):
        messages.error(request, 'Este funcionário ainda não tem acesso ao sistema.')
        return redirect('detalhe_funcionario', funcionario_id=funcionario.id)

    usuario = funcionario.usuario
    if not usuario.perfil_seguranca_alternavel():
        messages.error(
            request,
            f'{funcionario.nome} tem o papel {usuario.get_papel_display()}. '
            'O perfil de Segurança do Trabalho é dado só a quem é Colaborador.',
        )
        return redirect('detalhe_funcionario', funcionario_id=funcionario.id)

    usuario.papel = 'colaborador' if usuario.papel == 'seguranca_trabalho' else 'seguranca_trabalho'
    usuario.save(update_fields=['papel'])

    if usuario.papel == 'seguranca_trabalho':
        messages.success(request, f'{funcionario.nome} agora tem o perfil de Segurança do Trabalho.')
    else:
        messages.success(request, f'Perfil de Segurança do Trabalho removido de {funcionario.nome}.')

    return redirect('detalhe_funcionario', funcionario_id=funcionario.id)


def _pendencias_de_devolucao(funcionario):
    """O que quem foi inativado ainda tem da empresa -- lembrete para o RH cobrar a devolução."""
    pendencias = []
    if FichaEPI.com_devolucao_pendente().filter(funcionario=funcionario).exists():
        pendencias.append('EPI')
    if funcionario.comodatos.filter(status__in=('ativo', 'devolvido_parcial')).exists():
        pendencias.append('item de comodato')
    return pendencias


@login_required
@papel_required('rh', 'dp')
@require_POST
def inativar_funcionario_view(request, funcionario_id):
    """
    Desligamento: o RH/DP inativa quem saiu da empresa. O status 'inativo' faz
    o resto, como já fazia na importação da planilha: a pessoa não entra mais
    no sistema e cai da sessão aberta (`perfis.acesso_encerrado`), sai do
    relógio na próxima sincronização (`ponto.services.enfileirar_sincronizacao`),
    dos fechamentos de folha novos, do espelho por setor e dos avisos no
    celular. O histórico (ponto, folha, documentos) continua na ficha.
    """
    usuario = request.user.usuario
    funcionario = get_object_or_404(Funcionario, id=funcionario_id)

    motivo = usuario.motivo_para_nao_inativar(funcionario)
    if motivo:
        messages.error(request, motivo)
    elif funcionario.status == 'inativo':
        messages.info(request, f'{funcionario.nome} já está inativo.')
    else:
        funcionario.status = 'inativo'
        funcionario.data_demissao = timezone.localdate()
        funcionario.save(update_fields=['status', 'data_demissao'])
        messages.success(
            request,
            f'{funcionario.nome} inativado. Não entra mais no sistema e sai do relógio na próxima sincronização.',
        )
        pendencias = _pendencias_de_devolucao(funcionario)
        if pendencias:
            messages.warning(request, f'{funcionario.primeiro_nome} ainda tem {" e ".join(pendencias)} a devolver.')

    return redirect('detalhe_funcionario', funcionario_id=funcionario.id)


@login_required
@papel_required('rh', 'dp')
@require_POST
def reativar_funcionario_view(request, funcionario_id):
    """Desfaz o desligamento (inativação por engano, recontratação): volta a ativo, com a senha que tinha."""
    usuario = request.user.usuario
    funcionario = get_object_or_404(Funcionario, id=funcionario_id)

    motivo = usuario.motivo_para_nao_inativar(funcionario)
    if motivo:
        messages.error(request, motivo)
    elif funcionario.status != 'inativo':
        messages.info(request, f'{funcionario.nome} já está ativo.')
    else:
        funcionario.status = 'ativo'
        funcionario.data_demissao = None
        funcionario.save(update_fields=['status', 'data_demissao'])
        messages.success(
            request,
            f'{funcionario.nome} reativado. Volta a entrar no sistema e é cadastrado no relógio na próxima sincronização.',
        )

    return redirect('detalhe_funcionario', funcionario_id=funcionario.id)


@login_required
@papel_required('rh', 'dp')
@require_POST
def gerar_contrato_view(request, funcionario_id):
    funcionario = get_object_or_404(Funcionario, id=funcionario_id)

    if funcionario.status not in ('aguardando_contrato', 'aguardando_assinatura'):
        messages.error(request, 'O contrato só pode ser gerado depois que os documentos iniciais forem enviados.')
        return redirect('detalhe_funcionario', funcionario_id=funcionario.id)

    if not funcionario.dados_contrato_completos():
        messages.error(request, 'Preencha cargo, salário e endereço antes de gerar o contrato.')
        return redirect('detalhe_funcionario', funcionario_id=funcionario.id)

    contexto = {
        'funcionario': funcionario,
        'cpf_formatado': formatar_cpf(funcionario.cpf),
        'salario_formatado': formatar_moeda(funcionario.salario),
        'salario_extenso': salario_por_extenso(funcionario.salario),
        'eh_qualidade': funcionario.setor.usa_contrato_qualidade,
        'data_extenso': data_por_extenso(timezone.now().date()),
    }
    html = render_to_string('funcionarios/contratos/contrato_experiencia.html', contexto)

    buffer = io.BytesIO()
    pisa_status = pisa.CreatePDF(html, dest=buffer)
    if pisa_status.err:
        messages.error(request, 'Não foi possível gerar o contrato. Tente novamente.')
        return redirect('detalhe_funcionario', funcionario_id=funcionario.id)

    pdf_bytes = buffer.getvalue()
    nome_arquivo = f'contrato_{funcionario.cpf}.pdf'

    tipo_contrato, _ = TipoDocumento.objects.get_or_create(
        nome='Contrato de Trabalho',
        defaults={'obrigatorio': True, 'eh_contrato': True, 'condicao': 'sempre'},
    )
    Documento.substituir_ou_criar(
        funcionario=funcionario,
        tipo_documento=tipo_contrato,
        arquivo=ContentFile(pdf_bytes, name=nome_arquivo),
        enviado_por=request.user,
    )

    funcionario.status = 'aguardando_assinatura'
    funcionario.save()
    notificacoes.contrato_para_assinar(funcionario)

    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{nome_arquivo}"'
    return response


def _atestado_do_gestor(request, documento_id):
    """O atestado que esta conta confere como gestor da equipe (404 se não é dela ou já foi conferido)."""
    return get_object_or_404(Documento.atestados_para_o_gestor(request.user.usuario), id=documento_id)


def _voltar_do_atestado_conferido(request):
    proxima = request.POST.get('next')
    if proxima and url_has_allowed_host_and_scheme(proxima, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(proxima)
    return redirect(reverse('ponto:ajustes_pendentes') + '#atestados')


@login_required
@papel_required('gestor')
@require_POST
def encaminhar_atestado_view(request, documento_id):
    """O gestor conferiu o atestado da equipe: segue para o RH validar (gestor com acesso de RH já valida)."""
    documento = _atestado_do_gestor(request, documento_id)
    documento.analisado_por_gestor = request.user
    documento.analisado_gestor_em = timezone.now()
    if aprovacao.precisa_do_rh(request.user):
        documento.status = 'pendente'
        mensagem = f'Atestado de {documento.funcionario.nome} encaminhado ao RH.'
    else:
        documento.status = 'aprovado'
        documento.analisado_por = request.user
        documento.analisado_em = timezone.now()
        mensagem = f'Atestado de {documento.funcionario.nome} aprovado.'
    documento.save()
    if documento.status == 'pendente':
        notificacoes.atestado_aguardando_rh(documento)
    messages.success(request, mensagem)
    return _voltar_do_atestado_conferido(request)


@login_required
@papel_required('gestor')
@require_POST
def recusar_atestado_view(request, documento_id):
    documento = _atestado_do_gestor(request, documento_id)
    form = RejeitarDocumentoForm(request.POST)
    if form.is_valid():
        documento.status = 'rejeitado'
        documento.motivo_rejeicao = form.cleaned_data['motivo']
        documento.analisado_por = documento.analisado_por_gestor = request.user
        documento.analisado_em = documento.analisado_gestor_em = timezone.now()
        documento.save()
        notificacoes.documento_rejeitado(documento, quem='Seu gestor')
        messages.success(request, f'Atestado de {documento.funcionario.nome} recusado. O colaborador pode enviar outro.')
    else:
        messages.error(request, 'Informe o motivo da recusa.')
    return _voltar_do_atestado_conferido(request)


@login_required
@papel_required('rh', 'dp', 'gestor')
def aprovar_documento_view(request, documento_id):
    usuario = request.user.usuario
    documento = get_object_or_404(Documento, id=documento_id)

    if not usuario.eh_dp_ou_rh():
        messages.error(request, 'Você não tem permissão para essa ação.')
        return redirect('detalhe_funcionario', funcionario_id=documento.funcionario_id)

    if request.method != 'POST':
        return redirect('detalhe_funcionario', funcionario_id=documento.funcionario_id)

    # Vale também para funcionário já ativo: documentos enviados depois da
    # ativação (ex.: certidão de filho) chegam pendentes e precisam de revisão.
    if not documento.aguarda_rh:
        messages.error(
            request,
            'Este atestado ainda está com o gestor da equipe.' if documento.status == 'pendente_gestor'
            else 'Este documento já foi analisado.',
        )
        return redirect('detalhe_funcionario', funcionario_id=documento.funcionario_id)

    documento.status = 'aprovado'
    documento.motivo_rejeicao = ''
    documento.analisado_por = request.user
    documento.analisado_em = timezone.now()
    documento.save()

    messages.success(request, f'{documento.tipo_documento} aprovado.')
    return redirect('detalhe_funcionario', funcionario_id=documento.funcionario_id)


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def rejeitar_documento_view(request, documento_id):
    usuario = request.user.usuario
    documento = get_object_or_404(Documento, id=documento_id)

    if not usuario.eh_dp_ou_rh():
        messages.error(request, 'Você não tem permissão para essa ação.')
        return redirect('detalhe_funcionario', funcionario_id=documento.funcionario_id)

    # Vale também para funcionário já ativo: documentos enviados depois da
    # ativação (ex.: certidão de filho) chegam pendentes e precisam de revisão.
    if not documento.aguarda_rh:
        messages.error(
            request,
            'Este atestado ainda está com o gestor da equipe.' if documento.status == 'pendente_gestor'
            else 'Este documento já foi analisado.',
        )
        return redirect('detalhe_funcionario', funcionario_id=documento.funcionario_id)

    form = RejeitarDocumentoForm(request.POST)
    if form.is_valid():
        documento.status = 'rejeitado'
        documento.motivo_rejeicao = form.cleaned_data['motivo']
        documento.analisado_por = request.user
        documento.analisado_em = timezone.now()
        documento.save()
        notificacoes.documento_rejeitado(documento)
        messages.success(request, f'{documento.tipo_documento} rejeitado. O colaborador poderá reenviar.')
    else:
        messages.error(request, 'Informe o motivo da rejeição.')

    return redirect('detalhe_funcionario', funcionario_id=documento.funcionario_id)


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def validar_funcionario_view(request, funcionario_id):
    usuario = request.user.usuario
    funcionario = get_object_or_404(Funcionario, id=funcionario_id)

    if not usuario.eh_dp_ou_rh():
        messages.error(request, 'Você não tem permissão para essa ação.')
        return redirect('detalhe_funcionario', funcionario_id=funcionario.id)

    if funcionario.status != 'em_validacao':
        messages.error(request, 'O funcionário precisa estar em validação para ser ativado.')
    elif not funcionario.documentos_todos_aprovados():
        messages.error(request, 'Ainda há documentos obrigatórios pendentes ou rejeitados. Revise antes de validar.')
    else:
        funcionario.status = 'ativo'
        funcionario.save()
        messages.success(request, f'{funcionario.nome} validado e ativado com sucesso.')

    return redirect('detalhe_funcionario', funcionario_id=funcionario.id)


# ---------- Férias — Colaborador ----------

def _resumo_historico_ferias(solicitacao, hoje):
    """
    Rótulo curto + descrição pro histórico de "Minhas férias" -- usa uma
    linguagem mais compacta que `get_status_display()` (ex.: "Concluída" em
    vez de "Aprovada" quando já passou, "Alterada" em vez de "Gestor sugeriu
    alteração"), sem mudar o texto usado no resto do sistema.
    """
    if solicitacao.status == 'aprovada':
        if solicitacao.data_fim < hoje:
            return {
                'solicitacao': solicitacao,
                'rotulo': 'Concluída',
                'classe': 'aprovada',
                'descricao': f'concluída pelo RH em {timezone.localtime(solicitacao.atualizado_em).strftime("%d/%m/%Y")}',
            }
        return {
            'solicitacao': solicitacao,
            'rotulo': 'Aprovada',
            'classe': 'aprovada',
            'descricao': f'começa em {solicitacao.data_solicitada.strftime("%d/%m/%Y")}',
        }
    if solicitacao.status == 'sugestao_gestor':
        return {
            'solicitacao': solicitacao, 'rotulo': 'Alterada', 'classe': 'sugestao',
            'descricao': 'gestor sugeriu outra data',
        }
    if solicitacao.status == 'adiada':
        return {
            'solicitacao': solicitacao, 'rotulo': 'Adiada', 'classe': 'adiada',
            'descricao': 'adiada pelo colaborador',
        }
    if solicitacao.status == 'cancelada':
        return {
            'solicitacao': solicitacao, 'rotulo': 'Cancelada', 'classe': 'adiada',
            'descricao': f'cancelada pelo RH em {timezone.localtime(solicitacao.cancelada_em).strftime("%d/%m/%Y")}'
            if solicitacao.cancelada_em else 'cancelada pelo RH',
        }
    if solicitacao.status == 'pendente_rh':
        return {
            'solicitacao': solicitacao, 'rotulo': 'Aguardando RH', 'classe': 'aguardando',
            'descricao': f'aprovada pelo gestor em {timezone.localtime(solicitacao.atualizado_em).strftime("%d/%m/%Y")}',
        }
    return {
        'solicitacao': solicitacao, 'rotulo': 'Aguardando Gestor', 'classe': 'aguardando',
        'descricao': f'enviada em {timezone.localtime(solicitacao.criado_em).strftime("%d/%m/%Y")}',
    }


@login_required
def solicitar_ferias_view(request):
    try:
        funcionario = request.user.usuario.funcionario
    except Usuario.DoesNotExist:
        return render(request, 'funcionarios/sem_perfil.html')

    solicitacoes = funcionario.solicitacoes_ferias.all().order_by('-criado_em')
    # Pode haver mais de um pedido em andamento: cada um reserva seus dias do saldo
    # e o colaborador segue pedindo o que sobrar.
    solicitacoes_ativas = list(
        solicitacoes.exclude(status__in=['aprovada', 'adiada', 'cancelada']).order_by('criado_em')
    )
    tem_ativa = bool(solicitacoes_ativas)
    aviso_pendente = funcionario.aviso_ferias_pendente_acao()
    hoje_ferias = timezone.now().date()
    historico = [_resumo_historico_ferias(s, hoje_ferias) for s in solicitacoes]
    pode_solicitar = funcionario.pode_solicitar_ferias()
    dias_ate_direito = funcionario.dias_ate_direito_ferias()
    saldo_disponivel = funcionario.dias_ferias_disponiveis_para_solicitar() if pode_solicitar else 0

    if request.method == 'POST' and saldo_disponivel > 0:
        form = SolicitarFeriasForm(request.POST, funcionario=funcionario)
        if form.is_valid():
            solicitacao = form.save(commit=False)
            solicitacao.funcionario = funcionario
            if funcionario.eh_gestor or aviso_pendente:
                solicitacao.status = 'pendente_rh'
                if aviso_pendente:
                    solicitacao.aviso_origem = aviso_pendente
                solicitacao.save()
                notificacoes.ferias_aguardando_rh(solicitacao)
                messages.success(request, 'Solicitação de férias enviada diretamente ao RH.')
            else:
                solicitacao.save()
                notificacoes.ferias_aguardando_gestor(solicitacao)
                messages.success(request, 'Solicitação de férias enviada ao seu gestor.')
            return redirect('solicitar_ferias')
    else:
        form = SolicitarFeriasForm(funcionario=funcionario)

    return render(request, 'funcionarios/colaborador/ferias.html', {
        'form': form,
        'funcionario': funcionario,
        'solicitacoes': solicitacoes,
        'historico': historico,
        'solicitacoes_ativas': solicitacoes_ativas,
        'tem_ativa': tem_ativa,
        'aviso_pendente': aviso_pendente,
        'saldo_dias': saldo_disponivel,
        'hoje': hoje_ferias,
        'pode_solicitar': pode_solicitar,
        'dias_ate_direito': dias_ate_direito,
    })


@login_required
@require_POST
def aceitar_sugestao_ferias_view(request, solicitacao_id):
    solicitacao = get_object_or_404(SolicitacaoFerias, id=solicitacao_id)

    if solicitacao.funcionario != request.user.usuario.funcionario:
        messages.error(request, 'Você não tem permissão para essa ação.')
        return redirect('solicitar_ferias')

    if solicitacao.status == 'sugestao_gestor':
        solicitacao.data_solicitada = solicitacao.data_sugerida
        solicitacao.dias_solicitados = solicitacao.dias_sugeridos
        solicitacao.data_sugerida = None
        solicitacao.dias_sugeridos = None
        if solicitacao.funcionario.eh_gestor or solicitacao.aviso_origem_id:
            solicitacao.status = 'pendente_rh'
            solicitacao.save()
            notificacoes.ferias_aguardando_rh(solicitacao)
            messages.success(request, 'Nova data aceita e enviada diretamente ao RH.')
        else:
            solicitacao.status = 'pendente_gestor'
            solicitacao.save()
            notificacoes.ferias_aguardando_gestor(solicitacao)
            messages.success(request, 'Nova data aceita e enviada para análise do gestor.')

    return redirect('solicitar_ferias')


@login_required
def propor_outra_data_ferias_view(request, solicitacao_id):
    solicitacao = get_object_or_404(SolicitacaoFerias, id=solicitacao_id)

    if solicitacao.funcionario != request.user.usuario.funcionario:
        messages.error(request, 'Você não tem permissão para essa ação.')
        return redirect('solicitar_ferias')

    if request.method == 'POST':
        form = ProporOutraDataForm(request.POST)
        if form.is_valid():
            solicitacao.data_solicitada = form.cleaned_data['data_solicitada']
            solicitacao.dias_solicitados = form.cleaned_data['dias_solicitados']
            solicitacao.data_sugerida = None
            solicitacao.dias_sugeridos = None
            if solicitacao.funcionario.eh_gestor or solicitacao.aviso_origem_id:
                solicitacao.status = 'pendente_rh'
                solicitacao.save()
                notificacoes.ferias_aguardando_rh(solicitacao)
                messages.success(request, 'Nova data proposta e enviada diretamente ao RH.')
            else:
                solicitacao.status = 'pendente_gestor'
                solicitacao.save()
                notificacoes.ferias_aguardando_gestor(solicitacao)
                messages.success(request, 'Nova data proposta e enviada para análise do gestor.')
            return redirect('solicitar_ferias')
    else:
        form = ProporOutraDataForm()

    return render(request, 'funcionarios/colaborador/propor_outra_data.html', {
        'form': form,
        'solicitacao': solicitacao,
    })


@login_required
@require_POST
def adiar_ferias_view(request, solicitacao_id):
    solicitacao = get_object_or_404(SolicitacaoFerias, id=solicitacao_id)

    if solicitacao.funcionario != request.user.usuario.funcionario:
        messages.error(request, 'Você não tem permissão para essa ação.')
        return redirect('solicitar_ferias')

    if solicitacao.status == 'sugestao_gestor':
        solicitacao.status = 'adiada'
        solicitacao.save()
        messages.success(request, 'Solicitação adiada. Você pode solicitar novamente quando quiser.')

    return redirect('solicitar_ferias')


# ---------- Férias — Gestor ----------

# A etapa do gestor é de quem responde pelo setor (o dele e os que ele gerencia,
# `Usuario.setores_da_equipe` -- os mesmos do ponto da equipe): o RH (mesmo o gestor com
# `acesso_rh`) não aprova férias de outros setores -- recebe a solicitação já
# aprovada, em "Aguardando RH".
@login_required
@papel_required('gestor')
def gestor_listar_ferias_view(request):
    usuario = request.user.usuario

    solicitacoes = SolicitacaoFerias.objects.filter(
        status='pendente_gestor', funcionario__setor__in=usuario.setores_da_equipe(),
    ).exclude(funcionario=usuario.funcionario).order_by('criado_em')

    return render(request, 'funcionarios/rh/gestor_listar_ferias.html', {
        'solicitacoes': solicitacoes,
    })


@login_required
@papel_required('gestor')
@require_POST
def gestor_aprovar_ferias_view(request, solicitacao_id):
    usuario = request.user.usuario
    solicitacao = get_object_or_404(SolicitacaoFerias, id=solicitacao_id)

    if solicitacao.funcionario == usuario.funcionario:
        messages.error(request, 'Você não pode aprovar sua própria solicitação de férias. Ela é enviada direto ao RH.')
        return redirect('gestor_listar_ferias')

    if not usuario.setores_da_equipe().filter(id=solicitacao.funcionario.setor_id).exists():
        messages.error(request, 'Você não tem permissão para essa ação.')
        return redirect('gestor_listar_ferias')

    if solicitacao.status == 'pendente_gestor':
        solicitacao.status = 'pendente_rh'
        solicitacao.analisado_por_gestor = request.user
        solicitacao.save()
        notificacoes.ferias_aprovadas_pelo_gestor(solicitacao)
        notificacoes.ferias_aguardando_rh(solicitacao)
        messages.success(request, 'Solicitação aprovada e enviada ao RH.')

    return redirect('gestor_listar_ferias')


@login_required
@papel_required('gestor')
def gestor_sugerir_ferias_view(request, solicitacao_id):
    usuario = request.user.usuario
    solicitacao = get_object_or_404(SolicitacaoFerias, id=solicitacao_id)

    if solicitacao.funcionario == usuario.funcionario:
        messages.error(request, 'Você não pode sugerir alteração na sua própria solicitação de férias. Ela é enviada direto ao RH.')
        return redirect('gestor_listar_ferias')

    if not usuario.setores_da_equipe().filter(id=solicitacao.funcionario.setor_id).exists():
        messages.error(request, 'Você não tem permissão para essa ação.')
        return redirect('gestor_listar_ferias')

    if request.method == 'POST':
        form = SugerirAlteracaoForm(request.POST)
        if form.is_valid() and solicitacao.status == 'pendente_gestor':
            solicitacao.data_sugerida = form.cleaned_data['data_sugerida']
            solicitacao.dias_sugeridos = form.cleaned_data['dias_sugeridos']
            solicitacao.observacao_gestor = form.cleaned_data['observacao_gestor']
            solicitacao.status = 'sugestao_gestor'
            solicitacao.analisado_por_gestor = request.user
            solicitacao.save()
            notificacoes.ferias_sugestao_gestor(solicitacao)
            messages.success(request, 'Sugestão enviada ao colaborador.')
            return redirect('gestor_listar_ferias')
    else:
        form = SugerirAlteracaoForm()

    return render(request, 'funcionarios/rh/gestor_sugerir_ferias.html', {
        'form': form,
        'solicitacao': solicitacao,
    })


# ---------- Férias — Concluir (RH) e Avisos (gestor) ----------

@login_required
@papel_required('gestor', 'rh', 'dp')
def concluir_ferias_view(request):
    usuario = request.user.usuario

    avisos = AvisoFerias.objects.all()
    if usuario.papel == 'gestor' and not usuario.eh_dp_ou_rh():  # gestor com acesso de RH vê todos
        avisos = avisos.filter(funcionario__setor__gestor=usuario.funcionario)
    avisos = avisos.order_by('visualizado', '-criado_em')

    pode_concluir = usuario.eh_dp_ou_rh()
    solicitacoes = (
        SolicitacaoFerias.objects.filter(status='pendente_rh').order_by('criado_em')
        if pode_concluir else SolicitacaoFerias.objects.none()
    )

    confirmadas_qs = SolicitacaoFerias.objects.filter(
        status='aprovada'
    ).select_related('funcionario')
    if usuario.papel == 'gestor' and not usuario.eh_dp_ou_rh():
        confirmadas_qs = confirmadas_qs.filter(funcionario__setor__gestor=usuario.funcionario)
    hoje = timezone.now().date()
    ferias_confirmadas = sorted(
        (s for s in confirmadas_qs if s.data_fim >= hoje),
        key=lambda s: s.data_solicitada
    )

    return render(request, 'funcionarios/rh/concluir_ferias.html', {
        'avisos': avisos,
        'solicitacoes': solicitacoes,
        'pode_concluir': pode_concluir,
        'ferias_confirmadas': ferias_confirmadas,
    })


@login_required
@papel_required('rh', 'dp')
@require_POST
def rh_concluir_ferias_view(request, solicitacao_id):
    solicitacao = get_object_or_404(SolicitacaoFerias, id=solicitacao_id)

    if solicitacao.status == 'pendente_rh':
        solicitacao.status = 'aprovada'
        solicitacao.concluido_por_rh = request.user
        solicitacao.save()
        notificacoes.ferias_confirmadas(solicitacao)
        messages.success(request, 'Férias aprovadas e concluídas.')

    return redirect('concluir_ferias')


@login_required
@papel_required('rh', 'dp')
@require_POST
def rh_cancelar_ferias_view(request, solicitacao_id):
    """
    Cancela férias já confirmadas (imprevisto). A solicitação sai do status
    'aprovada', então deixa de contar como dias gozados (`_periodo_ferias_atual`)
    e some do espelho (`ponto.calculos`) sem mexer nesses cálculos. Só vale
    enquanto as férias não terminaram -- as já gozadas ficam como estão.
    """
    solicitacao = get_object_or_404(SolicitacaoFerias, id=solicitacao_id)

    if solicitacao.status != 'aprovada' or solicitacao.data_fim < timezone.now().date():
        messages.error(request, 'Só é possível cancelar férias confirmadas que ainda não terminaram.')
        return redirect('concluir_ferias')

    solicitacao.status = 'cancelada'
    solicitacao.cancelada_por = request.user
    solicitacao.cancelada_em = timezone.now()
    # Se as férias nasceram de um aviso de vencimento, o aviso volta a ficar em
    # aberto: o colaborador ainda precisa agendar.
    solicitacao.aviso_origem = None
    solicitacao.save()
    notificacoes.ferias_canceladas(solicitacao)
    messages.success(request, f'Férias de {solicitacao.funcionario.nome} canceladas. Os dias continuam disponíveis para o colaborador.')

    return redirect('concluir_ferias')


# ---------- Vencimento de Férias e Avisos ----------

@login_required
@papel_required('rh', 'dp')
def rh_vencimento_ferias_view(request):
    funcionarios = Funcionario.objects.filter(status='ativo', data_admissao__isnull=False)

    proximos_vencimento = []
    for funcionario in funcionarios:
        dias = funcionario.dias_para_vencer_ferias()
        if dias is not None and dias <= LIMITE_DIAS_ALERTA_FERIAS:
            proximos_vencimento.append({
                'funcionario': funcionario,
                'dias': dias,
                'dias_abs': abs(dias),
                'dias_pendentes': funcionario.dias_pendentes_ferias(),
                'vencida': funcionario.ferias_vencidas(),
                'vencimento': funcionario.proxima_data_vencimento(),
            })

    proximos_vencimento.sort(key=lambda item: item['dias'])

    return render(request, 'funcionarios/rh/vencimento_ferias.html', {
        'proximos_vencimento': proximos_vencimento,
    })


@login_required
@papel_required('rh', 'dp')
def criar_aviso_ferias_view(request, funcionario_id):
    funcionario = get_object_or_404(Funcionario, id=funcionario_id)

    if funcionario.avisos_ferias.filter(solicitacoes_geradas__isnull=True).exists():
        messages.error(request, 'Já existe um aviso em aberto para este funcionário.')
        return redirect('rh_vencimento_ferias')

    if request.method == 'POST':
        form = AvisoFeriasForm(request.POST)
        if form.is_valid():
            aviso = AvisoFerias.objects.create(
                funcionario=funcionario,
                data_prevista=form.cleaned_data['data_prevista'],
                mensagem=form.cleaned_data['mensagem'],
                criado_por=request.user,
            )
            notificacoes.aviso_ferias_criado(aviso)
            messages.success(request, 'Aviso enviado ao gestor.')
            return redirect('rh_vencimento_ferias')
    else:
        form = AvisoFeriasForm()

    return render(request, 'funcionarios/rh/criar_aviso_ferias.html', {
        'form': form,
        'funcionario': funcionario,
    })


@login_required
@papel_required('gestor', 'rh', 'dp')
@require_POST
def marcar_aviso_visualizado_view(request, aviso_id):
    usuario = request.user.usuario
    aviso = get_object_or_404(AvisoFerias, id=aviso_id)

    if usuario.papel == 'gestor' and not usuario.eh_dp_ou_rh() and aviso.funcionario.setor.gestor != usuario.funcionario:
        messages.error(request, 'Você não tem permissão para essa ação.')
        return redirect('concluir_ferias')

    if not aviso.visualizado:
        aviso.visualizado = True
        aviso.visualizado_em = timezone.now()
        aviso.save()

    return redirect('concluir_ferias')

@login_required
@papel_required('rh', 'dp')
def criar_comodato_view(request):
    if request.method == 'POST':
        form = TermoComodatoForm(request.POST)
        formset = ItemComodatoFormSet(request.POST)

        form_valido = form.is_valid()
        formset.modalidade = form.cleaned_data.get('modalidade')

        if form_valido and formset.is_valid():
            with transaction.atomic():
                termo = form.save(commit=False)
                termo.gerado_por = request.user
                termo.save()
                formset.instance = termo
                formset.save()

            if _gerar_pdf_comodato(termo):
                messages.success(request, 'Termo de comodato criado e disponibilizado ao colaborador.')
            else:
                messages.warning(request, 'Comodato criado, mas o PDF não pôde ser gerado. Use "Gerar PDF" na lista.')
            return redirect('listar_comodatos')
    else:
        form = TermoComodatoForm()
        formset = ItemComodatoFormSet()

    funcionarios_busca = [
        {'id': f.id, 'nome': f.nome, 'matricula': f.matricula or '', 'cpf': f.cpf or ''}
        for f in form.fields['funcionario'].queryset.only('id', 'nome', 'matricula', 'cpf')
    ]
    catalogo_modalidades = {
        str(item.id): item.modalidade
        for item in ItemCatalogoComodato.objects.filter(ativo=True)
    }

    return render(request, 'funcionarios/rh/criar_comodato.html', {
        'form': form,
        'formset': formset,
        'funcionarios_busca': funcionarios_busca,
        'catalogo_modalidades': catalogo_modalidades,
    })

@login_required
@papel_required('rh', 'dp')
def listar_comodatos_view(request):
    # Os que esperam validação do RH vêm primeiro: é a fila de trabalho.
    comodatos = TermoComodato.objects.select_related('funcionario').annotate(
        aguardando_rh=Case(When(status='em_validacao', then=Value(0)), default=Value(1), output_field=IntegerField()),
    ).order_by('aguardando_rh', '-gerado_em')

    busca = request.GET.get('q', '').strip()
    if busca:
        comodatos = comodatos.filter(funcionario__nome__icontains=busca)

    return render(request, 'funcionarios/rh/listar_comodatos.html', {
        'comodatos': comodatos,
        'busca': busca,
        'abrir_pendente': request.GET.get('pendentes') == '1',
    })

def _gerar_pdf_comodato(comodato):
    """Gera o termo em PDF, anexa ao comodato e avisa o colaborador. Devolve False se falhar."""
    caminho_logo = os.path.join(settings.BASE_DIR, 'static', 'img', 'logo-sotrigo.png')

    contexto = {
        'funcionario': comodato.funcionario,
        'cpf_formatado': formatar_cpf(comodato.funcionario.cpf),
        'itens': comodato.itens.all(),
        'data_extenso': data_por_extenso(comodato.data_emprestimo),
        'caminho_logo': caminho_logo,
    }

    template_nome = (
        'funcionarios/contratos/comodato_equipamento.html'
        if comodato.modalidade == 'equipamento'
        else 'funcionarios/contratos/comodato_uniforme.html'
    )
    html = render_to_string(template_nome, contexto)

    buffer = io.BytesIO()
    pisa_status = pisa.CreatePDF(html, dest=buffer)
    if pisa_status.err:
        return False

    nome_arquivo = f'comodato_{comodato.id}_{comodato.funcionario.cpf}.pdf'
    comodato.arquivo_gerado.save(nome_arquivo, ContentFile(buffer.getvalue()), save=False)
    comodato.status = 'aguardando_assinatura'
    comodato.save()
    notificacoes.comodato_para_assinar(comodato)
    return True

@login_required
@papel_required('rh', 'dp')
@require_POST
def gerar_pdf_comodato_view(request, comodato_id):
    # Só para termos antigos que ficaram sem PDF; os novos são gerados na criação.
    comodato = get_object_or_404(TermoComodato, id=comodato_id)
    if _gerar_pdf_comodato(comodato):
        messages.success(request, 'Termo de comodato gerado e disponibilizado ao colaborador.')
    else:
        messages.error(request, 'Não foi possível gerar o termo. Tente novamente.')
    return redirect('listar_comodatos')

@login_required
def reenviar_comodato_assinado_view(request, comodato_id):
    funcionario = request.user.usuario.funcionario
    comodato = get_object_or_404(TermoComodato, id=comodato_id, funcionario=funcionario)
    destino = 'minhas_assinaturas' if request.POST.get('origem') == 'assinatura_gov' else 'meus_documentos'

    if comodato.status != 'aguardando_assinatura':
        messages.error(request, 'Este termo não está aguardando assinatura.')
        return redirect(destino)

    if request.method == 'POST' and request.FILES.get('arquivo_assinado'):
        try:
            arquivo = validar_upload(request.FILES['arquivo_assinado'])
        except ValidationError as erro:
            messages.error(request, f'Termo não enviado. {erro.messages[0]}')
            return redirect(destino)
        comodato.arquivo_assinado = arquivo
        comodato.status = 'em_validacao'
        comodato.motivo_rejeicao = ''
        comodato.save()
        notificacoes.comodato_assinado_enviado(comodato)
        messages.success(request, 'Termo assinado enviado. Aguarde a validação do RH.')

    return redirect(destino)


def _voltar_apos_validar_comodato(request, comodato):
    # Quem valida pela lista de comodatos volta para ela (e já abre o próximo
    # pendente); quem valida pelo detalhe do funcionário volta para o detalhe.
    destino = request.POST.get('next', '')
    if url_has_allowed_host_and_scheme(destino, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(destino)
    return redirect('detalhe_funcionario', funcionario_id=comodato.funcionario_id)


@login_required
@papel_required('rh', 'dp')
def aprovar_comodato_view(request, comodato_id):
    comodato = get_object_or_404(TermoComodato, id=comodato_id)

    if request.method != 'POST' or comodato.status != 'em_validacao':
        messages.error(request, 'Este termo não está aguardando validação.')
        return _voltar_apos_validar_comodato(request, comodato)

    comodato.status = 'ativo'
    comodato.motivo_rejeicao = ''
    comodato.validado_por = request.user
    comodato.validado_em = timezone.now()
    comodato.save()

    messages.success(request, f'Comodato de {comodato.get_modalidade_display().lower()} validado.')
    return _voltar_apos_validar_comodato(request, comodato)


@login_required
@papel_required('rh', 'dp')
def rejeitar_comodato_view(request, comodato_id):
    comodato = get_object_or_404(TermoComodato, id=comodato_id)

    if request.method != 'POST' or comodato.status != 'em_validacao':
        messages.error(request, 'Este termo não está aguardando validação.')
        return _voltar_apos_validar_comodato(request, comodato)

    form = RejeitarDocumentoForm(request.POST)
    if form.is_valid():
        # Volta para o colaborador assinar de novo; o termo gerado continua o mesmo.
        comodato.status = 'aguardando_assinatura'
        comodato.motivo_rejeicao = form.cleaned_data['motivo']
        comodato.validado_por = request.user
        comodato.validado_em = timezone.now()
        comodato.save()
        notificacoes.comodato_rejeitado(comodato)
        messages.success(request, 'Termo rejeitado. O colaborador poderá reenviar.')
    else:
        messages.error(request, 'Informe o motivo da rejeição.')

    return _voltar_apos_validar_comodato(request, comodato)
