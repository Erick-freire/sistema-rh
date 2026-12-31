"""
Alterações do gestor no ponto e na folha: esperam a aprovação do RH (regra de
28/12/2026). O gestor continua usando as mesmas telas, mas o que ele muda vira
uma `AlteracaoGestor` pendente e só vale depois que o RH/DP aprova, uma a uma
ou em lote, na aba "Alterações dos gestores". A folha não fecha com pendência.

O RH/DP é definitivo: o que ele altera vale na hora, derruba a alteração
pendente do gestor no mesmo lugar (`superar`) e fica travado para o gestor
(`celula_do_rh`, `ajustes_do_rh`).

Quem é gestor e também tem acesso de RH conta como RH.
"""
from datetime import datetime

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from funcionarios import notificacoes
from funcionarios.models import Atestado, OcorrenciaEPI
from ponto import edicao_espelho
from ponto.calculos import _Evento
from ponto.models import AjustePonto, FuncionarioJornada, Horario, MarcacaoRelogio, TrocaDeDia

from . import colunas, services
from .models import AlteracaoCelula, AlteracaoGestor, competencias_fechadas, mensagem_folha_fechada

MENSAGEM_DO_RH = 'O RH já definiu este valor. Para mudar, fale com o RH.'


class NaoAplicavel(Exception):
    """A alteração não pode mais ser aplicada; a mensagem vai para o RH."""


def precisa_do_rh(user):
    """Se o que esta conta altera no ponto e na folha depende da aprovação do RH."""
    return not user.usuario.eh_dp_ou_rh()


def foi_o_rh(user):
    usuario = getattr(user, 'usuario', None)
    return usuario is not None and usuario.eh_dp_ou_rh()


# ---------- O que o RH/DP definiu, o gestor não muda ----------

def alteracao_do_rh(alteracao):
    """Se a última `AlteracaoCelula` de uma célula foi lançada direto pelo RH/DP."""
    return alteracao is not None and alteracao.aprovado_por_id is None and foi_o_rh(alteracao.alterado_por)


def celula_do_rh(linha, campo):
    return alteracao_do_rh(
        AlteracaoCelula.objects.filter(linha=linha, campo=campo).select_related('alterado_por__usuario').first()
    )


def ajustes_do_rh(funcionario, ids=None):
    """Ids dos lançamentos manuais que valem no ponto da pessoa e foram feitos direto pelo RH/DP."""
    ajustes = AjustePonto.objects.filter(funcionario=funcionario, status='aprovado').filter(
        Q(solicitado_por__usuario__papel__in=('rh', 'dp')) | Q(solicitado_por__usuario__acesso_rh=True),
    )
    if ids is not None:
        ajustes = ajustes.filter(id__in=ids)
    return set(ajustes.values_list('id', flat=True))


# ---------- Registrar ----------

def chave_da_celula(linha, campo):
    return f'celula:{linha.id}:{campo}'


def chave_da_linha(fechamento):
    return f'linha:{fechamento.id}'


def _pendentes(funcionario, chaves):
    return AlteracaoGestor.objects.filter(funcionario=funcionario, chave__in=chaves, status='pendente')


def superar(funcionario, chaves, user, observacao='O RH alterou direto.'):
    """Derruba as alterações pendentes nesses lugares. Devolve quantas eram."""
    return _pendentes(funcionario, chaves).update(
        status='superada', analisado_por=user, analisado_em=timezone.now(), observacao=observacao,
    )


