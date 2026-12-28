"""
Notificações push do PWA.

As views chamam as funções de evento lá do fim (ex.: `ferias_aguardando_gestor`)
depois de salvar a mudança. O envio fica para depois do commit -- se a
transação desfizer, ninguém é avisado de algo que não aconteceu -- e roda numa
thread, para a tela não esperar a resposta do Google/Apple. Falha de envio
nunca derruba a view: só vai para o log.

Quem recebe segue as mesmas regras das telas onde a pessoa age: gestor pelo
`Usuario.papel` + os setores pelos quais responde, RH/DP por `eh_dp_ou_rh`. O
gestor intermedeia o que o colaborador pede: o RH só é avisado depois dele. Notificação para quem não pode agir sobre ela só faz barulho.
"""
import json
import logging
import threading
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth.models import User
from django.db import connections, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from pywebpush import WebPushException, webpush

from .models import InscricaoPush, TipoDocumento, Usuario
from .perfis import acesso_encerrado

logger = logging.getLogger(__name__)

# Só os serviços de push dos navegadores. O endpoint vem do navegador do
# usuário: sem essa lista, qualquer um logado poderia cadastrar uma URL da
# rede interna e fazer o servidor mandar POST para ela.
HOSTS_PUSH_PERMITIDOS = (
    'fcm.googleapis.com',            # Chrome, Edge Android, Samsung
    'android.googleapis.com',
    'push.services.mozilla.com',     # Firefox
    'push.apple.com',                # Safari / PWA no iPhone
    'notify.windows.com',            # Edge no Windows
)

# Por quanto tempo o serviço de push guarda a notificação para o aparelho que
# está desligado ou sem rede.
VALIDADE_SEGUNDOS = 24 * 60 * 60


def push_configurado():
    return bool(settings.VAPID_PUBLIC_KEY and settings.VAPID_PRIVATE_KEY)


def endpoint_permitido(endpoint):
    partes = urlsplit(endpoint or '')
    host = (partes.hostname or '').lower()
    return partes.scheme == 'https' and any(
        host == permitido or host.endswith('.' + permitido) for permitido in HOSTS_PUSH_PERMITIDOS
    )


def notificar(usuarios, titulo, corpo, url, tag='', exceto=None, em_segundo_plano=True):
    """Manda a notificação para todos os aparelhos inscritos de `usuarios`.

    `usuarios` é uma lista/queryset de `User`. `tag` faz o aparelho trocar a
    notificação anterior com a mesma tag em vez de empilhar outra.
    `exceto` tira quem fez a ação da lista.

    `em_segundo_plano=False` espera o envio terminar. É para os comandos
    agendados: a thread é daemon, e o processo do comando encerra logo depois
    do último aviso -- o que mataria o envio no meio.
    """
    if not push_configurado():
        return
    # Quem saiu (CLT desligado, prestadora inativa) não recebe mais nada --
    # um ex-gestor continuaria vendo no celular os pedidos da antiga equipe.
    ids = {u.pk for u in usuarios if u is not None and u.is_active and not acesso_encerrado(u)}
    if exceto is not None:
        ids.discard(exceto.pk)
    if not ids:
        return

    payload = json.dumps({'titulo': titulo, 'corpo': corpo, 'url': url, 'tag': tag})

    def disparar():
        inscricoes = list(
            InscricaoPush.objects.filter(user_id__in=ids).values('id', 'endpoint', 'p256dh', 'auth')
        )
        if not inscricoes:
            return
        if settings.PUSH_EM_SEGUNDO_PLANO and em_segundo_plano:
            threading.Thread(target=_enviar_em_thread, args=(inscricoes, payload), daemon=True).start()
        else:
            _enviar(inscricoes, payload)

    transaction.on_commit(disparar)


def _enviar_em_thread(inscricoes, payload):
    try:
        _enviar(inscricoes, payload)
    finally:
        # A thread abriu a própria conexão com o banco (para apagar as
        # inscrições vencidas); sem fechar, ela fica pendurada no MySQL.
        connections.close_all()


