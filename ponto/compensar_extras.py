"""
"Compensar com extras" -- TEMPORÁRIO (pedido do usuário em 30/12/2026, por causa
das folgas de fim de ano): o DP/RH direciona horas extras do mês para cobrir um
ou mais Dias Falta do mesmo mês. A regra geral não mudou: sem lançamento, hora
extra não cobre Dia Falta.

O efeito no espelho e na folha está em `calculos._aplicar_compensacoes_com_extras`;
aqui ficam o formulário do espelho e as duas views.

Para encerrar: `COMPENSAR_COM_EXTRAS=False` no .env. O botão some e nada novo é
lançado, mas o que já foi lançado continua valendo -- apagar o model ou o trecho
do cálculo faria os espelhos antigos voltarem a mostrar Dia Falta, diferente da
folha que foi paga.
"""
from collections import defaultdict
from datetime import date, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from folha import aprovacao
from folha.colunas import ValorInvalido, horas_texto, ler_horas
from folha.models import competencias_fechadas
from folha.services import periodo_da_competencia, recalcular_ao_abrir
from funcionarios.decorators import papel_required
from funcionarios.models import Funcionario, MENSAGEM_ALTERACAO_RESTRITA
from funcionarios.utils import MESES

from .calculos import calcular_periodo, pode_compensar_com_extras
from .models import CompensacaoComExtras

PREFIXO_CAMPO = 'horas_'


def _chave_digitados(funcionario):
    return f'compensar_extras_digitado_{funcionario.id}'


