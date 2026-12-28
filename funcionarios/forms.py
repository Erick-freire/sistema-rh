import unicodedata

from django import forms
from .models import (
    Atestado, Funcionario, Documento, SolicitacaoFerias, AvisoFerias, TipoDocumento, TermoComodato, ItemComodato,
    ItemCatalogoComodato, FichaEPI, ItemEPI, ItemCatalogoEPI, OcorrenciaEPI, SolicitacaoTrocaEPI, Setor,
)
from django.db.models import Q as models_Q
from django.forms import BaseInlineFormSet, inlineformset_factory

from .arquivos import ACCEPT_DOCUMENTO, ACCEPT_IMAGEM, EXTENSOES_IMAGEM, validar_upload


class MeuPerfilForm(forms.ModelForm):
    CAMPOS_OBRIGATORIOS = [c for c in Funcionario.CAMPOS_PESSOAIS_OBRIGATORIOS if c != 'cpf']

    # Escolha obrigatória (Sim/Não), e não uma caixinha: o "não" também precisa
    # ser uma resposta dada, não a ausência de marcação.
    usa_vale_transporte = forms.TypedChoiceField(
        label='Vale-transporte',
        choices=[(True, 'Sim, vou usar o vale-transporte'), (False, 'Não vou usar')],
        coerce=lambda valor: valor == 'True',
        widget=forms.RadioSelect,
        error_messages={'required': 'Informe se você vai usar o vale-transporte.'},
    )

    class Meta:
        model = Funcionario
        fields = [
            'telefone', 'endereco', 'pis',
            'sexo', 'estado_civil', 'tem_filho_menor_idade',
            'email', 'banco', 'agencia', 'numero_conta', 'usa_vale_transporte',
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for campo in self.CAMPOS_OBRIGATORIOS:
            self.fields[campo].required = True
        # O PIS é informado uma vez, ao completar o cadastro, e depois trava: é
        # por ele que o relógio ADM identifica a pessoa. Quem corrige é o RH.
        # `disabled` faz o Django descartar o que vier no POST e reusar o valor
        # do banco. Decidido aqui, e não consultando `instance.pis` depois: a
        # validação já grava no `instance` o PIS digitado, mesmo sem salvar.
        self.pis_travado = bool(self.instance.pis)
        if self.pis_travado:
            self.fields['pis'].disabled = True

    def clean_pis(self):
        if self.pis_travado:
            return self.instance.pis
        pis = ''.join(filter(str.isdigit, self.cleaned_data.get('pis') or ''))
        if len(pis) != 11:
            raise forms.ValidationError('PIS deve ter 11 dígitos.')
        if Funcionario.objects.filter(pis=pis).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError('Já existe um funcionário cadastrado com este PIS.')
        return pis

class FotoPerfilForm(forms.ModelForm):
    class Meta:
        model = Funcionario
        fields = ['foto']
        # Campo simples: o padrão (ClearableFileInput) escreve "Atualmente:"
        # com um link para /media/, que não serve mais arquivo -- a foto sai
        # pela view `foto_funcionario`.
        widgets = {'foto': forms.FileInput}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['foto'].widget.attrs['accept'] = ACCEPT_IMAGEM

    def clean_foto(self):
        return validar_upload(self.cleaned_data.get('foto'), EXTENSOES_IMAGEM)

class EnviarDocumentoForm(forms.ModelForm):
    class Meta:
        model = Documento
        fields = ['tipo_documento', 'arquivo']

    def clean_arquivo(self):
        return validar_upload(self.cleaned_data.get('arquivo'))

    def __init__(self, *args, funcionario=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['arquivo'].widget.attrs['accept'] = ACCEPT_DOCUMENTO
        if funcionario is not None:
            # O atestado tem tela própria no Meu Perfil (com a data a que se refere).
            queryset = self.fields['tipo_documento'].queryset.exclude(nome__in=['PIS', TipoDocumento.NOME_ATESTADO])
            if funcionario.status not in ('aguardando_assinatura', 'em_validacao'):
                queryset = queryset.exclude(eh_contrato=True)
            ids_aplicaveis = [tipo.id for tipo in queryset if tipo.aplica_a(funcionario)]
            self.fields['tipo_documento'].queryset = queryset.filter(id__in=ids_aplicaveis)


class EnviarAtestadoForm(forms.ModelForm):
    """Atestado enviado pelo colaborador no Meu Perfil: o arquivo e o dia a que ele se refere."""

    data_referencia = forms.DateField(
        label='Dia a que o atestado se refere',
        widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
        input_formats=['%Y-%m-%d'],
        error_messages={'required': 'Informe o dia a que o atestado se refere.'},
    )

    class Meta:
        model = Documento
        fields = ['data_referencia', 'arquivo']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['arquivo'].widget.attrs['accept'] = ACCEPT_DOCUMENTO
        self.fields['arquivo'].error_messages['required'] = 'Escolha o arquivo do atestado.'

    def clean_arquivo(self):
        return validar_upload(self.cleaned_data.get('arquivo'))


class RejeitarDocumentoForm(forms.Form):
    motivo = forms.CharField(widget=forms.Textarea, required=True, label='Motivo da rejeição')

class DadosCadastraisForm(forms.ModelForm):
    data_admissao = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
        input_formats=['%Y-%m-%d'],
    )

    class Meta:
        model = Funcionario
        fields = ['matricula', 'codigo_empresa', 'cargo', 'setor', 'data_admissao', 'salario', 'aprendiz']
        widgets = {
            # Texto livre com sugestões: o <datalist> é renderizado no template a partir de `cargos_existentes`.
            'cargo': forms.TextInput(attrs={'list': 'cargos-existentes', 'autocomplete': 'off'}),
            'salario': forms.NumberInput(attrs={'step': '0.01', 'min': '0'}),
        }

    @property
    def cargos_existentes(self):
        return Funcionario.objects.exclude(cargo='').order_by('cargo').values_list('cargo', flat=True).distinct()

    def clean_cargo(self):
        # Reaproveita a grafia de um cargo já cadastrado ("operador" vira "Operador"),
        # para não abrir um cargo duplicado só por maiúscula/minúscula.
        cargo = ' '.join(self.cleaned_data['cargo'].split())
        # Mas o cargo que a pessoa já tem, digitado com outra grafia, é correção
        # ("AUXILIAR DE PRODUCAO" -> "Auxiliar de Produção") e vale como está:
        # a busca abaixo acharia o próprio cadastro e desfaria a correção.
        if _sem_acento_nem_caixa(cargo) == _sem_acento_nem_caixa(self.instance.cargo):
            return cargo
        # O `iexact` do MySQL (utf8mb4_unicode_ci) também ignora acento.
        existente = Funcionario.objects.filter(cargo__iexact=cargo).values_list('cargo', flat=True).first()
        return existente or cargo


def _sem_acento_nem_caixa(texto):
    sem_acento = unicodedata.normalize('NFKD', texto or '').encode('ascii', 'ignore').decode()
    return ' '.join(sem_acento.casefold().split())


class AtestadoEnviadoField(forms.ModelChoiceField):
    def label_from_instance(self, documento):
        return documento.rotulo_atestado


def _minutos_abonados(texto):
    """'02:30' -> 150; `ValidationError` se não for HH:MM ou passar de 24:00."""
    partes = texto.split(':')
    if len(partes) != 2 or not all(parte.isdigit() for parte in partes) or int(partes[1]) > 59:
        raise forms.ValidationError('Informe as horas abonadas como HH:MM, por exemplo 02:00.')
    minutos = int(partes[0]) * 60 + int(partes[1])
    if minutos > 24 * 60:
        raise forms.ValidationError('As horas abonadas não podem passar de 24:00.')
    return minutos


class AbonoHorasForm(forms.Form):
    """
    "Abonar horas" do Espelho e cálculo: num dia, as horas de falta abonadas por um
    motivo que não é atestado. Vira um `Atestado` com `abono_de_horas`.
    """
    data = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date'}),
        error_messages={'required': 'Informe o dia.', 'invalid': 'Informe um dia válido.'},
    )
    horas = forms.CharField(
        max_length=5, widget=forms.TextInput(attrs={'placeholder': 'HH:MM', 'inputmode': 'numeric'}),
        error_messages={'required': 'Informe as horas a abonar.'},
    )
    motivo = forms.CharField(
        max_length=200, widget=forms.TextInput(attrs={'placeholder': 'Ex.: reunião na escola do filho'}),
        error_messages={'required': 'Informe o motivo do abono.'},
    )

    def clean_horas(self):
        minutos = _minutos_abonados(self.cleaned_data['horas'])
        if not minutos:
            raise forms.ValidationError('As horas a abonar precisam ser maiores que 00:00.')
        return minutos