def _enviar(inscricoes, payload):
    vencidas = []
    for inscricao in inscricoes:
        try:
            webpush(
                subscription_info={
                    'endpoint': inscricao['endpoint'],
                    'keys': {'p256dh': inscricao['p256dh'], 'auth': inscricao['auth']},
                },
                data=payload,
                vapid_private_key=settings.VAPID_PRIVATE_KEY,
                # Dicionário novo a cada envio: o pywebpush grava o `aud` do
                # endpoint nele, e reaproveitar mandaria o `aud` do aparelho
                # anterior (o serviço de push recusa).
                vapid_claims={'sub': settings.VAPID_CONTATO},
                ttl=VALIDADE_SEGUNDOS,
                timeout=10,
            )
        except WebPushException as erro:
            status = getattr(erro.response, 'status_code', None)
            if status in (404, 410):
                # O aparelho cancelou a inscrição (desinstalou o app, limpou os
                # dados, revogou a permissão): não adianta tentar de novo.
                vencidas.append(inscricao['id'])
            else:
                logger.warning('Falha ao enviar push (status %s): %s', status, erro)
        except Exception:
            logger.exception('Erro inesperado ao enviar push')
    if vencidas:
        InscricaoPush.objects.filter(id__in=vencidas).delete()


# ---------- Destinatários ----------

def _user_de(funcionario):
    usuario = getattr(funcionario, 'usuario', None)
    return usuario.user if usuario is not None else None


def _user_do_funcionario(funcionario):
    user = _user_de(funcionario)
    return [user] if user is not None else []


def _usuarios_rh_dp():
    return User.objects.filter(
        Q(usuario__papel__in=('rh', 'dp')) | Q(usuario__acesso_rh=True), is_active=True,
    )


def _usuarios_seguranca_rh():
    # Mesma regra de `Usuario.eh_seguranca_ou_rh`: quem valida ficha de EPI.
    return User.objects.filter(
        Q(usuario__papel__in=('seguranca_trabalho', 'rh')) | Q(usuario__acesso_rh=True), is_active=True,
    )


def _gestores_que_intermedeiam(funcionario):
    # Quem analisa os pedidos da pessoa antes do RH (`Usuario.gestores_de`); vazio = vai direto ao RH.
    return User.objects.filter(usuario__in=Usuario.gestores_de(funcionario))


def _gestores_da_equipe(funcionario):
    # Mesma regra do "Ponto da equipe" (`Usuario.equipe`): gestor do mesmo
    # setor ou o responsável pelo setor -- os dois enxergam e corrigem o ponto
    # dessa pessoa. Ser `Setor.gestor` sem papel de gestor não conta.
    if funcionario.setor_id is None:
        return User.objects.none()
    return User.objects.filter(
        Q(usuario__funcionario__setor_id=funcionario.setor_id)
        | Q(usuario__funcionario__setores_gerenciados=funcionario.setor_id),
        usuario__papel='gestor', is_active=True,
    ).distinct()


def _periodo(data, dias):
    return f'{dias} dias a partir de {data:%d/%m/%Y}'


# ---------- Férias ----------

def ferias_aguardando_gestor(solicitacao):
    funcionario = solicitacao.funcionario
    notificar(
        _gestores_da_equipe(funcionario),
        'Nova solicitação de férias',
        f'{funcionario.nome} pediu {_periodo(solicitacao.data_solicitada, solicitacao.dias_solicitados)}.',
        reverse('gestor_listar_ferias'),
        tag=f'ferias-{solicitacao.id}',
        exceto=_user_de(funcionario),
    )


def ferias_aguardando_rh(solicitacao):
    funcionario = solicitacao.funcionario
    notificar(
        _usuarios_rh_dp(),
        'Férias aguardando o RH',
        f'{funcionario.nome}: {_periodo(solicitacao.data_solicitada, solicitacao.dias_solicitados)}.',
        reverse('concluir_ferias'),
        tag=f'ferias-{solicitacao.id}',
        exceto=_user_de(funcionario),
    )


