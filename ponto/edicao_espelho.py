"""
Edição em lote do espelho de ponto (tela Espelho e cálculo): cada Ent./Saí.
vira uma caixa de texto e um "Salvar" grava todas as batidas alteradas de uma
vez. Por baixo, é o mesmo lançamento do lápis (`views.ajustar_marcacao_view`):
nunca mexe na MarcacaoRelogio; cria AjustePonto já aprovado. Isso para o RH/DP:
o que o gestor salva vira `folha.models.AlteracaoGestor` e só chega aqui
(`gravar_batidas`) quando o RH aprova.

Mês com a folha fechada não aceita correção de ninguém (`bloqueio_de_mes_fechado`).

Cada caixa vem com a origem da batida que mostrava (`m<id>` = batida do
relógio, `a<id>` = ajuste manual, vazio = sem batida). Ao salvar, o espelho é
recalculado e a origem precisa bater: se alguém mexeu no ponto no meio do
caminho, nada é gravado (senão a correção cairia na batida errada).

O que cada alteração faz:
- caixa vazia preenchida: batida que faltou (ajuste sem `marcacao_original`);
- batida do relógio com outro horário: correção (`marcacao_original` = ela);
- ajuste manual com outro horário: o ajuste antigo fica "rejeitado" com a
  observação de que foi substituído e entra um novo no lugar (nada é apagado);
- caixa apagada (31/12/2026): a batida sai da conta e nada entra no lugar. A do
  relógio ganha uma `BatidaExcluida` (continua gravada e o RH/DP pode
  restaurar); o ajuste manual fica "rejeitado" ("removido no espelho") e as
  batidas do relógio que ele corrigia são excluídas junto, senão o horário
  antigo reapareceria na caixa.

As batidas que sobram continuam pareadas em ordem de horário: apagar as duas do
meio de 13:00/16:30/16:50/17:00 deixa 13:00 e 17:00 no mesmo par.

Horário repetido: não se lança à mão um horário (data e minuto) em que a pessoa
já tem uma batida valendo (`ja_existe_batida`). Vale também para o lápis e para
a aprovação de pedido do colaborador. Ajuste manual que ficou em "a mais" (além
do 3º par, sem caixa) é excluído pela lixeira, assim como a batida do relógio.

Exceção (30/12/2026, só RH/DP): digitar numa caixa o horário de uma batida que
está em "a mais" no mesmo dia traz essa batida para a caixa. Ela passa a contar
uma vez só, e a que estava na caixa sai da conta. Nada é apagado: a batida do
relógio trazida fica em `AjustePonto.marcacoes_absorvidas` e o ajuste manual
trazido fica "rejeitado" (substituído).

No espelho do setor (um dia, várias pessoas) os nomes das caixas ganham o
prefixo da pessoa (`prefixo_do_funcionario`), e todo mundo é conferido antes
de gravar qualquer um (`conferir_batidas` + `gravar_batidas`).

Data da batida (`_momento_digitado`): a primeira vez que o horário acontece
depois da batida anterior da linha -- 21:00 depois das 20:00 é o mesmo dia,
00:20 depois das 21:00 é o dia seguinte. Não importa em que dia estava a batida
que a caixa mostrava: ao reordenar um turno da noite, uma caixa "+1" pode passar
a ter um horário de antes da meia-noite. Se isso passar de um turno
(`DURACAO_MAXIMA_TURNO`) desde a anterior, é erro de ordem. Com qualquer erro,
nada é gravado.
"""
import re
from datetime import datetime, time, timedelta
from typing import NamedTuple, Optional

from django.db import transaction
from django.utils import timezone

from .calculos import MAX_PARES_EXIBIDOS, calcular_periodo
from .forms import MENSAGEM_PERIODO_LONGO, periodo_longo_demais
from .models import AjustePonto, BatidaExcluida, MarcacaoRelogio
from .turnos import DURACAO_MAXIMA_TURNO