class AtestadoForm(forms.ModelForm):
    """
    Só o atestado, os dias (pedido do usuário em 09/12/2026) e o arquivo do
    documento, obrigatório desde 28/12/2026. As outras
    justificativas (curso, férias, afastamento...) são lançadas na aba
    Justificativas do fechamento, e o espelho mostra o nome de cada uma nos
    dias: aqui elas viravam "Atestado".

    `horas_abonadas` ("HH:MM", opcional) é o atestado de comparecimento: só essas
    horas do dia ficam abonadas e o resto da jornada continua valendo. Em branco,
    o dia inteiro. Fica em `Atestado.minutos_abonados`.
    """

    horas_abonadas = forms.CharField(
        required=False, max_length=5,
        widget=forms.TextInput(attrs={'placeholder': 'HH:MM (em branco = dia inteiro)', 'inputmode': 'numeric'}),
    )

    # Em vez de anexar de novo: o atestado que o colaborador enviou e o RH já validou.
    documento = AtestadoEnviadoField(
        queryset=Documento.objects.none(), required=False, empty_label='Anexar outro arquivo',
        widget=forms.Select(attrs={'data-atestado-enviado': ''}),
        error_messages={'invalid_choice': 'O atestado escolhido não está validado pelo RH ou é de outra pessoa.'},
    )

    class Meta:
        model = Atestado
        fields = ['data_inicio', 'data_fim', 'arquivo']
        widgets = {
            'data_inicio': forms.DateInput(attrs={'type': 'date'}),
            'data_fim': forms.DateInput(attrs={'type': 'date'}),
            'arquivo': forms.FileInput(attrs={'accept': ACCEPT_DOCUMENTO}),
        }

    def __init__(self, *args, funcionario=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['arquivo'].widget.attrs['required'] = True
        if funcionario is not None:
            self.fields['documento'].queryset = Documento.atestados_validados([funcionario])

    def clean_arquivo(self):
        return validar_upload(self.cleaned_data.get('arquivo'))

    def clean_horas_abonadas(self):
        texto = (self.cleaned_data.get('horas_abonadas') or '').strip()
        if not texto:
            return None
        # 00:00 = nada abonado em horas; vale como o dia inteiro, igual a em branco
        return _minutos_abonados(texto) or None

    def clean(self):
        cleaned_data = super().clean()
        data_inicio = cleaned_data.get('data_inicio')
        data_fim = cleaned_data.get('data_fim')
        if not cleaned_data.get('arquivo') and not {'arquivo', 'documento'} & set(self.errors):
            if cleaned_data.get('documento'):
                cleaned_data['arquivo'] = cleaned_data['documento'].arquivo.name
            else:
                self.add_error('arquivo', 'Anexe o arquivo do atestado.')
        if data_inicio and data_fim and data_fim < data_inicio:
            raise forms.ValidationError('A data final não pode ser antes da data inicial.')
        if cleaned_data.get('horas_abonadas') and data_inicio and data_fim and data_inicio != data_fim:
            raise forms.ValidationError('As horas abonadas valem para um dia só: use a mesma data em De e Até.')
        return cleaned_data

    def save(self, commit=True):
        atestado = super().save(commit=False)
        atestado.minutos_abonados = self.cleaned_data.get('horas_abonadas')
        if commit:
            atestado.save()
        return atestado


class FuncionarioForm(forms.ModelForm):
    class Meta:
        model = Funcionario
        fields = [
            'nome', 'matricula', 'cargo', 'setor', 'status', 'cpf', 'telefone', 'endereco', 'foto',
            'sexo', 'estado_civil', 'tem_filho_menor_idade',
            'email', 'banco', 'agencia', 'numero_conta',
        ]

class PreCadastroFuncionarioForm(forms.ModelForm):
    class Meta:
        model = Funcionario
        fields = ['nome', 'cpf', 'cargo', 'setor', 'data_admissao', 'aprendiz']
        widgets = {
            'data_admissao': forms.DateInput(attrs={'type': 'date'}),
        }

    def clean_cpf(self):
        cpf = ''.join(filter(str.isdigit, self.cleaned_data['cpf']))
        if len(cpf) != 11:
            raise forms.ValidationError('CPF deve ter 11 dígitos.')
        if Funcionario.objects.filter(cpf=cpf).exists():
            raise forms.ValidationError('Já existe um funcionário cadastrado com este CPF.')
        return cpf

class SolicitarFeriasForm(forms.ModelForm):
    """
    O colaborador marca o primeiro e o último dia das férias; a quantidade de dias
    (`dias_solicitados`) é calculada daí -- as duas datas são inclusivas, então
    de 10/02 a 11/02 são 2 dias, e o espelho/`data_fim` do model batem com o que
    ele escolheu.
    """
    MAXIMO_DIAS = 30

    data_solicitada = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
        input_formats=['%Y-%m-%d'],
        label='Início das férias',
    )
    data_fim = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
        input_formats=['%Y-%m-%d'],
        label='Fim das férias',
        help_text='Último dia de férias.',
    )

    class Meta:
        model = SolicitacaoFerias
        fields = ['data_solicitada']

    def __init__(self, *args, funcionario=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.funcionario = funcionario

    def clean_data_solicitada(self):
        from datetime import timedelta
        from django.utils import timezone
        data = self.cleaned_data['data_solicitada']
        minimo = timezone.now().date() + timedelta(days=30)
        if data < minimo:
            raise forms.ValidationError(
                'A data de início das férias deve ser pelo menos 30 dias após hoje.'
            )
        return data

    def _validar_contra_o_que_ja_existe(self, inicio, fim, dias):
        """Saldo e sobreposição com outros pedidos em análise ou férias confirmadas."""
        disponiveis = self.funcionario.dias_ferias_disponiveis_para_solicitar()
        if dias > disponiveis:
            self.add_error('data_fim', (
                f'O período tem {dias} dias, mas você só tem {disponiveis} '
                f'{"dia disponível" if disponiveis == 1 else "dias disponíveis"} para solicitar.'
            ))
            return False
        outros = self.funcionario.solicitacoes_ferias.filter(
            status__in=[*SolicitacaoFerias.STATUS_EM_ANALISE, 'aprovada'],
        )
        for outro in outros:
            if inicio <= outro.data_fim and fim >= outro.data_solicitada:
                self.add_error('data_fim', (
                    f'Esse período se sobrepõe a outra solicitação sua '
                    f'({outro.data_solicitada:%d/%m/%Y} a {outro.data_fim:%d/%m/%Y}).'
                ))
                return False
        return True

    def clean(self):
        cleaned = super().clean()
        inicio = cleaned.get('data_solicitada')
        fim = cleaned.get('data_fim')
        if inicio and fim:
            if fim < inicio:
                self.add_error('data_fim', 'O fim das férias não pode ser antes do início.')
            else:
                dias = (fim - inicio).days + 1
                if dias > self.MAXIMO_DIAS:
                    self.add_error(
                        'data_fim',
                        f'O período tem {dias} dias; o máximo por solicitação é {self.MAXIMO_DIAS}.',
                    )
                elif self.funcionario is None or self._validar_contra_o_que_ja_existe(inicio, fim, dias):
                    cleaned['dias_solicitados'] = dias
        return cleaned

    def save(self, commit=True):
        self.instance.dias_solicitados = self.cleaned_data['dias_solicitados']
        return super().save(commit=commit)


class ProporOutraDataForm(forms.Form):
    data_solicitada = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
        input_formats=['%Y-%m-%d'],
        label='Nova data desejada',
    )
    dias_solicitados = forms.IntegerField(min_value=1, label='Quantidade de dias')

    def clean_data_solicitada(self):
        from datetime import timedelta
        from django.utils import timezone
        data = self.cleaned_data['data_solicitada']
        minimo = timezone.now().date() + timedelta(days=30)
        if data < minimo:
            raise forms.ValidationError(
                'A data de início das férias deve ser pelo menos 30 dias após hoje.'
            )
        return data