def ferias_aprovadas_pelo_gestor(solicitacao):
    notificar(
        _user_do_funcionario(solicitacao.funcionario),
        'Seu gestor aprovou suas férias',
        f'{_periodo(solicitacao.data_solicitada, solicitacao.dias_solicitados).capitalize()}. '
        'Agora falta a confirmação do RH.',
        reverse('solicitar_ferias'),
        tag=f'ferias-{solicitacao.id}',
    )


def ferias_sugestao_gestor(solicitacao):
    notificar(
        _user_do_funcionario(solicitacao.funcionario),
        'Seu gestor sugeriu outra data de férias',
        f'Sugestão: {_periodo(solicitacao.data_sugerida, solicitacao.dias_sugeridos)}. '
        'Abra para aceitar ou propor outra data.',
        reverse('solicitar_ferias'),
        tag=f'ferias-{solicitacao.id}',
    )


def ferias_confirmadas(solicitacao):
    notificar(
        _user_do_funcionario(solicitacao.funcionario),
        'Férias confirmadas',
        f'O RH confirmou suas férias: {_periodo(solicitacao.data_solicitada, solicitacao.dias_solicitados)}.',
        reverse('solicitar_ferias'),
        tag=f'ferias-{solicitacao.id}',
    )


def ferias_canceladas(solicitacao):
    notificar(
        _user_do_funcionario(solicitacao.funcionario),
        'Férias canceladas',
        f'O RH cancelou suas férias de {_periodo(solicitacao.data_solicitada, solicitacao.dias_solicitados)}. '
        'Os dias continuam disponíveis para você.',
        reverse('solicitar_ferias'),
        tag=f'ferias-{solicitacao.id}',
    )


def aviso_ferias_criado(aviso):
    funcionario = aviso.funcionario
    notificar(
        _user_do_funcionario(funcionario),
        'Hora de agendar suas férias',
        f'O RH pede que você solicite suas férias, com início previsto em {aviso.data_prevista:%d/%m/%Y}.',
        reverse('solicitar_ferias'),
        tag=f'aviso-ferias-{aviso.id}',
    )
    gestor = funcionario.setor.gestor if funcionario.setor_id else None
    gestor_usuario = getattr(gestor, 'usuario', None) if gestor else None
    if gestor_usuario is not None and gestor_usuario.papel == 'gestor':
        notificar(
            [gestor_usuario.user],
            'Férias a vencer na sua equipe',
            f'O RH avisou {funcionario.nome} para agendar as férias (previsão: {aviso.data_prevista:%d/%m/%Y}).',
            reverse('concluir_ferias'),
            tag=f'aviso-ferias-{aviso.id}',
        )


# ---------- Documentos, contrato e comodato ----------

def documento_rejeitado(documento, quem='O RH'):
    motivo = f' Motivo: {documento.motivo_rejeicao}' if documento.motivo_rejeicao else ''
    eh_atestado = documento.tipo_documento.nome == TipoDocumento.NOME_ATESTADO
    notificar(
        _user_do_funcionario(documento.funcionario),
        'Documento precisa ser reenviado',
        f'{quem} recusou o documento "{documento.tipo_documento}".{motivo}',
        reverse('meu_perfil') + '#atestados' if eh_atestado else reverse('meus_documentos'),
        tag=f'documento-{documento.id}',
    )


def _dia_do_atestado(documento):
    return f' de {documento.data_referencia:%d/%m/%Y}' if documento.data_referencia else ''


def atestado_enviado(documento):
    """O colaborador enviou: avisa o gestor, que confere antes do RH; sem gestor, o RH."""
    if documento.status != 'pendente_gestor':
        atestado_aguardando_rh(documento)
        return
    funcionario = documento.funcionario
    notificar(
        _gestores_que_intermedeiam(funcionario),
        'Atestado para conferir',
        f'{funcionario.nome} enviou um atestado{_dia_do_atestado(documento)}. Confira e encaminhe ao RH.',
        reverse('ponto:ajustes_pendentes') + '#atestados',
        tag=f'atestado-{documento.id}',
        exceto=_user_de(funcionario),
    )