class Operacao(NamedTuple):
    """Uma caixa alterada do espelho. `dia` e `indice` dizem qual caixa (vazios no lápis e na lixeira)."""
    acao: str  # 'lancar' ou 'remover'
    evento: object
    tipo: Optional[str]
    momento: object
    dia: object = None
    indice: Optional[int] = None
    absorvidas: tuple = ()  # batidas de "a mais" com este mesmo horário, trazidas para a caixa


CELULAS_POR_DIA = 2 * MAX_PARES_EXIBIDOS
MOTIVO_PADRAO = 'Correção no espelho de ponto'
_CAMPO = re.compile(r'^b_(\d{8})_(\d+)$')
_HORARIO = re.compile(r'^(\d{1,2}):?(\d{2})$')


def nome_do_campo(data, indice):
    return f'b_{data:%Y%m%d}_{indice}'


def nome_da_origem(data, indice):
    return f'o_{data:%Y%m%d}_{indice}'


def prefixo_do_funcionario(funcionario):
    return f'f{funcionario.id}_'


def _sem_prefixo(dados, prefixo):
    if not prefixo:
        return dados
    return {chave[len(prefixo):]: valor for chave, valor in dados.items() if chave.startswith(prefixo)}


def codigo_da_origem(evento):
    if evento is None:
        return ''
    if evento.marcacao_id:
        return f'm{evento.marcacao_id}'
    if evento.ajuste_id:
        return f'a{evento.ajuste_id}'
    return ''


def chave_da_caixa(evento, dia, indice):
    """Identifica a batida (ou a caixa vazia) para achar a alteração pendente do gestor sobre ela."""
    return f'batida:{codigo_da_origem(evento) or f"v:{dia:%Y-%m-%d}:{indice}"}'


def bloqueio_de_mes_fechado(*dias):
    """Mensagem se algum dos dias cai num mês com a folha fechada; '' se pode corrigir (regra de 28/12/2026)."""
    from folha.models import competencias_fechadas, mensagem_folha_fechada  # `folha.models` não pode carregar no import

    fechados = competencias_fechadas(*[(dia, dia) for dia in dias if dia])
    return mensagem_folha_fechada(fechados) if fechados else ''


def dia_do_espelho(funcionario, data, tipo_evento, ajuste_id=None, marcacao_id=None):
    """
    A linha do espelho em que cai a batida de `data`. Só difere no dia 1º, quando
    a saída da madrugada pertence ao turno do último dia do mês anterior -- é o
    que decide qual folha ela muda.
    """
    if data.day != 1:
        return data
    vespera = data - timedelta(days=1)
    dia = calcular_periodo(funcionario, vespera, vespera)['dias'][0]
    for evento in dia['marcacoes']:
        if (ajuste_id and evento.ajuste_id == ajuste_id) or (marcacao_id and evento.marcacao_id == marcacao_id):
            return vespera
    if not ajuste_id and not marcacao_id and tipo_evento == 'saida' and dia['marcacao_impar']:
        return vespera
    return data


def _texto(evento):
    return timezone.localtime(evento.momento).strftime('%H:%M') if evento else ''


def ler_horario(texto):
    """'8:05', '08:05', '805' ou '0805' -> time(8, 5); None se não for um horário."""
    casamento = _HORARIO.match((texto or '').strip())
    if not casamento:
        return None
    hora, minuto = int(casamento[1]), int(casamento[2])
    if hora > 23 or minuto > 59:
        return None
    return time(hora, minuto)


def _normalizado(texto):
    horario = ler_horario(texto)
    return horario.strftime('%H:%M') if horario else (texto or '').strip()


def ja_existe_batida(funcionario, momento, ignorar_marcacoes=(), ignorar_ajustes=()):
    """
    Se a pessoa já tem uma batida valendo na data e no minuto de `momento`:
    ajuste manual aprovado ou batida do relógio não corrigida. `ignorar_*`: as
    que o próprio lançamento está substituindo ou removendo.
    """
    local = timezone.localtime(momento).replace(second=0, microsecond=0)
    aprovados = AjustePonto.objects.filter(funcionario=funcionario, status='aprovado')
    manual = aprovados.filter(
        data=local.date(),
        horario_ajustado__gte=local.time(),
        horario_ajustado__lte=local.time().replace(second=59, microsecond=999999),
    ).exclude(id__in=ignorar_ajustes)
    if manual.exists():
        return True
    do_relogio = set(MarcacaoRelogio.objects.filter(
        funcionario=funcionario, momento__gte=local, momento__lt=local + timedelta(minutes=1),
    ).values_list('id', flat=True))
    # Repetidas no mesmo minuto contam como uma só: corrigida a primeira, nenhuma vale.
    return (
        bool(do_relogio)
        and not do_relogio & set(ignorar_marcacoes)
        and not AjustePonto.alguma_corrigida(do_relogio)
    )


