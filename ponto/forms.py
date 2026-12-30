from datetime import date, timedelta

from django import forms
from django.db.models import Count
from django.forms import inlineformset_factory
from django.utils import timezone

from funcionarios.models import Funcionario, Setor

from .calculos import calcular_periodo
from .espelho_pdf import funcionarios_do_setor, funcionarios_que_batem_ponto
from .models import (
    AjustePonto, CompensacaoComExtras, Equipamento, Feriado, FuncionarioJornada, Horario, HorarioDia, MarcacaoRelogio, TrocaDeDia,
)
from .turnos import DURACAO_MAXIMA_TURNO, duracao_do_turno
from .utils import intervalo_do_dia


class EquipamentoForm(forms.ModelForm):
    senha_admin = forms.CharField(
        label='Senha de admin do equipamento',
        widget=forms.PasswordInput(render_value=False),
        required=False,
        help_text='Deixe em branco para manter a senha atual.',
    )

    class Meta:
        model = Equipamento
        # senha_admin fica fora de `fields` de propósito: se estivesse aqui, o
        # ModelForm gravaria o campo em branco no equipamento antes do save() e
        # "deixe em branco para manter" apagaria a senha. Só o save() a grava.
        fields = [
            'nome', 'ip', 'porta', 'usa_https', 'modelo', 'local', 'numero_serie',
            'ativo', 'usuario_admin',
        ]

    def clean_senha_admin(self):
        senha = self.cleaned_data.get('senha_admin')
        if not senha and not (self.instance and self.instance.pk):
            raise forms.ValidationError('Informe a senha de admin do equipamento.')
        return senha

    def save(self, commit=True):
        equipamento = super().save(commit=False)
        nova_senha = self.cleaned_data.get('senha_admin')
        if nova_senha:
            equipamento.senha_admin = nova_senha
        if commit:
            equipamento.save()
        return equipamento


class HorarioForm(forms.ModelForm):
    class Meta:
        model = Horario
        fields = ['numero', 'nome', 'eh_12x36', 'considerar_feriados', 'separar_normais_noturnas']


_TIME_WIDGET = forms.TimeInput(attrs={'type': 'time'})

_CAMPOS_HORARIO_DIA = ('entrada1', 'saida1', 'entrada2', 'saida2', 'entrada3', 'saida3')