def atestado_aguardando_rh(documento):
    funcionario = documento.funcionario
    notificar(
        _usuarios_rh_dp(),
        'Atestado aguardando o RH',
        f'{funcionario.nome}: atestado{_dia_do_atestado(documento)}. Falta validar.',
        reverse('detalhe_funcionario', args=[funcionario.id]),
        tag=f'atestado-{documento.id}',
        exceto=documento.analisado_por_gestor or _user_de(funcionario),
    )


def contrato_para_assinar(funcionario):
    notificar(
        _user_do_funcionario(funcionario),
        'Contrato de trabalho para assinar',
        'Seu contrato está pronto. Assine pelo gov.br e envie o arquivo assinado.',
        reverse('minhas_assinaturas'),
        tag=f'contrato-{funcionario.id}',
    )


def contrato_assinado_enviado(documento):
    funcionario = documento.funcionario
    notificar(
        _usuarios_rh_dp(),
        'Contrato assinado recebido',
        f'{funcionario.nome} enviou o contrato de trabalho assinado. Falta validar.',
        reverse('detalhe_funcionario', args=[funcionario.id]),
        tag=f'contrato-assinado-{funcionario.id}',
        exceto=_user_de(funcionario),
    )


def comodato_assinado_enviado(comodato):
    funcionario = comodato.funcionario
    notificar(
        _usuarios_rh_dp(),
        'Termo de comodato assinado recebido',
        f'{funcionario.nome} enviou o termo de {comodato.get_modalidade_display().lower()} assinado. Falta validar.',
        reverse('listar_comodatos') + '?pendentes=1',
        tag=f'comodato-assinado-{comodato.id}',
        exceto=_user_de(funcionario),
    )


def ficha_epi_assinada_enviada(ficha):
    funcionario = ficha.funcionario
    notificar(
        _usuarios_seguranca_rh(),
        'Ficha de EPI assinada recebida',
        f'{funcionario.nome} enviou a ficha de EPI assinada. Falta validar.',
        reverse('listar_fichas_epi'),
        tag=f'epi-assinada-{ficha.id}',
        exceto=_user_de(funcionario),
    )


def epis_com_troca_vencida(itens, em_segundo_plano=True):
    """Aviso diário de troca vencida dos EPIs com o aviso automático ligado no catálogo.

    `itens` são `ItemEPI` (com ficha__funcionario e item_catalogo carregados).
    Um aviso só, com a mesma tag: o do dia seguinte substitui o anterior no aparelho.
    """
    itens = list(itens)
    if not itens:
        return
    if len(itens) == 1:
        titulo = 'EPI com troca vencida'
        corpo = itens[0].texto_aviso_troca()
    else:
        titulo = f'{len(itens)} EPIs com troca vencida'
        corpo = ' '.join(item.texto_aviso_troca() for item in itens[:3])
        if len(itens) > 3:
            corpo += f' E mais {len(itens) - 3}.'
    notificar(
        _usuarios_seguranca_rh(), titulo, corpo, reverse('listar_epis_vencendo'),
        tag='epi-troca-vencida', em_segundo_plano=em_segundo_plano,
    )


def troca_epi_solicitada(solicitacao):
    funcionario = solicitacao.funcionario
    notificar(
        _usuarios_seguranca_rh(),
        'Pedido de troca de EPI',
        f'{funcionario.nome} pediu a troca de {solicitacao.item.item_catalogo.nome}. Falta analisar.',
        reverse('listar_trocas_epi'),
        tag=f'epi-troca-{solicitacao.id}',
        exceto=_user_de(funcionario),
    )


