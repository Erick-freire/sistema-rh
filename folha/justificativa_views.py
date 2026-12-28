"""
Aba "Justificativas" do fechamento (pedido do usuário em 24/11/2026):
lançamento em massa de afastamento, férias, licença, suspensão, curso...
Funciona como a matriz de EPI: o RH cria a justificativa (só o nome, que é o
que o espelho mostra nos dias) e, ao abri-la, coloca e tira pessoas em massa,
cada uma com o período (De/Até) em que a justificativa vale. A justificativa
nunca se encerra: fica até ser excluída; quem passou dos seus dias sai da tabela.

Os dias passam a valer no espelho na hora (`ponto.calculos._dias_justificados`),
e as linhas dessas pessoas nos fechamentos ABERTOS que os dias tocam ficam
marcadas para recalcular: a grade recalcula em lotes quando for aberta. Mês com
a folha FECHADA não muda: o RH reabre o fechamento antes.

Quem já tem outra justificativa nesses dias sai dela nesses dias: vale a
justificativa em que a pessoa está sendo colocada, ou cujas datas mudaram
(`PeriodoJustificado.sobrepor`). O que mudou nas outras fica num quadro no topo.

Só DP/RH, como as regras de prêmios: a justificativa vale para a empresa toda.
Quem entra e sai segue quem altera o ponto (`Usuario.funcionarios_que_altera`):
DP/RH coloca a si mesmo e a outro DP/RH.
"""
from collections import defaultdict
from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, Max, Min, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST

from funcionarios.decorators import papel_required

from . import services
from .forms import JustificativaForm
from .views import _quem
from .models import (
    Fechamento, Justificativa, LinhaFechamento, PeriodoJustificado, competencias_fechadas, mensagem_folha_fechada,
)


def _alteraveis(request):
    """Quem esta conta pode colocar, mudar ou tirar de uma justificativa."""
    return request.user.usuario.funcionarios_que_altera()


def _ler_data(texto):
    try:
        return date.fromisoformat((texto or '').strip())
    except ValueError:
        return None