class HorarioDiaForm(forms.ModelForm):
    def clean(self):
        cleaned_data = super().clean()
        # Entrada sem saída (ou o contrário): o cálculo ignora o par inteiro e o
        # dia sai com horas a menos, sem aviso nenhum.
        for numero in (1, 2, 3):
            entrada, saida = f'entrada{numero}', f'saida{numero}'
            if entrada in self.errors or saida in self.errors:
                continue  # hora malformada: o próprio campo já explica
            if bool(cleaned_data.get(entrada)) != bool(cleaned_data.get(saida)):
                raise forms.ValidationError(
                    f'O {numero}º par está incompleto: preencha a entrada e a saída, ou deixe as duas em branco.'
                )
        horas = [cleaned_data.get(campo) for campo in _CAMPOS_HORARIO_DIA if cleaned_data.get(campo)]
        duracao = duracao_do_turno(horas)
        # Um par com saída antes da entrada é lido como turno que atravessa a
        # meia-noite -- certo no noturno (22:00-00:00), errado num 15:20-15:00.
        if duracao > DURACAO_MAXIMA_TURNO:
            minutos = int(duracao.total_seconds() // 60)
            raise forms.ValidationError(
                f'Da primeira entrada à última saída dá {minutos // 60}h{minutos % 60:02d}. '
                'Confira se alguma saída ficou antes da entrada (ex.: 15:20 às 15:00).'
            )
        return cleaned_data


HorarioDiaFormSet = inlineformset_factory(
    Horario, HorarioDia,
    form=HorarioDiaForm,
    fields=['dia_semana', 'entrada1', 'saida1', 'entrada2', 'saida2', 'entrada3', 'saida3'],
    extra=7, max_num=7, can_delete=False,
    widgets={
        'dia_semana': forms.HiddenInput(),
        'entrada1': _TIME_WIDGET, 'saida1': _TIME_WIDGET,
        'entrada2': _TIME_WIDGET, 'saida2': _TIME_WIDGET,
        'entrada3': _TIME_WIDGET, 'saida3': _TIME_WIDGET,
    },
)

DIAS_SEMANA_INICIAIS = [{'dia_semana': dia} for dia in range(1, 8)]


class HorarioSelect(forms.Select):
    """
    Marca no HTML (`data-doze36`) quais opções são horário 12x36, pra tela
    trocar o rótulo/ajuda da data pra algo específico de ciclo (ver
    static/js/ui.js) sem precisar duplicar horário ou expor par/ímpar.

    A consulta ao banco fica em `create_option` (só roda quando o widget é
    de fato renderizado numa request) -- nunca em `__init__`, porque
    `Meta.widgets`/`widget=` instancia o widget na hora em que o módulo é
    importado, e um `__init__` que consulta o banco travaria qualquer
    comando (`migrate`, `showmigrations`...) se o banco estiver fora do ar
    nesse instante.
    """
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        valor_bruto = getattr(value, 'value', value)  # Django >=4.1 embrulha em ModelChoiceIteratorValue
        try:
            horario_id = int(valor_bruto)
        except (TypeError, ValueError):
            horario_id = None
        if horario_id is not None and Horario.objects.filter(id=horario_id, eh_12x36=True).exists():
            option['attrs']['data-doze36'] = '1'
        return option


class FuncionarioJornadaForm(forms.ModelForm):
    class Meta:
        model = FuncionarioJornada
        fields = ['data_inicio', 'horario']
        widgets = {
            'data_inicio': forms.DateInput(attrs={'type': 'date'}),
            'horario': HorarioSelect,
        }


class JornadaOpcionalForm(forms.Form):
    """
    Igual ao FuncionarioJornadaForm, mas sem exigir horário nem data de início
    -- usado no pré-cadastro do funcionário, onde ainda não se sabe a jornada
    dele (a data de admissão do próprio pré-cadastro é usada como data_inicio
    quando um horário é escolhido).
    """
    horario = forms.ModelChoiceField(queryset=Horario.objects.all(), required=False, label='Horário', widget=HorarioSelect)


class AjustarMarcacaoForm(forms.ModelForm):
    """
    Lançamento do RH. A data é a data REAL da batida, livre: vem preenchida pela
    view (dia da batida original na correção, dia da linha do espelho na batida
    que faltou) e o RH troca quando precisa -- ex.: saída depois da meia-noite.
    """
    class Meta:
        model = AjustePonto
        fields = ['data', 'tipo_evento', 'horario_ajustado', 'motivo']
        widgets = {
            'data': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
            'horario_ajustado': forms.TimeInput(attrs={'type': 'time'}),
        }
        help_texts = {
            'data': 'Data em que a batida realmente aconteceu. Para uma saída depois da meia-noite, use o dia seguinte.',
        }


class MarcacaoOriginalChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        # Com data: a lista tem batidas de três dias (ver SolicitarAjusteForm).
        return f'{timezone.localtime(obj.momento):%d/%m %H:%M} ({obj.get_tipo_evento_display()})'


class SolicitarAjusteForm(forms.ModelForm):
    """
    Pedido de correção feito pelo próprio colaborador -- vira um AjustePonto
    com status='pendente', que o gestor da equipe analisa primeiro; só passa a
    valer pro cálculo depois que o RH confirmar (ver `aprovar_ajuste_view`).

    `marcacao_original` só oferece as batidas do próprio funcionário do dia
    anterior ao dia seguinte à data informada (nunca um dropdown livre) --
    restrição de segurança (não vaza batida de outro funcionário) e de
    corretude: sem isso, corrigir uma batida existente sem referenciá-la faria
    o motor de cálculo contar as duas (a errada e a corrigida) em vez de uma
    substituir a outra. Os dias vizinhos entram por causa do turno noturno: a
    saída das 06:03 é do dia seguinte ao turno, e uma volta às 23:58 corrigida
    para 00:05 tem a data (real) do dia seguinte ao da batida original.
    """
    class Meta:
        model = AjustePonto
        fields = ['data', 'tipo_evento', 'horario_ajustado', 'marcacao_original', 'motivo']
        field_classes = {'marcacao_original': MarcacaoOriginalChoiceField}
        widgets = {
            'data': forms.DateInput(attrs={'type': 'date'}),
            'horario_ajustado': forms.TimeInput(attrs={'type': 'time'}),
        }
        labels = {'marcacao_original': 'Corrigindo uma batida existente?'}
        help_texts = {
            'data': 'Informe a data em que a batida realmente aconteceu. Para uma saída depois da meia-noite, use o dia seguinte.',
        }

    def __init__(self, *args, funcionario, **kwargs):
        super().__init__(*args, **kwargs)
        self.funcionario = funcionario
        self.fields['marcacao_original'].empty_label = 'Nenhuma -- foi uma batida que faltou'
        self.fields['marcacao_original'].queryset = MarcacaoRelogio.objects.none()

        data_inicial = self.data.get('data') or self.initial.get('data')
        if isinstance(data_inicial, str):
            try:
                data_inicial = date.fromisoformat(data_inicial)
            except ValueError:
                data_inicial = None
        if data_inicial:
            # Range de datetime (não `momento__date=`) -- ver ponto/utils.py:
            # esse lookup depende de tabela de timezone do MySQL que pode não
            # estar carregada no servidor.
            inicio = intervalo_do_dia(data_inicial - timedelta(days=1))[0]
            fim = intervalo_do_dia(data_inicial + timedelta(days=1))[1]
            self.fields['marcacao_original'].queryset = MarcacaoRelogio.objects.filter(
                funcionario=funcionario, momento__gte=inicio, momento__lt=fim,
            ).order_by('momento')

    def clean(self):
        cleaned_data = super().clean()
        data = cleaned_data.get('data')
        tipo_evento = cleaned_data.get('tipo_evento')

        # Não precisa checar aqui se `marcacao_original` é perto de `data`: a
        # queryset do campo já é escopada pelo `data` submetido (ver __init__),
        # então uma batida mais longe já cai como "opção inválida" antes de
        # chegar aqui.
        if data and tipo_evento and AjustePonto.objects.filter(
            funcionario=self.funcionario, data=data, tipo_evento=tipo_evento, status__in=AjustePonto.STATUS_EM_ANALISE,
        ).exists():
            raise forms.ValidationError(
                'Já existe uma solicitação pendente pra esse dia e tipo de evento. '
                'Aguarde a resposta da primeira antes de enviar outra.'
            )
        if data and tipo_evento:
            # Import aqui: `edicao_espelho` importa este módulo.
            from .edicao_espelho import bloqueio_de_mes_fechado, dia_do_espelho

            original = cleaned_data.get('marcacao_original')
            bloqueio = bloqueio_de_mes_fechado(dia_do_espelho(
                self.funcionario, data, tipo_evento, marcacao_id=original.id if original else None,
            ))
            if bloqueio:
                raise forms.ValidationError(bloqueio)

        return cleaned_data


class TrocaDeDiaForm(forms.ModelForm):
    """
    Falta combinada com o gestor, a ser paga pelas horas de outro dia do mesmo
    mês. Só dia de trabalho (com horário previsto) pode ser o da falta, e um dia
    só tem uma troca. `funcionario` vem da view.
    """

    class Meta:
        model = TrocaDeDia
        fields = ['data_falta', 'data_compensacao', 'motivo']
        labels = {'data_falta': 'Dia da falta', 'data_compensacao': 'Compensa em', 'motivo': 'Combinado (opcional)'}
        widgets = {
            'data_falta': forms.DateInput(attrs={'type': 'date'}),
            'data_compensacao': forms.DateInput(attrs={'type': 'date'}),
        }

    def __init__(self, *args, funcionario=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.funcionario = funcionario

    def clean(self):
        cleaned_data = super().clean()
        data_falta = cleaned_data.get('data_falta')
        data_compensacao = cleaned_data.get('data_compensacao')
        if data_falta is None or self.funcionario is None:
            return cleaned_data
        if data_compensacao and (data_falta.year, data_falta.month) != (data_compensacao.year, data_compensacao.month):
            # `TrocaDeDia.clean` recusa com a mensagem certa; as outras checagens
            # (como "reabra o fechamento") só confundiriam.
            return cleaned_data
        if TrocaDeDia.objects.filter(funcionario=self.funcionario, data_falta=data_falta).exists():
            raise forms.ValidationError(
                f'Já existe uma compensação combinada para {data_falta:%d/%m/%Y}. Exclua a anterior para lançar outra.'
            )
        if CompensacaoComExtras.objects.filter(funcionario=self.funcionario, data_falta=data_falta).exists():
            raise forms.ValidationError(
                f'{data_falta:%d/%m/%Y} já foi compensado com horas extras. O RH precisa excluir essa compensação antes.'
            )
        bloqueio = TrocaDeDia(data_falta=data_falta, data_compensacao=data_compensacao).bloqueio_por_fechamento()
        if bloqueio:
            raise forms.ValidationError(bloqueio)
        dia = calcular_periodo(self.funcionario, data_falta, data_falta)['dias'][0]
        if not dia['segundos_esperados']:
            raise forms.ValidationError(
                f'{data_falta:%d/%m/%Y} não é dia de trabalho de {self.funcionario.nome} '
                '(folga, feriado, férias, atestado, justificativa ou sem jornada): não há horas faltando para compensar.'
            )
        return cleaned_data


class RejeitarAjusteForm(forms.Form):
    observacao_rh = forms.CharField(widget=forms.Textarea, required=True, label='Motivo da rejeição')


class FeriadoForm(forms.ModelForm):
    class Meta:
        model = Feriado
        fields = ['data', 'descricao']
        widgets = {'data': forms.DateInput(attrs={'type': 'date'})}


# Setor grande em período longo passaria do tempo que o proxy de produção
# espera por uma resposta (~60 s). Medido em out/2026: 40 pessoas x 30 dias
# = 20 s (cálculo + PDF); 2500 pessoas-dia fica perto de 40 s.
LIMITE_PESSOAS_DIA_ESPELHO = 2500

# Período máximo do espelho (tela e PDF), decisão de 13/11/2026: 5 anos cobre
# de uma vez o prazo de um processo trabalhista. Sem limite, um endereço com
# séculos de período prendia o servidor por horas (medido: 10 anos = 11 s só de
# cálculo, para uma pessoa).
ANOS_MAXIMOS_ESPELHO = 5
MENSAGEM_PERIODO_LONGO = (
    f'Escolha um período de até {ANOS_MAXIMOS_ESPELHO} anos. Para um período maior, gere um espelho de cada vez.'
)


def periodo_longo_demais(inicio, fim):
    """Mais que `ANOS_MAXIMOS_ESPELHO` anos de calendário entre as duas datas (29/02 vira 28/02)."""
    if fim.year - ANOS_MAXIMOS_ESPELHO < 1:
        return False  # data final antes do ano 6: o período não chega a 5 anos (o ano 0 não existe)
    try:
        limite = fim.replace(year=fim.year - ANOS_MAXIMOS_ESPELHO)
    except ValueError:
        limite = fim.replace(year=fim.year - ANOS_MAXIMOS_ESPELHO, day=28)
    return inicio < limite


class ExportarEspelhoForm(forms.Form):
    """
    Filtro da tela Espelho e cálculo: um funcionário ou o setor inteiro. Na
    tela, o setor aparece um dia por vez (para ajustar as batidas de todos);
    no PDF, uma página por pessoa. Os nomes dos campos são os mesmos
    parâmetros da URL da tela.
    """
    FILTRO_CHOICES = [('funcionario', 'Um funcionário'), ('setor', 'Setor inteiro')]

    data_inicio = forms.DateField(label='De', widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    data_fim = forms.DateField(label='Até', widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    filtro = forms.ChoiceField(label='Espelho de', choices=FILTRO_CHOICES, widget=forms.RadioSelect, initial='funcionario')
    setor = forms.ModelChoiceField(label='Setor', queryset=Setor.objects.order_by('nome'), required=False)
    # Todos, inclusive inativos: o espelho de quem saiu ainda é pedido (ex.: na rescisão).
    funcionario = forms.ModelChoiceField(
        label='Funcionário', queryset=Funcionario.objects.order_by('nome'), required=False,
    )

    def __init__(self, *args, usuario=None, **kwargs):
        # A tela também tem o formulário de jornada, com outro campo `data_inicio`: ids próprios evitam repetir.
        kwargs.setdefault('auto_id', 'espelho_%s')
        super().__init__(*args, **kwargs)
        # O gestor só escolhe (e só exporta) a equipe e os setores dele.
        if usuario is not None and not usuario.eh_dp_ou_rh():
            self.fields['funcionario'].queryset = usuario.equipe().order_by('nome')
            self.fields['setor'].queryset = usuario.setores_da_equipe().order_by('nome')
        # Quantos entram no espelho de cada setor, ao lado do nome.
        por_setor = dict(
            funcionarios_que_batem_ponto().order_by().values_list('setor').annotate(total=Count('id'))
        )
        self.fields['setor'].label_from_instance = lambda setor: f'{setor.nome} ({por_setor.get(setor.id, 0)})'

    def clean(self):
        dados = super().clean()
        inicio, fim = dados.get('data_inicio'), dados.get('data_fim')
        if inicio and fim and fim < inicio:
            self.add_error('data_fim', 'A data final não pode ser antes da inicial.')
            return dados
        if inicio and fim and periodo_longo_demais(inicio, fim):
            self.add_error(None, MENSAGEM_PERIODO_LONGO)
            return dados

        if dados.get('filtro') == 'funcionario':
            if dados.get('funcionario') is None:
                self.add_error('funcionario', 'Escolha o funcionário.')
            else:
                dados['funcionarios'] = [dados['funcionario']]
            return dados

        setor = dados.get('setor')
        if setor is None:
            self.add_error('setor', 'Escolha o setor.')
            return dados
        pessoas = list(funcionarios_do_setor(setor))
        if not pessoas:
            self.add_error('setor', 'Nenhum funcionário ativo que bate ponto neste setor.')
        elif inicio and fim and len(pessoas) * ((fim - inicio).days + 1) > LIMITE_PESSOAS_DIA_ESPELHO:
            dias = LIMITE_PESSOAS_DIA_ESPELHO // len(pessoas)
            self.add_error(
                None,
                f'Período longo demais para o setor inteiro ({len(pessoas)} pessoas): para este setor, '
                f'escolha até {dias} dias, ou exporte por funcionário.',
            )
        dados['funcionarios'] = pessoas
        return dados