def troca_epi_respondida(solicitacao):
    epi = solicitacao.item.item_catalogo.nome
    if solicitacao.status == 'aprovada':
        titulo = 'Troca de EPI confirmada'
        corpo = f'A troca de {epi} foi confirmada. Assine a ficha do novo EPI em Meus Documentos.'
        url = reverse('meus_documentos')
    else:
        titulo = 'Troca de EPI recusada'
        corpo = f'A troca de {epi} foi recusada: {solicitacao.motivo_recusa}'
        url = reverse('meus_epis')
    notificar(_user_do_funcionario(solicitacao.funcionario), titulo, corpo, url, tag=f'epi-troca-{solicitacao.id}')


def ocorrencia_epi_registrada(ocorrencia):
    """Aviso: colaborador e gestor ficam sabendo. Advertência: só o gestor, para aprovar."""
    from django.utils.text import Truncator

    from .models import OcorrenciaEPI

    funcionario = ocorrencia.funcionario
    resumo = Truncator(' '.join(ocorrencia.descricao.split())).chars(120)
    gestores = OcorrenciaEPI.gestores_que_aprovam(funcionario)
    tag = f'epi-ocorrencia-{ocorrencia.id}'
    if ocorrencia.tipo == 'advertencia':
        notificar(
            gestores, 'Advertência para aprovar',
            f'{funcionario.nome}: {resumo} Aprovada, vai para o RH confirmar.',
            reverse('advertencias_equipe'), tag=tag, exceto=ocorrencia.tecnico,
        )
        return
    notificar(
        gestores, 'Ocorrência de EPI na equipe', f'Aviso para {funcionario.nome}: {resumo}',
        reverse('advertencias_equipe') + '#avisos', tag=tag, exceto=ocorrencia.tecnico,
    )
    notificar(
        _user_do_funcionario(funcionario), 'Aviso da Segurança do Trabalho', resumo, reverse('meus_epis'), tag=tag,
    )


def advertencia_epi_aguardando_rh(ocorrencia):
    notificar(
        _usuarios_rh_dp(), 'Advertência para confirmar',
        f'O gestor aprovou a advertência de EPI de {ocorrencia.funcionario.nome}. Só vale depois da confirmação do RH.',
        reverse('folha:alteracoes') + '#advertencias',
        tag=f'epi-ocorrencia-{ocorrencia.id}', exceto=ocorrencia.decidido_por,
    )


def advertencia_epi_decidida(ocorrencia):
    """O RH confirmou ou recusou, ou o gestor recusou (aí nem chega ao RH)."""
    quem = 'O RH' if ocorrencia.analisado_rh_em else 'O gestor'
    funcionario = ocorrencia.funcionario
    tag = f'epi-ocorrencia-{ocorrencia.id}'
    if ocorrencia.status_advertencia == 'aprovada':
        mes = ocorrencia.mes_da_perda.strftime('%m/%Y')
        notificar(
            _user_do_funcionario(funcionario), 'Você recebeu uma advertência',
            f'Advertência de {ocorrencia.data_ocorrencia:%d/%m/%Y} sobre uso de EPI. '
            f'Você perde a assiduidade e o vale-alimentação de {mes}. Assine o termo em Meus Documentos.',
            reverse('meus_documentos'), tag=tag,
        )
        titulo, corpo = 'Advertência confirmada', f'O RH confirmou a advertência de {funcionario.nome}.'
    else:
        titulo = 'Advertência recusada'
        corpo = f'{quem} recusou a advertência de {funcionario.nome}: {ocorrencia.motivo_recusa}'
    notificar(
        _usuarios_seguranca_rh(), titulo, corpo, reverse('listar_ocorrencias_epi'),
        tag=tag, exceto=ocorrencia.analisado_rh_por or ocorrencia.decidido_por,
    )
    if ocorrencia.analisado_rh_em and ocorrencia.decidido_por_id:
        notificar(
            [ocorrencia.decidido_por], titulo, corpo, reverse('advertencias_equipe'),
            tag=tag, exceto=ocorrencia.analisado_rh_por,
        )


def advertencia_assinada_enviada(ocorrencia):
    funcionario = ocorrencia.funcionario
    notificar(
        _usuarios_seguranca_rh(),
        'Termo de advertência assinado recebido',
        f'{funcionario.nome} enviou o termo de advertência assinado. Falta validar.',
        reverse('listar_ocorrencias_epi') + '?pendentes=1',
        tag=f'epi-advertencia-assinada-{ocorrencia.id}',
        exceto=_user_de(funcionario),
    )