def _meses(inicio, fim):
    """Dia 1 de cada mês de `inicio` a `fim`."""
    mes = inicio.replace(day=1)
    while mes <= fim:
        yield mes
        mes = date(mes.year + mes.month // 12, mes.month % 12 + 1, 1)


def _marcar_recalculo(periodos):
    """
    `periodos`: [(funcionario_id, início, fim)]. Marca para recalcular as linhas
    dessas pessoas nos fechamentos abertos que os dias tocam e devolve esses
    fechamentos. A tela do fechamento recalcula em lotes, sem desfazer o que
    foi ajustado à mão (`services.aplicar_ponto`).
    """
    por_periodo = defaultdict(set)
    for funcionario_id, inicio, fim in periodos:
        por_periodo[(inicio, fim)].add(funcionario_id)
    if not por_periodo:
        return []
    filtro = Q()
    for (inicio, fim), ids in por_periodo.items():
        filtro |= Q(
            funcionario_id__in=ids, fechamento__competencia__gte=inicio.replace(day=1), fechamento__competencia__lte=fim,
        )
    linhas = LinhaFechamento.objects.filter(filtro, fechamento__status='aberto')
    fechamentos = list(Fechamento.objects.filter(id__in=linhas.values('fechamento_id')).order_by('competencia'))
    linhas.update(ponto_pendente=True)
    return fechamentos


def _aviso_recalculo(fechamentos):
    """Complemento da mensagem de sucesso: o espelho muda na hora; a folha aberta, ao abrir a grade."""
    if not fechamentos:
        return 'O espelho de ponto já mostra a mudança.'
    meses = ', '.join(f.competencia_extenso for f in fechamentos)
    return f'O espelho já mostra a mudança, e o fechamento de {meses} recalcula o ponto dessas pessoas ao abrir a grade.'


def _tocar(justificativa, request):
    """A justificativa mexida por último fica no topo da lista."""
    justificativa.atualizado_por = request.user
    justificativa.save(update_fields=['atualizado_por', 'atualizado_em'])


def _chave_quadros(justificativa):
    return f'justificativa_{justificativa.id}_quadros'


def _guardar_quadro(request, justificativa, titulo, itens, classe):
    """
    Listas de uma ação em massa (o que não mudou, o que mudou em outras
    justificativas): o aviso (toast) some em 5 segundos, então a lista fica num
    quadro no topo da página até a próxima visita. `classe`: 'erro' ou 'aviso'.
    """
    chave = _chave_quadros(justificativa)
    request.session[chave] = request.session.get(chave, []) + [{'titulo': titulo, 'itens': itens, 'classe': classe}]


def _guardar_sobrepostas(request, justificativa, avisos):
    if avisos:
        _guardar_quadro(
            request, justificativa,
            f'Tinham outra justificativa nesses dias. Nesses dias passa a valer {justificativa.nome}, e a outra mudou:',
            avisos, 'aviso',
        )


def _texto_sobrepostas(avisos):
    """Complemento da mensagem de sucesso quando alguém saiu de outra justificativa."""
    if not avisos:
        return ''
    return f' {len(avisos)} período(s) de outra justificativa deram lugar a esta (lista no topo da página).'


# ---------- Lista e criação ----------

@login_required
@papel_required('rh', 'dp')
def justificativas_view(request):
    form = JustificativaForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        justificativa = form.save(commit=False)
        justificativa.atualizado_por = request.user
        justificativa.save()
        messages.success(request, f'Justificativa criada: {justificativa.nome}. Agora coloque nela as pessoas e os dias.')
        return redirect('folha:justificativa', justificativa_id=justificativa.id)

    # Nunca se encerra: fica na lista até ser excluída. Quem já passou dos seus dias não conta.
    hoje = timezone.localdate()
    vigentes = Q(periodos__data_fim__gte=hoje)
    justificativas = Justificativa.objects.filter(excluida_em__isnull=True).annotate(
        total_pessoas=Count('periodos__funcionario', filter=vigentes, distinct=True),
        em_vigor=Count('periodos', filter=Q(periodos__data_inicio__lte=hoje, periodos__data_fim__gte=hoje)),
        primeiro_dia=Min('periodos__data_inicio', filter=vigentes),
        ultimo_dia=Max('periodos__data_fim', filter=vigentes),
    )
    return render(request, 'folha/justificativas.html', {
        'form': form,
        'justificativas': justificativas,
    })


# ---------- Uma justificativa: a tabela de pessoas e dias ----------

@login_required
@papel_required('rh', 'dp')
@require_GET
def justificativa_view(request, justificativa_id):
    """
    A tabela (pessoa, De, Até) e a escolha de quem colocar. Na tabela só fica
    quem ainda tem dias por vir: quem já passou do último dia sai dela sozinho
    e não aparece mais na tela (pedido do usuário em 09/12/2026). O período
    continua gravado: o espelho daqueles dias depende dele.
    """
    justificativa = get_object_or_404(Justificativa, id=justificativa_id, excluida_em__isnull=True)
    hoje = timezone.localdate()
    alteraveis = set(_alteraveis(request).values_list('id', flat=True))
    meses_fechados = set(Fechamento.objects.filter(status='fechado').values_list('competencia', flat=True))
    # Uma linha por período; quem foi colocado por dias soltos (`por_dias`) fica numa
    # linha só, sem De/Até: os dias aparecem na janela do olho.
    linhas, por_dias = [], {}
    for periodo in (
        justificativa.periodos.filter(data_fim__gte=hoje)
        .select_related('funcionario__setor', 'lancado_por__usuario__funcionario')
    ):
        travado = any(mes in meses_fechados for mes in _meses(periodo.data_inicio, periodo.data_fim))
        linha = por_dias.get(periodo.funcionario_id) if periodo.por_dias else None
        if linha is None:
            linha = {
                'funcionario': periodo.funcionario,
                'periodo': periodo,
                'periodos': [],
                'por_dias': periodo.por_dias,
                'travado': False,
                'pode_alterar': periodo.funcionario_id in alteraveis,
                'lancado_por': _quem(periodo.lancado_por) if periodo.lancado_por_id else '',
            }
            linhas.append(linha)
            if periodo.por_dias:
                por_dias[periodo.funcionario_id] = linha
        linha['periodos'].append(periodo)
        linha['travado'] = linha['travado'] or travado
    for linha in linhas:
        periodos = linha['periodos']
        linha['editavel'] = linha['pode_alterar'] and not linha['travado']
        linha['ids'] = ','.join(str(periodo.id) for periodo in periodos)
        linha['primeiro_dia'] = periodos[0].data_inicio
        linha['ultimo_dia'] = periodos[-1].data_fim
        linha['em_vigor'] = any(periodo.data_inicio <= hoje <= periodo.data_fim for periodo in periodos)
        linha['dias'] = [
            periodo.data_inicio + timedelta(days=n) for periodo in periodos for n in range(periodo.dias)
        ] if linha['por_dias'] else []
        linha['total_dias'] = sum(periodo.dias for periodo in periodos)

    na_justificativa = {linha['funcionario'].id for linha in linhas}
    # A outra justificativa em vigor ou por vir de cada um: colocar aqui nesses dias tira a pessoa de lá.
    em_outra = {}
    for outro in (
        PeriodoJustificado.objects.filter(data_fim__gte=hoje, funcionario_id__in=alteraveis)
        .exclude(justificativa=justificativa).select_related('justificativa').order_by('data_inicio')
    ):
        em_outra.setdefault(outro.funcionario_id, outro)
    candidatos = [
        {'funcionario': funcionario, 'ja_esta': funcionario.id in na_justificativa, 'em_outra': em_outra.get(funcionario.id)}
        for funcionario in services.funcionarios_da_folha().filter(id__in=alteraveis).select_related('setor')
    ]
    return render(request, 'folha/justificativa.html', {
        'justificativa': justificativa,
        'quadros': request.session.pop(_chave_quadros(justificativa), []),
        'linhas': linhas,
        'pessoas': len(na_justificativa),
        'em_vigor': len({linha['funcionario'].id for linha in linhas if linha['em_vigor']}),
        'editaveis': sum(1 for linha in linhas if linha['editavel']),
        'candidatos': candidatos,
        'setores': sorted({item['funcionario'].setor.nome for item in candidatos if item['funcionario'].setor}),
        'hoje': hoje,
    })


def _trechos(dias):
    """Dias soltos em trechos (início, fim): os dias seguidos viram um trecho só."""
    trechos = []
    for dia in sorted(set(dias)):
        if trechos and dia == trechos[-1][1] + timedelta(days=1):
            trechos[-1] = (trechos[-1][0], dia)
        else:
            trechos.append((dia, dia))
    return trechos


def _descrever_trechos(trechos):
    partes = [
        f'{inicio:%d/%m/%Y}' if inicio == fim else f'{inicio:%d/%m/%Y} a {fim:%d/%m/%Y}' for inicio, fim in trechos
    ]
    return ', '.join(partes)


@login_required
@papel_required('rh', 'dp')
@require_POST
def colocar_na_justificativa_view(request, justificativa_id):
    """
    Coloca os marcados na justificativa, todos com os mesmos dias: um período
    (primeiro e último dia) ou dias soltos marcados no calendário (pedido do
    usuário em 09/12/2026: o curso do aprendiz não tem dia fixo). Dias soltos
    viram uma linha por trecho de dias seguidos. Quem já tem outra
    justificativa nesses dias sai dela nesses dias; se já está nesta, os
    períodos que se cruzam viram um só.
    """
    justificativa = get_object_or_404(Justificativa, id=justificativa_id, excluida_em__isnull=True)
    voltar = redirect('folha:justificativa', justificativa_id=justificativa.id)
    por_dias = request.POST.get('modo') == 'dias'
    if por_dias:
        lidos = [_ler_data(valor) for valor in request.POST.getlist('dias')]
        if not lidos or None in lidos:
            messages.error(request, 'Marque no calendário ao menos um dia.')
            return voltar
        trechos = _trechos(lidos)
    else:
        inicio, fim = _ler_data(request.POST.get('data_inicio')), _ler_data(request.POST.get('data_fim'))
        if not (inicio and fim):
            messages.error(request, 'Informe o primeiro e o último dia da justificativa.')
            return voltar
        if fim < inicio:
            messages.error(request, 'A data final não pode ser antes da inicial.')
            return voltar
        trechos = [(inicio, fim)]
    fechados = competencias_fechadas(*trechos)
    if fechados:
        messages.error(request, mensagem_folha_fechada(fechados))
        return voltar

    ids = [valor for valor in request.POST.getlist('funcionario') if valor.isdigit()]
    funcionarios = list(
        services.funcionarios_da_folha().filter(id__in=ids).filter(id__in=_alteraveis(request).values('id'))
    )
    if not funcionarios:
        messages.error(request, 'Selecione ao menos um colaborador.')
        return voltar

    sobrepostas = []
    with transaction.atomic():
        for funcionario in funcionarios:
            for inicio, fim in trechos:
                de, ate, _, avisos = PeriodoJustificado.sobrepor(funcionario, justificativa, inicio, fim, request.user)
                PeriodoJustificado.objects.create(
                    justificativa=justificativa, funcionario=funcionario, data_inicio=de, data_fim=ate,
                    por_dias=por_dias, lancado_por=request.user,
                )
                sobrepostas += avisos
        _tocar(justificativa, request)

    # Só os dias dos trechos mudaram (inclusive nas outras justificativas).
    fechamentos = _marcar_recalculo(
        [(funcionario.id, inicio, fim) for funcionario in funcionarios for inicio, fim in trechos]
    )
    if len(trechos) == 1 and trechos[0][0] != trechos[0][1]:
        quando = f'de {trechos[0][0]:%d/%m/%Y} a {trechos[0][1]:%d/%m/%Y}'
    else:
        quando = f'em {_descrever_trechos(trechos)}'
    messages.success(
        request,
        f'{len(funcionarios)} pessoa(s) colocada(s) em {justificativa.nome}, {quando}.'
        + _texto_sobrepostas(sobrepostas) + ' ' + _aviso_recalculo(fechamentos),
    )
    _guardar_sobrepostas(request, justificativa, sobrepostas)
    return voltar


class _Mudancas:
    """O que as ações da tabela juntam: dias a recalcular, períodos apagados e o que mudou nas outras justificativas."""

    def __init__(self):
        self.recalcular, self.removidos, self.sobrepostas = [], set(), []


def _mudar_datas(periodo, inicio, fim, usuario, mudancas):
    """
    Troca os dias de um período; se os dias novos cruzam outra justificativa
    da pessoa, esta passa por cima (`PeriodoJustificado.sobrepor`). Devolve
    (mudou, erro) e junta em `mudancas` os dias de antes e os de agora.
    """
    if not (inicio and fim):
        return False, 'informe as duas datas'
    antes = (periodo.data_inicio, periodo.data_fim)
    if (inicio, fim) == antes:
        return False, None
    if fim < inicio:
        return False, 'a data final não pode ser antes da inicial'
    fechados = competencias_fechadas(antes, (inicio, fim))
    if fechados:
        return False, mensagem_folha_fechada(fechados)
    de, ate, removidos, avisos = PeriodoJustificado.sobrepor(
        periodo.funcionario, periodo.justificativa, inicio, fim, usuario, manter=periodo,
    )
    periodo.data_inicio, periodo.data_fim = de, ate
    periodo.por_dias = False  # datas dadas na tabela: vira período (primeiro e último dia)
    periodo.lancado_por = usuario
    periodo.save()
    mudancas.recalcular += [(periodo.funcionario_id, *antes), (periodo.funcionario_id, inicio, fim)]
    mudancas.removidos.update(removidos)
    mudancas.sobrepostas += avisos
    return True, None


@login_required
@papel_required('rh', 'dp')
@require_POST
def periodos_da_justificativa_view(request, justificativa_id):
    """
    Ações da tabela, todas pelo mesmo form:
    - salvar: grava as datas digitadas em cada linha;
    - aplicar: põe as datas do rodapé nas linhas marcadas (uma das duas pode ficar
      em branco: só a outra muda -- ex.: prorrogar o fim de todos);
    - retirar: tira as linhas marcadas.
    Linhas de mês com a folha fechada ou de quem esta conta não altera ficam como estão.
    Datas que passam a cruzar outra justificativa da pessoa passam por cima dela.
    """
    justificativa = get_object_or_404(Justificativa, id=justificativa_id, excluida_em__isnull=True)
    voltar = redirect('folha:justificativa', justificativa_id=justificativa.id)
    # A lixeira do Espelho e cálculo usa o "retirar" daqui e volta para o espelho.
    proxima = request.POST.get('proxima')
    if proxima and url_has_allowed_host_and_scheme(proxima, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        voltar = redirect(proxima)
    acao = request.POST.get('acao')
    # A linha de quem foi colocado por dias soltos marca todos os períodos dela ("12,13,14").
    marcados = {valor for marcado in request.POST.getlist('periodo') for valor in marcado.split(',') if valor}
    novo_inicio = _ler_data(request.POST.get('aplicar_inicio'))
    novo_fim = _ler_data(request.POST.get('aplicar_fim'))
    if acao in ('retirar', 'aplicar') and not marcados:
        messages.error(request, 'Marque na tabela as linhas para essa ação.')
        return voltar
    if acao == 'aplicar' and not (novo_inicio or novo_fim):
        messages.error(request, 'Informe a nova data de início, de fim ou as duas para aplicar nas linhas marcadas.')
        return voltar

    periodos = list(
        justificativa.periodos.filter(funcionario__in=_alteraveis(request)).select_related('funcionario', 'justificativa')
    )
    mudancas, erros, alterados = _Mudancas(), [], 0
    por_dias_avisados = set()
    with transaction.atomic():
        for periodo in periodos:
            if periodo.id in mudancas.removidos:
                continue  # juntou-se a outra linha da mesma pessoa nesta justificativa
            if acao == 'retirar':
                if str(periodo.id) not in marcados:
                    continue
                fechados = competencias_fechadas((periodo.data_inicio, periodo.data_fim))
                if fechados:
                    erros.append(f'{periodo.funcionario.nome}: {mensagem_folha_fechada(fechados)}')
                    continue
                mudancas.recalcular.append((periodo.funcionario_id, periodo.data_inicio, periodo.data_fim))
                periodo.delete()
                mudou, erro = True, None
            elif acao == 'aplicar':
                if str(periodo.id) not in marcados:
                    continue
                if periodo.por_dias:
                    # Dias soltos não têm De/Até: aplicar viraria um período corrido sem querer.
                    if periodo.funcionario_id not in por_dias_avisados:
                        por_dias_avisados.add(periodo.funcionario_id)
                        erros.append(
                            f'{periodo.funcionario.nome}: foi colocado(a) por dias; para mudar, retire e coloque de novo.'
                        )
                    continue
                mudou, erro = _mudar_datas(
                    periodo, novo_inicio or periodo.data_inicio, novo_fim or periodo.data_fim, request.user, mudancas,
                )
            else:
                # Linha travada vem desabilitada e não é enviada: fica como está.
                if f'inicio_{periodo.id}' not in request.POST and f'fim_{periodo.id}' not in request.POST:
                    continue
                mudou, erro = _mudar_datas(
                    periodo, _ler_data(request.POST.get(f'inicio_{periodo.id}')),
                    _ler_data(request.POST.get(f'fim_{periodo.id}')), request.user, mudancas,
                )
            if erro:
                erros.append(f'{periodo.funcionario.nome}: {erro}')
            alterados += mudou
        if alterados:
            _tocar(justificativa, request)

    if alterados:
        feito = {
            'retirar': f'{alterados} linha(s) retirada(s) de {justificativa.nome}.',
            'aplicar': f'Datas aplicadas em {alterados} linha(s).',
        }.get(acao, f'{alterados} linha(s) com as datas alteradas.')
        messages.success(
            request,
            feito + _texto_sobrepostas(mudancas.sobrepostas) + ' ' + _aviso_recalculo(_marcar_recalculo(mudancas.recalcular)),
        )
    elif not erros:
        messages.info(request, 'Nenhuma data mudou.')
    if erros:
        _guardar_quadro(request, justificativa, 'Não foi possível alterar:', erros, 'erro')
        messages.error(request, f'{len(erros)} linha(s) não mudaram: veja a lista no topo da página.')
    _guardar_sobrepostas(request, justificativa, mudancas.sobrepostas)
    return voltar


@login_required
@papel_required('rh', 'dp')
@require_POST
def excluir_justificativa_view(request, justificativa_id):
    """
    A justificativa nunca se encerra: só sai da aba quando é excluída. Os dias
    em mês com a folha fechada não podem mudar, então:
    - linha toda em meses abertos (ou sem fechamento): sai, e o espelho volta a
      mostrar falta onde não houver batida;
    - linha toda em meses fechados: fica, e a justificativa só some da aba
      (`excluida_em`): o espelho daqueles dias continua mostrando o nome dela;
    - linha que vai de um mês fechado a um aberto: impede a exclusão (o RH
      reabre o fechamento ou ajusta a linha antes).
    """
    justificativa = get_object_or_404(Justificativa, id=justificativa_id, excluida_em__isnull=True)
    voltar = redirect('folha:justificativa', justificativa_id=justificativa.id)
    # Quem esta conta não altera não pode sair junto com a exclusão.
    restritos = justificativa.periodos.exclude(funcionario__in=_alteraveis(request)).count()
    if restritos:
        messages.error(request, f'{justificativa.nome} tem {restritos} linha(s) de quem você não pode alterar.')
        return voltar

    meses_fechados = set(Fechamento.objects.filter(status='fechado').values_list('competencia', flat=True))
    apagar, manter, divididos = [], [], []
    for periodo in justificativa.periodos.select_related('funcionario'):
        fechados = [mes in meses_fechados for mes in _meses(periodo.data_inicio, periodo.data_fim)]
        if all(fechados):
            manter.append(periodo)
        elif any(fechados):
            divididos.append(periodo)
        else:
            apagar.append(periodo)
    if divididos:
        nomes = ', '.join(f'{periodo.funcionario.nome} ({periodo.descricao_periodo})' for periodo in divididos)
        messages.error(
            request,
            f'{justificativa.nome} não pode ser excluída: {nomes} tem dias em mês com a folha fechada e em mês aberto. '
            'O RH precisa reabrir o fechamento antes.',
        )
        return voltar

    nome = justificativa.nome
    recalcular = [(periodo.funcionario_id, periodo.data_inicio, periodo.data_fim) for periodo in apagar]
    with transaction.atomic():
        if manter:
            PeriodoJustificado.objects.filter(id__in=[periodo.id for periodo in apagar]).delete()
            justificativa.excluida_em = timezone.now()
            _tocar(justificativa, request)
            justificativa.save(update_fields=['excluida_em'])
        else:
            justificativa.delete()  # os períodos saem junto
    texto = f'Justificativa excluída: {nome}.'
    if manter:
        texto += f' {len(manter)} linha(s) de meses com a folha fechada continuam no espelho.'
    if recalcular:
        texto += ' ' + _aviso_recalculo(_marcar_recalculo(recalcular))
    messages.success(request, texto)
    return redirect('folha:justificativas')
