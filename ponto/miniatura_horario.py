"""
Miniatura do horário: a grade segunda a domingo x Ent./Saí. de um Horario, como
a "Miniatura do horário" do Secullum. Aparece na tela Espelho e cálculo para
conferir se a pessoa está na escala certa.

Por que precisa: o nome dos horários vindos do Secullum é só o horário de
segunda. Horários que diferem na sexta ou no sábado têm o mesmo nome (o 1002
sai 16:00 na sexta, o 1035 trabalha sábado e domingo, e os dois se chamam
"07:00/11:30/12:30/15:00/15:20/17:00"), então pelo nome não dá para saber em
qual escala a pessoa está.
"""
from django.db.models import Max

from .calculos import _segundos_esperados
from .models import Horario, HorarioDia

CAMPOS_DO_DIA = ('entrada1', 'saida1', 'entrada2', 'saida2', 'entrada3', 'saida3')
ROTULOS_DOS_CAMPOS = ('Entrada 1', 'Saída 1', 'Entrada 2', 'Saída 2', 'Entrada 3', 'Saída 3')


def _hhmm(hora):
    return hora.strftime('%H:%M') if hora else ''


def miniatura(horario):
    """
    Dados de um horário para a tela (vão em JSON para o navegador). Use com
    `prefetch_related('dias')`: lê `horario.dias.all()` uma vez só.

    `segundos` de cada dia é a mesma conta do cálculo do espelho (soma dos pares
    completos), e `segundos_semana` fica None no 12x36: lá a pessoa não trabalha
    todos os dias da tabela, e sim dia sim, dia não.
    """
    por_dia = {dia.dia_semana: dia for dia in horario.dias.all()}
    dias = []
    for numero, nome in HorarioDia.DIA_SEMANA_CHOICES:
        horario_dia = por_dia.get(numero)
        dias.append({
            'sigla': nome[:3],
            'nome': nome,
            'horas': [_hhmm(getattr(horario_dia, campo, None)) for campo in CAMPOS_DO_DIA],
            'segundos': _segundos_esperados(horario_dia),
        })
    return {
        'id': horario.id,
        'numero': horario.numero,
        'titulo': str(horario),
        'eh_12x36': horario.eh_12x36,
        'considerar_feriados': horario.considerar_feriados,
        'separar_normais_noturnas': horario.separar_normais_noturnas,
        'dias': dias,
        'segundos_semana': None if horario.eh_12x36 else sum(dia['segundos'] for dia in dias),
    }


def miniaturas():
    """Todos os horários: a tela mostra o da jornada e qualquer um escolhido em "Nova jornada"."""
    return [miniatura(horario) for horario in Horario.objects.prefetch_related('dias')]


def proximo_numero():
    """Sugestão de número para um horário novo: o maior que existe + 1 (os do Secullum vão de 1001 em diante)."""
    return (Horario.objects.aggregate(maior=Max('numero'))['maior'] or 0) + 1


def nome_padrao(horario):
    """
    Nome de um horário cadastrado sem nome, no mesmo formato dos que vieram do
    Secullum: os horários do primeiro dia trabalhado ("07:00/11:30/12:30/15:00").
    Sem nenhum dia trabalhado, fica vazio.
    """
    for dia in horario.dias.order_by('dia_semana'):
        horas = [_hhmm(getattr(dia, campo)) for campo in CAMPOS_DO_DIA if getattr(dia, campo)]
        if horas:
            return '/'.join(horas)
    return ''