def assinatura_advertencia_rejeitada(ocorrencia):
    notificar(
        _user_do_funcionario(ocorrencia.funcionario),
        'Termo de advertência recusado',
        f'A assinatura do termo de advertência foi recusada: {ocorrencia.motivo_rejeicao_assinatura}. Envie de novo.',
        reverse('meus_documentos'),
        tag=f'epi-ocorrencia-{ocorrencia.id}',
    )


def comodato_para_assinar(comodato):
    notificar(
        _user_do_funcionario(comodato.funcionario),
        'Termo de comodato para assinar',
        f'Há um termo de {comodato.get_modalidade_display().lower()} esperando sua assinatura.',
        reverse('meus_documentos'),
        tag=f'comodato-{comodato.id}',
    )


def comodato_rejeitado(comodato):
    motivo = f' Motivo: {comodato.motivo_rejeicao}' if comodato.motivo_rejeicao else ''
    notificar(
        _user_do_funcionario(comodato.funcionario),
        'Termo de comodato recusado',
        f'Assine e envie o termo de {comodato.get_modalidade_display().lower()} de novo.{motivo}',
        reverse('meus_documentos'),
        tag=f'comodato-{comodato.id}',
    )


# ---------- Ponto ----------

def _resumo_do_ajuste(ajuste):
    return (
        f'{ajuste.funcionario.nome}: {ajuste.get_tipo_evento_display().lower()} às '
        f'{ajuste.horario_ajustado:%H:%M} em {ajuste.data:%d/%m/%Y}.'
    )


def ajuste_ponto_solicitado(ajuste):
    """Primeiro o gestor da equipe; o RH só entra depois dele (ou se a pessoa não tem gestor)."""
    if ajuste.status == 'pendente_rh':
        ajuste_ponto_aguardando_rh(ajuste)
        return
    notificar(
        _gestores_que_intermedeiam(ajuste.funcionario),
        'Novo pedido de ajuste de ponto',
        _resumo_do_ajuste(ajuste),
        reverse('ponto:ajustes_pendentes'),
        tag='ajustes-ponto',
        exceto=_user_de(ajuste.funcionario),
    )


def ajuste_ponto_aguardando_rh(ajuste):
    notificar(
        _usuarios_rh_dp(),
        'Ajuste de ponto aguardando o RH',
        _resumo_do_ajuste(ajuste),
        reverse('ponto:ajustes_pendentes'),
        tag='ajustes-ponto',
        exceto=ajuste.analisado_por_gestor or _user_de(ajuste.funcionario),
    )
    if ajuste.analisado_por_gestor_id:
        notificar(
            _user_do_funcionario(ajuste.funcionario),
            'Seu gestor aprovou o ajuste de ponto',
            f'Seu pedido de {ajuste.get_tipo_evento_display().lower()} de {ajuste.data:%d/%m/%Y} foi aprovado pelo gestor. '
            'Agora falta a confirmação do RH.',
            reverse('ponto:meus_ajustes'),
            tag=f'ajuste-{ajuste.id}',
        )


def alteracoes_de_gestor_para_aprovar(user):
    """O gestor começou a mandar alterações do ponto ou da folha: um aviso por leva, não um por célula."""
    notificar(
        _usuarios_rh_dp(),
        'Alterações de gestor para aprovar',
        f'{user.usuario.funcionario.nome} alterou o ponto ou a folha da equipe. Nada vale até o RH aprovar.',
        reverse('folha:alteracoes'),
        tag=f'alteracoes-gestor-{user.pk}',
        exceto=user,
    )