@transaction.atomic
def registrar(user, tipo, funcionario, chave, descricao, **campos):
    """Guarda a alteração do gestor à espera do RH; a que estava pendente no mesmo lugar sai da fila."""
    superar(funcionario, [chave], user, 'Trocada por uma alteração mais nova do gestor.')
    # Um aviso por leva: quem ajusta a folha inteira faria o celular do RH tocar a cada célula.
    primeira = not AlteracaoGestor.objects.filter(solicitado_por=user, status='pendente').exists()
    for campo in ('valor_anterior', 'valor_novo'):
        campos[campo] = (campos.get(campo) or '')[:200]
    alteracao = AlteracaoGestor.objects.create(
        tipo=tipo, funcionario=funcionario, chave=chave, descricao=descricao[:200], solicitado_por=user, **campos,
    )
    if primeira:
        notificacoes.alteracoes_de_gestor_para_aprovar(user)
    return alteracao


def registrar_celula(user, linha, coluna, texto):
    """
    Célula da grade mudada pelo gestor. Devolve a alteração pendente, ou None se
    o valor digitado é o que já vale (desiste da que estava pendente).
    """
    antes, depois = services.conferir_celula(linha, coluna, texto)
    chave = chave_da_celula(linha, coluna.campo)
    if antes == depois:
        superar(linha.funcionario, [chave], user, 'O gestor voltou ao valor atual.')
        return None
    return registrar(
        user, 'celula', linha.funcionario, chave,
        f'{coluna.rotulo} · {linha.fechamento.competencia_extenso}',
        valor_anterior=antes, valor_novo=depois, dados={'campo': coluna.campo, 'valor': texto},
        fechamento=linha.fechamento, linha=linha,
    )


def _texto_do_momento(momento, dia):
    local = timezone.localtime(momento)
    return f'{local:%H:%M}' if local.date() == dia else f'{local:%H:%M} ({local:%d/%m})'


def registrar_batida(user, funcionario, operacao, motivo='', dia=None, chave=None):
    """Uma `edicao_espelho.Operacao` do gestor (espelho, lápis ou lixeira)."""
    dia = operacao.dia or dia
    evento = operacao.evento
    tipo = {'entrada': 'Entrada', 'saida': 'Saída'}.get(operacao.tipo, 'Batida')
    momento = timezone.localtime(operacao.momento) if operacao.momento else None
    return registrar(
        user, 'batida', funcionario, chave or edicao_espelho.chave_da_caixa(evento, dia, operacao.indice),
        f'{tipo} de {dia:%d/%m/%Y}',
        valor_anterior=_texto_do_momento(evento.momento, dia) if evento else '',
        valor_novo=_texto_do_momento(momento, dia) if momento else 'excluir',
        motivo=motivo or edicao_espelho.MOTIVO_PADRAO, data_inicio=dia, data_fim=dia,
        dados={
            'acao': operacao.acao, 'tipo_evento': operacao.tipo,
            'momento': momento.strftime('%Y-%m-%d %H:%M') if momento else '',
            'marcacao_id': evento.marcacao_id if evento else None,
            'ajuste_id': evento.ajuste_id if evento else None,
        },
    )


def erros_de_batida_do_rh(funcionario, operacoes):
    """As operações do gestor sobre batidas que o RH/DP lançou."""
    ids = [operacao.evento.ajuste_id for operacao in operacoes if operacao.evento and operacao.evento.ajuste_id]
    do_rh = ajustes_do_rh(funcionario, ids) if ids else set()
    return [
        f'{operacao.dia:%d/%m}: a batida das {timezone.localtime(operacao.evento.momento):%H:%M} foi lançada pelo RH. '
        'Para mudar, fale com o RH.'
        for operacao in operacoes if operacao.evento and operacao.evento.ajuste_id in do_rh
    ]


def salvar_batidas(user, funcionario, operacoes, motivo=''):
    """
    Batidas já conferidas do espelho: o RH/DP grava direto (e derruba o que o
    gestor tinha pendente nas mesmas caixas); o gestor manda para aprovação.
    """
    if precisa_do_rh(user):
        for operacao in operacoes:
            registrar_batida(user, funcionario, operacao, motivo)
        return
    superar(
        funcionario,
        [edicao_espelho.chave_da_caixa(evento, o.dia, o.indice) for o in operacoes for evento in (o.evento, *o.absorvidas)],
        user,
    )
    edicao_espelho.gravar_batidas(funcionario, operacoes, user, motivo)