def mensagem_horario_repetido(momento):
    local = timezone.localtime(momento)
    return f'Já existe uma batida às {local:%H:%M} de {local:%d/%m/%Y}. Não é possível lançar o mesmo horário duas vezes.'


def _erros_de_horario_repetido(funcionario, operacoes):
    substituidas = [operacao.evento for operacao in operacoes if operacao.evento is not None]
    substituidas += [evento for operacao in operacoes for evento in operacao.absorvidas]
    marcacoes = {evento.marcacao_id for evento in substituidas if evento.marcacao_id}
    ajustes = {evento.ajuste_id for evento in substituidas if evento.ajuste_id}
    erros, novos = [], set()
    for operacao in operacoes:
        if operacao.acao != 'lancar':
            continue
        momento = operacao.momento
        if momento in novos or ja_existe_batida(funcionario, momento, marcacoes, ajustes):
            erros.append(mensagem_horario_repetido(momento))
        novos.add(momento)
    return erros


def _com_as_de_a_mais(dia, operacoes):
    """As operações do dia, com as batidas de "a mais" que cada horário digitado traz para a caixa."""
    return [
        operacao._replace(absorvidas=tuple(
            evento for evento in dia['batidas_a_mais']
            if evento.momento.replace(second=0, microsecond=0) == operacao.momento
        )) if operacao.acao == 'lancar' else operacao
        for operacao in operacoes
    ]


def remover_ajuste(ajuste, usuario, observacao='Removido no espelho de ponto.'):
    """Tira um ajuste manual da conta. Nada é apagado: ele fica "rejeitado"."""
    ajuste.status = 'rejeitado'
    ajuste.observacao_rh = observacao
    ajuste.analisado_por = usuario
    ajuste.analisado_em = timezone.now()
    ajuste.save(update_fields=['status', 'observacao_rh', 'analisado_por', 'analisado_em'])


def batidas_excluidas(funcionario, inicio, fim):
    """
    {dia do espelho: [BatidaExcluida]} do período, para mostrar e restaurar. A que
    depois foi corrigida por um ajuste valendo não entra: restaurar não a traria de volta.
    """
    absorvidas = AjustePonto.marcacoes_absorvidas.through.objects.filter(
        ajusteponto__funcionario=funcionario, ajusteponto__status='aprovado',
    ).values('marcacaorelogio_id')
    corrigidas = AjustePonto.objects.filter(
        funcionario=funcionario, status='aprovado', marcacao_original__isnull=False,
    ).values('marcacao_original_id')
    por_dia = {}
    for exclusao in (
        BatidaExcluida.objects
        .filter(marcacao__funcionario=funcionario, data__gte=inicio, data__lte=fim)
        .exclude(marcacao__in=absorvidas).exclude(marcacao__in=corrigidas)
        .select_related('marcacao').order_by('marcacao__momento')
    ):
        por_dia.setdefault(exclusao.data, []).append(exclusao)
    return por_dia


def eventos_das_celulas(dia):
    """As 6 caixas da linha (Ent.1..Saí.3), na ordem; None onde não há batida."""
    eventos = [evento for par in dia['pares'][:MAX_PARES_EXIBIDOS] for evento in par]
    return (eventos + [None] * CELULAS_POR_DIA)[:CELULAS_POR_DIA]