def _mes_calculado(funcionario, competencia):
    """
    ((extras a 50%, extras a 100%) do mês ainda livres, em minutos; {data: minutos
    que faltaram} dos Dias Falta). Livres = depois de abater atrasos e o que já foi direcionado. Vai só
    até ontem: hoje e os dias que ainda não chegaram contariam como falta.
    """
    inicio, fim = periodo_da_competencia(competencia)
    fim = min(fim, timezone.localdate() - timedelta(days=1))
    if fim < inicio:
        return (0, 0), {}
    resultado = calcular_periodo(funcionario, inicio, fim)
    totais = resultado['totais']
    faltas = {
        dia['data']: -dia['saldo_segundos'] // 60 for dia in resultado['dias'] if pode_compensar_com_extras(dia)
    }
    return (totais['extra_50_segundos'] // 60, totais['extra_100_segundos'] // 60), faltas


def contexto_do_espelho(request, funcionario, resultado, meses_fechados):
    """O que `ponto/_compensar_com_extras.html` mostra: os lançamentos do período e os Dias Falta a compensar."""
    pode_lancar = settings.COMPENSAR_COM_EXTRAS and request.user.usuario.eh_dp_ou_rh()
    meses, digitados = [], {}
    if pode_lancar:
        # Depois de um erro, os campos voltam com o que foi digitado.
        digitados = request.session.pop(_chave_digitados(funcionario), {})
        faltas_por_mes = defaultdict(list)
        for dia in resultado['dias']:
            competencia = dia['data'].replace(day=1)
            if pode_compensar_com_extras(dia) and competencia not in meses_fechados:
                campo = f"{PREFIXO_CAMPO}{dia['data'].isoformat()}"
                minutos = -dia['saldo_segundos'] // 60
                faltas_por_mes[competencia].append({
                    'data': dia['data'], 'campo': campo, 'valor': digitados.get(campo, ''),
                    'minutos': minutos, 'falta': horas_texto(minutos),
                })
        for competencia, faltas in faltas_por_mes.items():
            (extra_50, extra_100), _ = _mes_calculado(funcionario, competencia)
            meses.append({
                'rotulo': f'{MESES[competencia.month - 1]}/{competencia.year}', 'faltas': faltas,
                'extra_50': extra_50, 'extra_100': extra_100, 'tem_saldo': extra_50 + extra_100 > 0,
                'extra_50_texto': horas_texto(extra_50) or '0:00', 'extra_100_texto': horas_texto(extra_100) or '0:00',
                'total_texto': horas_texto(extra_50 + extra_100) or '0:00',
            })
    return {
        'ligado': settings.COMPENSAR_COM_EXTRAS,
        'lancadas': [
            {**item, 'mes_fechado': item['compensacao'].data_falta.replace(day=1) in meses_fechados}
            for item in resultado['totais']['compensacoes_com_extras']
        ],
        'pode_lancar': pode_lancar,
        'pode_excluir': request.user.usuario.eh_dp_ou_rh(),
        'meses': meses,
        'aberto': bool(digitados),
    }


def _voltar(request, funcionario):
    proxima = request.POST.get('proxima')
    if proxima and url_has_allowed_host_and_scheme(
        proxima, allowed_hosts={request.get_host()}, require_https=request.is_secure(),
    ):
        return redirect(proxima)
    return redirect(f"{reverse('ponto:listar_calculo')}?funcionario={funcionario.id}")


def _ler_pedido(dados):
    """({data: minutos}, erros) dos campos `horas_AAAA-MM-DD`; em branco ou zero = não compensar o dia."""
    pedido, erros = {}, []
    for campo, texto in dados.items():
        if not campo.startswith(PREFIXO_CAMPO):
            continue
        try:
            data = date.fromisoformat(campo[len(PREFIXO_CAMPO):])
        except ValueError:
            continue
        try:
            minutos = ler_horas(texto)
        except ValorInvalido as erro:
            erros.append(f'{data:%d/%m}: {erro}')
            continue
        if minutos:
            pedido[data] = minutos
    return pedido, erros


def _erros_do_pedido(funcionario, pedido):
    fechados = list(competencias_fechadas(*((data, data) for data in pedido)))
    if fechados:
        meses = ' e '.join(f.competencia_extenso for f in fechados)
        return [f'A folha de {meses} já foi fechada. Reabra o fechamento antes de compensar.']
    erros = []
    por_mes = defaultdict(dict)
    for data, minutos in sorted(pedido.items()):
        por_mes[data.replace(day=1)][data] = minutos
    for competencia, dias in por_mes.items():
        extras, faltas = _mes_calculado(funcionario, competencia)
        saldo = sum(extras)
        for data, minutos in dias.items():
            if data not in faltas:
                erros.append(f'{data:%d/%m/%Y} não é Dia falta (ou já foi compensado).')
            elif minutos > faltas[data]:
                erros.append(
                    f'{data:%d/%m}: faltaram {horas_texto(faltas[data])}, não dá para direcionar {horas_texto(minutos)}.'
                )
        total = sum(dias.values())
        if total > saldo:
            erros.append(
                f'{MESES[competencia.month - 1]}/{competencia.year}: foram direcionadas {horas_texto(total)}, mas só há '
                f"{horas_texto(saldo) or '00:00'} de extras disponíveis."
            )
    return erros


@login_required
@papel_required('rh', 'dp', 'gestor')  # o gestor com acesso de RH passa; o comum é barrado abaixo
@require_POST
def lancar_compensacao_extras_view(request, funcionario_id):
    """Vários dias de uma vez: ou todos entram, ou nenhum."""
    usuario = request.user.usuario
    funcionario = get_object_or_404(usuario.funcionarios_que_opera(), id=funcionario_id)
    if not usuario.eh_dp_ou_rh() or not usuario.pode_alterar_ponto_e_folha_de(funcionario):
        messages.error(request, MENSAGEM_ALTERACAO_RESTRITA)
        return _voltar(request, funcionario)
    if not settings.COMPENSAR_COM_EXTRAS:
        messages.error(request, 'A compensação de faltas com horas extras está desativada.')
        return _voltar(request, funcionario)

    pedido, erros = _ler_pedido(request.POST)
    if not pedido and not erros:
        erros = ['Informe as horas em pelo menos um dia.']
    with transaction.atomic():
        # Dois envios ao mesmo tempo não podem gastar o mesmo saldo.
        Funcionario.objects.select_for_update().get(id=funcionario.id)
        erros = erros or _erros_do_pedido(funcionario, pedido)
        if not erros:
            for data, minutos in pedido.items():
                # Pode ter sobrado um lançamento sem efeito (o dia deixou de ser falta e voltou a ser).
                CompensacaoComExtras.objects.update_or_create(
                    funcionario=funcionario, data_falta=data,
                    defaults={'minutos': minutos, 'lancado_por': request.user},
                )
                recalcular_ao_abrir(funcionario, data, data)
            # O gestor podia ter pedido "Compensar em outro dia" para o mesmo dia.
            aprovacao.superar(funcionario, [f'troca:{data:%Y-%m-%d}' for data in pedido], request.user)
    if erros:
        request.session[_chave_digitados(funcionario)] = {
            campo: valor[:10] for campo, valor in request.POST.items() if campo.startswith(PREFIXO_CAMPO) and valor
        }
        messages.error(request, 'Nada foi compensado. ' + ' '.join(erros))
        return _voltar(request, funcionario)

    dias = ', '.join(f'{data:%d/%m} ({horas_texto(minutos)})' for data, minutos in sorted(pedido.items()))
    messages.success(request, f'Faltas de {funcionario.nome} compensadas com horas extras: {dias}.')
    return _voltar(request, funcionario)


@login_required
@papel_required('rh', 'dp', 'gestor')
@require_POST
def excluir_compensacao_extras_view(request, compensacao_id):
    usuario = request.user.usuario
    compensacao = get_object_or_404(
        CompensacaoComExtras, id=compensacao_id, funcionario__in=usuario.funcionarios_que_opera(),
    )
    funcionario, data = compensacao.funcionario, compensacao.data_falta
    if not usuario.eh_dp_ou_rh() or not usuario.pode_alterar_ponto_e_folha_de(funcionario):
        messages.error(request, MENSAGEM_ALTERACAO_RESTRITA)
    elif competencias_fechadas((data, data)).exists():
        messages.error(request, 'A folha deste mês já foi fechada. Reabra o fechamento antes de excluir a compensação.')
    else:
        compensacao.delete()
        recalcular_ao_abrir(funcionario, data, data)
        messages.success(
            request, f'Compensação de {data:%d/%m/%Y} excluída: o dia volta ao cálculo normal e as horas voltam a ser extras.',
        )
    return _voltar(request, funcionario)