# ---------- Aplicar (quando o RH aprova) ----------

def _exigir_mes_aberto(inicio, fim):
    fechados = competencias_fechadas((inicio, fim))
    if fechados:
        raise NaoAplicavel(mensagem_folha_fechada(fechados))


def _aplicar_celula(alteracao, user):
    linha = alteracao.linha
    if linha is None:
        raise NaoAplicavel('A pessoa não está mais neste fechamento.')
    if not linha.fechamento.aberto:
        raise NaoAplicavel(mensagem_folha_fechada([linha.fechamento]))
    coluna = colunas.COLUNAS_POR_CAMPO[alteracao.dados['campo']]
    try:
        services.gravar_celula(linha, coluna, alteracao.dados['valor'], alteracao.solicitado_por, aprovado_por=user)
    except colunas.ValorInvalido as erro:
        raise NaoAplicavel(str(erro))


def _aplicar_linha_incluir(alteracao, user):
    fechamento, funcionario = alteracao.fechamento, alteracao.funcionario
    if not fechamento.aberto:
        raise NaoAplicavel(mensagem_folha_fechada([fechamento]))
    if not services.funcionarios_da_folha().filter(id=funcionario.id).exists():
        raise NaoAplicavel('A pessoa não está mais ativa.')
    if not fechamento.linhas.filter(funcionario=funcionario).exists():
        services.nova_linha(fechamento, funcionario, services.linha_anterior(fechamento, funcionario))


def _aplicar_linha_remover(alteracao, user):
    if not alteracao.fechamento.aberto:
        raise NaoAplicavel(mensagem_folha_fechada([alteracao.fechamento]))
    linha = alteracao.fechamento.linhas.filter(funcionario=alteracao.funcionario).first()
    if linha is not None:
        remover_linha(linha, user)


def remover_linha(linha, user):
    """Tira a pessoa do fechamento; o que o gestor tinha pendente na linha dela perde o sentido."""
    linha.alteracoes_de_gestor.filter(status='pendente', tipo='celula').update(
        status='superada', analisado_por=user, analisado_em=timezone.now(), observacao='A pessoa saiu do fechamento.',
    )
    linha.delete()


def _aplicar_batida(alteracao, user):
    dados, funcionario = alteracao.dados, alteracao.funcionario
    _exigir_mes_aberto(alteracao.data_inicio, alteracao.data_inicio)
    mudou = 'A batida mudou depois do pedido do gestor. Confira o espelho e rejeite este pedido.'
    evento, marcacoes, ajustes = None, [], []
    if dados['ajuste_id']:
        ajustes = [dados['ajuste_id']]
        if not AjustePonto.objects.filter(id=ajustes[0], funcionario=funcionario, status='aprovado').exists():
            raise NaoAplicavel(mudou)
        evento = _Evento(momento=None, manual=True, ajuste_id=ajustes[0])
    elif dados['marcacao_id']:
        marcacoes = [dados['marcacao_id']]
        corrigida = AjustePonto.alguma_corrigida(marcacoes)
        if corrigida or not MarcacaoRelogio.objects.filter(id=marcacoes[0], funcionario=funcionario).exists():
            raise NaoAplicavel(mudou)
        evento = _Evento(momento=None, manual=False, marcacao_id=marcacoes[0])
    momento = None
    if dados['acao'] == 'lancar':
        momento = timezone.make_aware(datetime.strptime(dados['momento'], '%Y-%m-%d %H:%M'))
        if edicao_espelho.ja_existe_batida(funcionario, momento, marcacoes, ajustes):
            raise NaoAplicavel(edicao_espelho.mensagem_horario_repetido(momento))
    edicao_espelho.gravar_batidas(
        funcionario,
        [edicao_espelho.Operacao(dados['acao'], evento, dados['tipo_evento'], momento, alteracao.data_inicio)],
        alteracao.solicitado_por, alteracao.motivo, aprovado_por=user,
    )