def celulas_do_dia(dia, digitados=None, prefixo='', pendentes=None, do_rh=(), mes_fechado=False):
    """
    O que o template precisa de cada caixa. `digitados`: valores de um envio com
    erro, para não perdê-los. `pendentes`: {chave: AlteracaoGestor} esperando o
    RH. `do_rh`: ajustes que o gestor não muda (lançados pelo RH/DP).
    """
    digitados = digitados or {}
    pendentes = pendentes or {}
    celulas = []
    for indice, evento in enumerate(eventos_das_celulas(dia)):
        nome = prefixo + nome_do_campo(dia['data'], indice)
        original = _texto(evento)
        celulas.append({
            'evento': evento,
            'tipo': 'entrada' if indice % 2 == 0 else 'saida',
            'nome': nome,
            'nome_origem': prefixo + nome_da_origem(dia['data'], indice),
            'origem': codigo_da_origem(evento),
            'original': original,
            'valor': digitados.get(nome, original),
            'pendente': pendentes.get(chave_da_caixa(evento, dia['data'], indice)),
            'do_rh': evento is not None and evento.ajuste_id in do_rh,
            'travada': mes_fechado or (evento is not None and evento.ajuste_id in do_rh),
        })
    return celulas


def _momento_digitado(horario, data, evento, anterior):
    """
    Data e hora de um horário digitado na linha de `data`; None se ele não cabe
    depois da batida `anterior` (erro de ordem).
    """
    if anterior is not None:
        momento = timezone.make_aware(datetime.combine(anterior.date(), horario))
        if momento <= anterior:
            momento += timedelta(days=1)
        return momento if momento - anterior <= DURACAO_MAXIMA_TURNO else None
    no_dia = timezone.make_aware(datetime.combine(data, horario))
    if evento is None:
        return no_dia
    # Primeira batida da linha: se já era de outro dia (entrou 00:05 no turno das
    # 23:00), vale o dia que deixa o horário novo mais perto do antigo.
    antigo = timezone.localtime(evento.momento)
    no_dia_antigo = timezone.make_aware(datetime.combine(antigo.date(), horario))
    return min(no_dia_antigo, no_dia, key=lambda momento: abs(momento - antigo))


def _conferir_dia(dia, dados):
    """(erros, operações) de uma linha do espelho."""
    data = dia['data']
    rotulo = f'{data:%d/%m}'
    erros, operacoes = [], []
    anterior = None
    for indice, evento in enumerate(eventos_das_celulas(dia)):
        nome = nome_do_campo(data, indice)
        original = _texto(evento)
        if nome in dados:
            if dados.get(nome_da_origem(data, indice), '') != codigo_da_origem(evento):
                return [
                    f'{rotulo}: as batidas deste dia mudaram depois que a tela foi aberta. '
                    'Recarregue o espelho e confira antes de salvar de novo.'
                ], []
            valor = _normalizado(dados.get(nome))
        else:
            valor = original

        if valor == original:
            if evento is not None:
                momento = timezone.localtime(evento.momento)
                if anterior is not None and momento <= anterior:
                    erros.append(f'{rotulo}: a batida das {original} fica antes da anterior ({anterior:%H:%M}). Confira a ordem.')
                anterior = momento
            continue

        if not valor:
            operacoes.append(Operacao('remover', evento, None, None, data, indice))
            continue

        horario = ler_horario(valor)
        if horario is None:
            erros.append(f'{rotulo}: "{valor}" não é um horário. Use HH:MM, por exemplo 08:05.')
            continue
        momento = _momento_digitado(horario, data, evento, anterior)
        if momento is None:
            erros.append(f'{rotulo}: {valor} fica antes da batida anterior ({anterior:%H:%M}). Confira a ordem.')
            continue
        anterior = momento
        operacoes.append(Operacao('lancar', evento, 'entrada' if indice % 2 == 0 else 'saida', momento, data, indice))
    return erros, operacoes


def _datas_do_formulario(dados):
    datas = set()
    for chave in dados:
        casamento = _CAMPO.match(chave)
        if casamento:
            try:
                datas.add(datetime.strptime(casamento[1], '%Y%m%d').date())
            except ValueError:
                pass
    return datas