def alteracoes_de_gestor_analisadas(alteracoes, acao, motivo=''):
    """Um aviso por gestor, com quantas o RH aprovou ou recusou."""
    por_gestor = {}
    for alteracao in alteracoes:
        if alteracao.solicitado_por_id:
            por_gestor.setdefault(alteracao.solicitado_por, []).append(alteracao)
    for gestor, dele in por_gestor.items():
        primeira = dele[0]
        resumo = f'{primeira.funcionario.nome}, {primeira.descricao}'
        if len(dele) > 1:
            resumo += f' e mais {len(dele) - 1}'
        notificar(
            [gestor],
            f'O RH {acao} suas alterações',
            f'{resumo}.' + (f' Motivo: {motivo}' if motivo else ''),
            reverse('folha:alteracoes'),
            tag=f'alteracoes-analisadas-{gestor.pk}',
        )


def ajuste_ponto_analisado(ajuste):
    dia = f'{ajuste.get_tipo_evento_display().lower()} de {ajuste.data:%d/%m/%Y}'
    if ajuste.status == 'aprovado':
        titulo, corpo = 'Ajuste de ponto aprovado', f'Seu pedido de {dia} foi aprovado.'
    else:
        motivo = f' Motivo: {ajuste.observacao_rh}' if ajuste.observacao_rh else ''
        titulo, corpo = 'Ajuste de ponto recusado', f'Seu pedido de {dia} foi recusado.{motivo}'
    notificar(
        _user_do_funcionario(ajuste.funcionario),
        titulo,
        corpo,
        reverse('ponto:meus_ajustes'),
        tag=f'ajuste-{ajuste.id}',
    )
    # O RH decidiu: o gestor que encaminhou também fica sabendo.
    if ajuste.analisado_por_gestor_id:
        decisao = 'aprovou' if ajuste.status == 'aprovado' else 'recusou'
        motivo = f' Motivo: {ajuste.observacao_rh}' if ajuste.status != 'aprovado' and ajuste.observacao_rh else ''
        notificar(
            [ajuste.analisado_por_gestor],
            f'O RH {decisao} um ajuste de ponto',
            f'{_resumo_do_ajuste(ajuste)}{motivo}',
            reverse('ponto:ajustes_pendentes'),
            tag=f'ajuste-{ajuste.id}',
            exceto=ajuste.analisado_por,
        )


def intervalo_curto(funcionario, data, saida, volta, minimo_segundos=60 * 60, em_segundo_plano=True):
    """
    Intervalo abaixo do mínimo -- 1h ou 15 min, conforme as horas trabalhadas
    (regra em `ponto.calculos.intervalo_minimo`): um aviso por caso para o RH/DP e
    para o gestor da equipe. Cada um abre a tela onde pode conferir o dia -- o RH
    o espelho, o gestor o ponto da equipe.
    """
    saida, volta = timezone.localtime(saida), timezone.localtime(volta)
    minutos = int((volta - saida).total_seconds() // 60)
    if minimo_segundos >= 60 * 60:
        titulo = 'Intervalo de almoço abaixo de 1h'
    else:
        titulo = f'Intervalo abaixo de {minimo_segundos // 60} min'
    corpo = f'{funcionario.nome} tirou {minutos} min de intervalo em {data:%d/%m} ({saida:%H:%M} às {volta:%H:%M}).'
    tag = f'intervalo-{funcionario.id}-{data:%Y%m%d}'
    periodo = f'data_inicio={data.isoformat()}&data_fim={data.isoformat()}'

    rh = list(_usuarios_rh_dp())
    notificar(
        rh, titulo, corpo,
        reverse('ponto:listar_calculo') + f'?funcionario={funcionario.id}&{periodo}',
        tag=tag, exceto=_user_de(funcionario), em_segundo_plano=em_segundo_plano,
    )
    # Quem é RH e gestor ao mesmo tempo já recebeu acima.
    ids_rh = {user.pk for user in rh}
    notificar(
        [user for user in _gestores_da_equipe(funcionario) if user.pk not in ids_rh], titulo, corpo,
        reverse('ponto:ponto_equipe_funcionario', args=[funcionario.id]) + f'?{periodo}',
        tag=tag, exceto=_user_de(funcionario), em_segundo_plano=em_segundo_plano,
    )