def _aplicar_atestado_lancar(alteracao, user):
    _exigir_mes_aberto(alteracao.data_inicio, alteracao.data_fim)
    Atestado.objects.create(
        funcionario=alteracao.funcionario, data_inicio=alteracao.data_inicio, data_fim=alteracao.data_fim,
        motivo=alteracao.motivo[:200], minutos_abonados=alteracao.dados.get('minutos_abonados'),
        lancado_por=alteracao.solicitado_por, arquivo=alteracao.arquivo.name,
    )


def _aplicar_horas_abonar(alteracao, user):
    _exigir_mes_aberto(alteracao.data_inicio, alteracao.data_fim)
    Atestado.objects.create(
        funcionario=alteracao.funcionario, data_inicio=alteracao.data_inicio, data_fim=alteracao.data_fim,
        motivo=alteracao.motivo[:200], minutos_abonados=alteracao.dados['minutos_abonados'], abono_de_horas=True,
        lancado_por=alteracao.solicitado_por,
    )


def _aplicar_atestado_excluir(alteracao, user):
    _exigir_mes_aberto(alteracao.data_inicio, alteracao.data_fim)
    Atestado.objects.filter(id=alteracao.dados['atestado_id'], funcionario=alteracao.funcionario).delete()


def _aplicar_troca_lancar(alteracao, user):
    from ponto.forms import TrocaDeDiaForm

    form = TrocaDeDiaForm({
        'data_falta': alteracao.dados['data_falta'], 'data_compensacao': alteracao.dados['data_compensacao'],
        'motivo': alteracao.motivo,
    }, funcionario=alteracao.funcionario)
    if not form.is_valid():
        raise NaoAplicavel(' '.join(erro for lista in form.errors.values() for erro in lista))
    troca = form.save(commit=False)
    troca.funcionario = alteracao.funcionario
    troca.lancado_por = alteracao.solicitado_por
    troca.save()


def _aplicar_troca_excluir(alteracao, user):
    troca = TrocaDeDia.objects.filter(id=alteracao.dados['troca_id'], funcionario=alteracao.funcionario).first()
    if troca is None:
        return
    bloqueio = troca.bloqueio_por_fechamento()
    if bloqueio:
        raise NaoAplicavel(bloqueio)
    troca.delete()


def _aplicar_jornada(alteracao, user):
    horario = Horario.objects.filter(id=alteracao.dados['horario_id']).first()
    if horario is None:
        raise NaoAplicavel('O horário pedido foi excluído do cadastro.')
    FuncionarioJornada.objects.update_or_create(
        funcionario=alteracao.funcionario, data_inicio=alteracao.data_inicio, defaults={'horario': horario},
    )


_APLICAR = {
    'celula': _aplicar_celula,
    'linha_incluir': _aplicar_linha_incluir,
    'linha_remover': _aplicar_linha_remover,
    'batida': _aplicar_batida,
    'atestado_lancar': _aplicar_atestado_lancar,
    'atestado_excluir': _aplicar_atestado_excluir,
    'horas_abonar': _aplicar_horas_abonar,
    'horas_excluir': _aplicar_atestado_excluir,
    'troca_lancar': _aplicar_troca_lancar,
    'troca_excluir': _aplicar_troca_excluir,
    'jornada': _aplicar_jornada,
}