class SugerirAlteracaoForm(forms.Form):
    data_sugerida = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
        input_formats=['%Y-%m-%d'],
        label='Data sugerida',
    )
    dias_sugeridos = forms.IntegerField(min_value=1, label='Dias sugeridos')
    observacao_gestor = forms.CharField(widget=forms.Textarea, required=False, label='Observação')
    
class AvisoFeriasForm(forms.Form):
    data_prevista = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
        input_formats=['%Y-%m-%d'],
        label='Data prevista para as férias',
    )
    mensagem = forms.CharField(widget=forms.Textarea, required=False, label='Mensagem (opcional)')
    
class TermoComodatoForm(forms.ModelForm):
    data_emprestimo = forms.DateField(
        widget=forms.DateInput(attrs={'type':'date'}, format='%Y-%m-%d'),
        label='Data do empréstimo',
    )

    class Meta:
        model = TermoComodato
        fields = ['funcionario','modalidade','data_emprestimo']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['funcionario'].queryset = Funcionario.objects.exclude(status='inativo').order_by('nome')


class ItemComodatoForm(forms.ModelForm):
    numero_serie = forms.CharField(required=False, max_length=50, label='Nº de série / IMEI')
    descricao = forms.CharField(
        label='Detalhes (cor, modelo, etc.)',
        required=False,
        max_length=200,
    )

    class Meta:
        model = ItemComodato
        fields = ['item_catalogo', 'descricao', 'numero_serie', 'tamanho', 'quantidade', 'valor_unitario']
        labels = {'item_catalogo': 'Item'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['item_catalogo'].queryset = ItemCatalogoComodato.objects.filter(ativo=True)

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get('DELETE'):
            return cleaned_data

        # Linhas extras intocadas nem chegam aqui (o formset as ignora); se a linha
        # foi preenchida, o item do catálogo é obrigatório.
        if not cleaned_data.get('item_catalogo'):
            self.add_error('item_catalogo', 'Selecione o item.')
        return cleaned_data


class BaseItemComodatoFormSet(BaseInlineFormSet):
    # A view define antes do is_valid(), a partir do form do cabeçalho.
    modalidade = None

    def clean(self):
        super().clean()
        if any(self.errors):
            return

        linhas = [
            f for f in self.forms
            if f.has_changed() and not self._should_delete_form(f)
        ]
        if not linhas:
            raise forms.ValidationError('Adicione pelo menos um item ao comodato.')

        if not self.modalidade:
            return

        for f in linhas:
            item = f.cleaned_data.get('item_catalogo')
            if item and item.modalidade != self.modalidade:
                f.add_error('item_catalogo', 'Este item não pertence à modalidade escolhida.')

            # Tamanho só vale para uniforme e nº de série só para equipamento
            # (valor vale para os dois): descarta o que não se aplica, mesmo que tenha vindo no POST.
            if self.modalidade == 'uniforme':
                f.cleaned_data['numero_serie'] = ''
                f.instance.numero_serie = ''
            else:
                f.cleaned_data['tamanho'] = ''
                f.instance.tamanho = ''

                # Um nº de série identifica um único aparelho.
                if f.cleaned_data.get('numero_serie') and f.cleaned_data.get('quantidade') != 1:
                    f.add_error('quantidade', 'Com nº de série, a quantidade deve ser 1 (use uma linha por aparelho).')


ItemComodatoFormSet = inlineformset_factory(
        TermoComodato,
        ItemComodato,
        form=ItemComodatoForm,
        formset=BaseItemComodatoFormSet,
        fields=['item_catalogo', 'descricao', 'numero_serie', 'tamanho', 'quantidade', 'valor_unitario'],
        extra=5,
        can_delete=True,
    )


# ---------- EPI ----------

class ItemCatalogoEPIForm(forms.ModelForm):
    validade_ca = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
        label='Validade do CA',
    )

    class Meta:
        model = ItemCatalogoEPI
        fields = ['nome', 'numero_ca', 'validade_ca', 'durabilidade', 'criterio_substituicao', 'avisar_troca', 'ativo']
        labels = {
            'avisar_troca': 'Aviso automático sobre troca',
            'nome': 'EPI',
            'numero_ca': 'Número do CA',
            'durabilidade': 'Durabilidade / periodicidade de referência',
            'criterio_substituicao': 'Critério de substituição',
            'ativo': 'Ativo (aparece na ficha de entrega e na matriz)',
        }
        widgets = {'criterio_substituicao': forms.Textarea(attrs={'rows': 4})}

    def clean_nome(self):
        nome = self.cleaned_data['nome'].strip()
        # A collation do MySQL já ignora caixa e acento: "Óculos" == "oculos".
        repetido = ItemCatalogoEPI.objects.filter(nome__iexact=nome).exclude(pk=self.instance.pk)
        if repetido.exists():
            raise forms.ValidationError('Já existe um EPI com esse nome no catálogo.')
        return nome

    def clean_numero_ca(self):
        return self.cleaned_data['numero_ca'].strip()

    def clean(self):
        dados = super().clean()
        if dados.get('validade_ca') and not dados.get('numero_ca'):
            self.add_error('validade_ca', 'Informe o número do CA para registrar a validade.')
        return dados