def conferir_batidas(funcionario, dados, prefixo='', traz_a_mais=False):
    """
    (operações, erros) das caixas de `funcionario` no POST `dados`, sem gravar nada.
    `traz_a_mais` (RH/DP): horário igual ao de uma batida em "a mais" não é
    repetido, traz a batida para a caixa.
    """
    dados = _sem_prefixo(dados, prefixo)
    datas = _datas_do_formulario(dados)
    if not datas:
        return [], []
    if periodo_longo_demais(min(datas), max(datas)):
        return [], [MENSAGEM_PERIODO_LONGO]

    erros, operacoes = [], []
    for dia in calcular_periodo(funcionario, min(datas), max(datas))['dias']:
        if dia['data'] in datas:
            erros_do_dia, operacoes_do_dia = _conferir_dia(dia, dados)
            erros += erros_do_dia
            operacoes += _com_as_de_a_mais(dia, operacoes_do_dia) if traz_a_mais else operacoes_do_dia
    bloqueio = bloqueio_de_mes_fechado(*{operacao.dia for operacao in operacoes})
    if bloqueio:
        erros.append(bloqueio)
    erros += _erros_de_horario_repetido(funcionario, operacoes)
    return operacoes, erros


def _ajuste_para_trocar(funcionario, evento):
    return AjustePonto.objects.select_for_update().get(id=evento.ajuste_id, funcionario=funcionario)


def gravar_batidas(funcionario, operacoes, usuario, motivo='', aprovado_por=None):
    """
    Grava as operações de `conferir_batidas`. Chame dentro de uma transação.
    `aprovado_por`: o RH/DP que aprovou, quando `usuario` é o gestor que pediu.
    'remover' precisa do `dia` da operação: é a linha do espelho da batida excluída.
    """
    analista = aprovado_por or usuario
    motivo = (motivo or '').strip() or MOTIVO_PADRAO
    agora = timezone.now()
    for operacao in operacoes:
        evento = operacao.evento
        marcacao_original_id = evento.marcacao_id if evento else None
        if operacao.acao == 'remover':
            excluidas = {marcacao_original_id}
            if evento.ajuste_id:
                antigo = _ajuste_para_trocar(funcionario, evento)
                excluidas = {antigo.marcacao_original_id, *antigo.marcacoes_absorvidas.values_list('id', flat=True)}
                remover_ajuste(antigo, analista)
            for marcacao_id in excluidas - {None}:
                BatidaExcluida.objects.get_or_create(marcacao_id=marcacao_id, defaults={
                    'data': operacao.dia, 'motivo': motivo, 'solicitado_por': usuario, 'aprovado_por': analista,
                })
        else:
            local = timezone.localtime(operacao.momento)
            substituido = f'Substituído no espelho de ponto por {local:%d/%m/%Y %H:%M}.'
            fora_da_conta = set()  # batidas do relógio que saem da conta além da original
            if evento is not None and evento.ajuste_id:
                antigo = _ajuste_para_trocar(funcionario, evento)
                marcacao_original_id = antigo.marcacao_original_id
                fora_da_conta.update(antigo.marcacoes_absorvidas.values_list('id', flat=True))
                remover_ajuste(antigo, analista, substituido)
            for absorvida in operacao.absorvidas:
                if absorvida.ajuste_id:
                    antigo = _ajuste_para_trocar(funcionario, absorvida)
                    fora_da_conta.add(antigo.marcacao_original_id)
                    fora_da_conta.update(antigo.marcacoes_absorvidas.values_list('id', flat=True))
                    remover_ajuste(antigo, analista, substituido)
                else:
                    fora_da_conta.add(absorvida.marcacao_id)
            novo = AjustePonto.objects.create(
                funcionario=funcionario, data=local.date(), tipo_evento=operacao.tipo,
                horario_ajustado=local.time().replace(second=0, microsecond=0),
                marcacao_original_id=marcacao_original_id, motivo=motivo,
                # Lançado pelo RH/DP (ou já aprovado por ele): sai aprovado (igual ao lápis).
                usuario=usuario, status='aprovado', solicitado_por=usuario,
                analisado_por=analista, analisado_em=agora,
            )
            novo.marcacoes_absorvidas.set(fora_da_conta - {None, marcacao_original_id})