@transaction.atomic
def aprovar(alteracao_id, user):
    """Aplica a alteração. `NaoAplicavel` = nada mudou e ela continua pendente."""
    alteracao = AlteracaoGestor.objects.select_for_update().get(id=alteracao_id)
    if alteracao.status != 'pendente':
        raise NaoAplicavel('Esta alteração já foi analisada.')
    _APLICAR[alteracao.tipo](alteracao, user)
    if alteracao.fechamento_id is None:  # mexe no ponto: a folha aberta precisa recalcular
        services.recalcular_ao_abrir(alteracao.funcionario, alteracao.data_inicio, alteracao.data_fim)
    alteracao.status = 'aprovada'
    alteracao.analisado_por = user
    alteracao.analisado_em = timezone.now()
    alteracao.save(update_fields=['status', 'analisado_por', 'analisado_em'])
    return alteracao


def aprovar_em_lote(ids, user):
    """
    Aprova na ordem em que o gestor pediu. O que não deu para aplicar é tentado
    de novo enquanto algo avançar: trocar 08:00 por 12:00 só cabe depois de o
    12:00 ter virado 13:00. Devolve (aprovadas, [(alteração, erro)]).
    """
    aprovadas = []
    restantes = list(
        AlteracaoGestor.objects.filter(id__in=ids, status='pendente').select_related('funcionario').order_by('id')
    )
    while True:
        erros = []
        for alteracao in restantes:
            try:
                aprovadas.append(aprovar(alteracao.id, user))
            except NaoAplicavel as erro:
                erros.append((alteracao, str(erro)))
        if not erros or len(erros) == len(restantes):
            break
        restantes = [alteracao for alteracao, _ in erros]
    notificacoes.alteracoes_de_gestor_analisadas(aprovadas, 'aprovou')
    return aprovadas, erros


@transaction.atomic
def rejeitar_em_lote(ids, user, motivo):
    alteracoes = list(AlteracaoGestor.objects.select_for_update().filter(id__in=ids, status='pendente'))
    AlteracaoGestor.objects.filter(id__in=[a.id for a in alteracoes]).update(
        status='rejeitada', analisado_por=user, analisado_em=timezone.now(), observacao=motivo[:500],
    )
    notificacoes.alteracoes_de_gestor_analisadas(alteracoes, 'recusou', motivo)
    return alteracoes


# ---------- Consultas das telas ----------

def pendentes_do_periodo(funcionario, inicio, fim):
    """O que o gestor mudou no ponto da pessoa nesses dias e o RH ainda não analisou."""
    return AlteracaoGestor.objects.filter(
        funcionario=funcionario, status='pendente', fechamento__isnull=True, data_inicio__lte=fim,
    ).filter(Q(data_fim__isnull=True) | Q(data_fim__gte=inicio)).order_by('data_inicio', 'id')


def pendentes_do_fechamento(fechamento):
    """
    (alterações de gestores, pedidos de colaboradores já aprovados pelo gestor)
    que o RH precisa analisar antes de fechar a competência.
    """
    inicio, fim = services.periodo_da_competencia(fechamento.competencia)
    alteracoes = AlteracaoGestor.objects.filter(status='pendente').filter(
        Q(fechamento=fechamento)
        | Q(fechamento__isnull=True, data_inicio__lte=fim) & (Q(data_fim__isnull=True) | Q(data_fim__gte=inicio)),
    )
    pedidos = AjustePonto.objects.filter(status='pendente_rh', data__gte=inicio, data__lte=fim)
    return alteracoes, pedidos


def advertencias_a_confirmar(fechamento=None):
    """Advertências de EPI que o gestor aprovou e o RH ainda não confirmou (só as do mês, com `fechamento`)."""
    advertencias = OcorrenciaEPI.objects.filter(tipo='advertencia', status_advertencia='pendente_rh')
    if fechamento is not None:
        advertencias = advertencias.filter(services.registrada_no_mes(fechamento.competencia))
    return advertencias


def pedidos_com_o_gestor(fechamento):
    """Pedidos de colaboradores que o gestor ainda não analisou: não impedem de fechar (o RH não os recebeu)."""
    inicio, fim = services.periodo_da_competencia(fechamento.competencia)
    return AjustePonto.objects.filter(status='pendente', data__gte=inicio, data__lte=fim)