class FichaEPIForm(forms.ModelForm):
    # A data da entrega não é digitada: é gravada quando a ficha assinada é validada.
    class Meta:
        model = FichaEPI
        fields = ['funcionario']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['funcionario'].queryset = Funcionario.objects.exclude(status='inativo').order_by('nome')


class ItemEPIForm(forms.ModelForm):
    data_vencimento = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
        label='Trocar em',
    )

    class Meta:
        model = ItemEPI
        fields = ['item_catalogo', 'quantidade', 'data_vencimento']
        labels = {'item_catalogo': 'EPI'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['item_catalogo'].queryset = ItemCatalogoEPI.objects.filter(ativo=True)


class BaseItemEPIFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return

        linhas = [f for f in self.forms if f.has_changed() and not self._should_delete_form(f)]
        if not linhas:
            raise forms.ValidationError('Adicione pelo menos um EPI à ficha.')


def item_epi_formset(extra=5):
    """
    O número de linhas vazias acompanha o maior cargo da matriz, para o
    pré-preenchimento nunca ficar sem linha. No POST o que vale é o
    TOTAL_FORMS enviado, então o `extra` só importa na exibição.
    """
    return inlineformset_factory(
        FichaEPI,
        ItemEPI,
        fk_name='ficha',  # a outra FK para a ficha é `substituido_por`
        form=ItemEPIForm,
        formset=BaseItemEPIFormSet,
        fields=['item_catalogo', 'quantidade', 'data_vencimento'],
        extra=extra,
        can_delete=True,
    )


class OcorrenciaEPIForm(forms.ModelForm):
    data_ocorrencia = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
        label='Data da ocorrência',
    )

    class Meta:
        model = OcorrenciaEPI
        fields = ['funcionario', 'data_ocorrencia', 'tipo', 'descricao', 'item_catalogo', 'foto']
        labels = {
            'descricao': 'Descrição', 'item_catalogo': 'EPI relacionado (opcional)', 'foto': 'Foto (opcional)',
            'tipo': 'Consequência',
        }
        widgets = {'descricao': forms.Textarea(attrs={'rows': 4}), 'tipo': forms.RadioSelect}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['funcionario'].queryset = Funcionario.objects.exclude(status='inativo').order_by('nome')
        self.fields['item_catalogo'].queryset = ItemCatalogoEPI.objects.filter(ativo=True)
        self.fields['foto'].widget.attrs['accept'] = ACCEPT_IMAGEM

    def clean_foto(self):
        return validar_upload(self.cleaned_data.get('foto'), EXTENSOES_IMAGEM)

    def clean(self):
        dados = super().clean()
        funcionario = dados.get('funcionario')
        if dados.get('tipo') == 'advertencia' and funcionario and not OcorrenciaEPI.gestores_que_aprovam(funcionario).exists():
            # Sem gestor, a advertência ficaria parada sem ninguém para aprovar.
            self.add_error('tipo', 'Este colaborador não tem gestor no sistema para aprovar a advertência. '
                                   'Registre como aviso ou ajuste o gestor do setor.')
        return dados


class SolicitacaoTrocaEPIForm(forms.ModelForm):
    """Pedido de troca feito pelo colaborador em Meus EPIs."""

    class Meta:
        model = SolicitacaoTrocaEPI
        fields = ['motivo', 'foto']
        labels = {'motivo': 'O que aconteceu com o EPI?', 'foto': 'Foto do EPI (opcional)'}
        widgets = {'motivo': forms.Textarea(attrs={
            'rows': 3, 'placeholder': 'Ex.: a luva rasgou na palma durante a limpeza da máquina.',
        })}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['foto'].widget.attrs['accept'] = ACCEPT_IMAGEM

    def clean_motivo(self):
        motivo = self.cleaned_data['motivo'].strip()
        if not motivo:
            raise forms.ValidationError('Conte o que aconteceu com o EPI.')
        return motivo

    def clean_foto(self):
        return validar_upload(self.cleaned_data.get('foto'), EXTENSOES_IMAGEM)


class SetorForm(forms.ModelForm):
    """Cadastro/edição de setor pelo "Gerir setores" da tela inicial.

    Nome em MAIÚSCULAS e gestor são obrigatórios. O banco (collation
    utf8mb4_unicode_ci) trata "Produção" e "PRODUCAO" como iguais, então a
    checagem de duplicidade usa iexact e vale para os dois casos.
    """
    gestor = forms.ModelChoiceField(
        queryset=Funcionario.objects.none(),
        required=True,
        label='Gestor responsável',
        error_messages={'required': 'Informe o gestor responsável pelo setor.'},
    )

    class Meta:
        model = Setor
        fields = ['nome', 'gestor']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        filtro = models_Q(status='ativo')
        if self.instance.pk and self.instance.gestor_id:
            # Quem já é gestor continua aparecendo mesmo se tiver sido inativado.
            filtro |= models_Q(pk=self.instance.gestor_id)
        self.fields['gestor'].queryset = Funcionario.objects.filter(filtro).order_by('nome')

    def clean_nome(self):
        nome = ' '.join((self.cleaned_data.get('nome') or '').split())
        if not nome:
            raise forms.ValidationError('Informe o nome do setor.')
        # Setores antigos podem estar em minúsculas: só cobra maiúsculas de quem muda o nome.
        mudou = not self.instance.pk or nome != self.instance.nome
        if mudou and nome != nome.upper():
            raise forms.ValidationError('O nome do setor deve estar em letras MAIÚSCULAS.')
        duplicado = Setor.objects.filter(nome__iexact=nome).exclude(pk=self.instance.pk)
        if duplicado.exists():
            raise forms.ValidationError('Já existe um setor com esse nome.')
        return nome


class ConfirmarTrocaEPIForm(forms.Form):
    """Confirmação da troca pelo RH: gera a ficha do EPI substituto."""
    quantidade = forms.IntegerField(min_value=1, initial=1, label='Quantidade entregue')
    data_vencimento = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
        label='Trocar em (opcional)',
    )
