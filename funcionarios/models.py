import os
from datetime import timedelta

from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone
from django.utils.text import slugify


def proximo_login_gestor(nome, ocupados):
    """Login por nome do gestor: o primeiro nome, minúsculo e sem acento.

    Se já estiver em uso, numera: "daniel", "daniel2", "daniel3"...
    `ocupados` é o conjunto de logins que não podem ser repetidos.
    """
    primeiro_nome = slugify(((nome or '').split() or [''])[0]).replace('-', '') or 'gestor'
    login = primeiro_nome
    sufixo = 2
    while login in ocupados:
        login = f'{primeiro_nome}{sufixo}'
        sufixo += 1
    return login


class Setor(models.Model):
    nome = models.CharField(max_length=100)
    gestor = models.ForeignKey(
        'Funcionario',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='setores_gerenciados'
    )
    usa_contrato_qualidade = models.BooleanField(
        default=False,
        help_text='Se marcado, o contrato de experiência gerado para funcionários deste setor '
                   'inclui a cláusula extra sobre participação em análise sensorial/degustação.'
    )

    def __str__(self):
        return self.nome
    
class Funcionario(models.Model):
    STATUS_CHOICES = [
        ('pendente_documentos', 'Pendente de documentos'),
        ('aguardando_contrato', 'Aguardando contrato'),
        ('aguardando_assinatura', 'Aguardando assinatura'),
        ('em_validacao', 'Em validação'),
        ('ativo', 'Ativo'),
        ('inativo', 'Inativo'),
    ]
    
    SEXO_CHOICES = [
        ('masculino', 'masculino'),
        ('feminino', 'feminino'),
        ('não-binário', 'não-binário')
    ]

    ESTADO_CIVIL_CHOICES = [
        ('solteiro', 'Solteiro(a)'),
        ('casado', 'Casado(a)'),
        ('uniao_estavel', 'União Estável'),
        ('divorciado', 'Divorciado(a)'),
        ('viuvo', 'Viúvo(a)'),
    ]

    CAMPOS_PESSOAIS_OBRIGATORIOS = [
        'cpf', 'pis', 'email', 'banco', 'agencia', 'numero_conta', 'sexo', 'estado_civil',
    ]

    nome = models.CharField(max_length=150)
    matricula = models.CharField(max_length=20, unique=True, null=True, blank=True)
    # 453 é o código de quase todos na planilha de fechamento de set/2026; os
    # demais (454 a 466) vieram dela pelo `importar_fechamento_planilha`.
    codigo_empresa = models.PositiveIntegerField(
        'código da empresa',
        default=453,
        help_text='Código da empresa no sistema da contabilidade (coluna EMP do fechamento de folha).',
    )
    sexo = models.CharField(
        max_length=15,
        choices=SEXO_CHOICES,
        blank=True
    )
    estado_civil = models.CharField(
        max_length=15,
        choices=ESTADO_CIVIL_CHOICES,
        blank=True
    )
    tem_filho_menor_idade = models.BooleanField(
        default=False,
        help_text='Marque se o funcionário possui filho(a) menor de 18 anos.'
    )
    aprendiz = models.BooleanField(
        default=False,
        help_text='Menor aprendiz (ainda sem 18 anos): não precisa enviar a reservista. '
                  'Desmarque ao efetivar, e o documento volta a ser exigido dos homens.'
    )
    cargo = models.CharField(max_length=100)
    salario = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text='Usado para preencher o contrato de experiência gerado em PDF.'
    )
    data_admissao = models.DateField(null=True, blank=True)
    data_demissao = models.DateField(
        null=True,
        blank=True,
        help_text='Data do desligamento. Preenchida ao inativar pela ficha e pela importação da '
                  'planilha; alimenta os gráficos de demissões da tela inicial.'
    )
    data_base_ferias = models.DateField(
        null=True,
        blank=True,
        help_text='Preencha apenas se o ciclo de férias não seguir a data de admissão '
                   '(ex.: reinício de contagem após afastamento prolongado). '
                   'Quando vazio, o ciclo é calculado a partir da data de admissão.'
    )
    setor = models.ForeignKey(
        Setor,
        on_delete=models.PROTECT,
        related_name='funcionarios'
    )
    status = models.CharField(
        max_length=25,
        choices=STATUS_CHOICES,
        default='ativo'
    )
    cpf = models.CharField(
        max_length=11,
        unique=True,
        help_text='Usado como login do colaborador.'
    )
    pis = models.CharField(
        max_length=11,
        unique=True,
        null=True,
        blank=True,
        help_text='Usado pra bater ponto em relógios que identificam por PIS em vez de CPF (ex.: relógio ADM).',
    )
    telefone = models.CharField(max_length=20, blank=True)
    endereco = models.CharField(max_length=255, blank=True)
    email = models.EmailField(
        max_length=254,
        blank=True,
        help_text='Usado para envio do holerite.'
    )
    banco = models.CharField(max_length=100, blank=True)
    agencia = models.CharField(max_length=10, blank=True)
    numero_conta = models.CharField(max_length=20, blank=True)
    foto = models.ImageField(upload_to='fotos_perfil/', blank=True, null=True)
    # Quem responde é o próprio colaborador, em Meu Perfil. Quem não usa não
    # tem desconto de vale-transporte no fechamento de folha (app `folha`).
    usa_vale_transporte = models.BooleanField(
        'usa vale-transporte',
        null=True,
        blank=True,
        help_text='Informado pelo colaborador em Meu Perfil. Vazio = ainda não respondeu.',
    )

    def __str__(self):
        return f'{self.nome} ({self.matricula})'

    @property
    def eh_gestor(self):
        return self.setores_gerenciados.exists()

    def aviso_ferias_pendente_acao(self):
        return (
            self.avisos_ferias
            .filter(visualizado=True, solicitacoes_geradas__isnull=True)
            .order_by('criado_em')
            .first()
        )

    @property
    def iniciais(self):
        partes = self.nome.split()
        if not partes:
            return ''
        if len(partes) == 1:
            return partes[0][:2].upper()
        return (partes[0][0] + partes[-1][0]).upper()

    @property
    def primeiro_nome(self):
        partes = self.nome.split()
        return partes[0] if partes else self.nome

    def dados_pessoais_completos(self):
        return all(getattr(self, campo) for campo in self.CAMPOS_PESSOAIS_OBRIGATORIOS)

    def dados_contrato_completos(self):
        return bool(self.cargo and self.salario is not None and self.endereco)

    def tipos_documentos_obrigatorios(self):
        return [
            tipo for tipo in TipoDocumento.objects.filter(obrigatorio=True)
            if tipo.aplica_a(self)
        ]

    def tipos_documentos_iniciais(self):
        return [
            tipo for tipo in TipoDocumento.objects.filter(obrigatorio=True, eh_contrato=False)
            if tipo.aplica_a(self)
        ]

    def tipos_documentos_opcionais(self):
        return [
            tipo for tipo in TipoDocumento.objects.filter(obrigatorio=False, eh_contrato=False)
            .exclude(nome=TipoDocumento.NOME_ATESTADO)
            if tipo.aplica_a(self)
        ]

    def tipos_documentos_nunca_enviados(self):
        """
        Tipos obrigatórios sem nenhum envio ainda (nem sequer rejeitado) --
        usado nas telas pra listar "Faltam N documentos" separado dos que já
        foram enviados uma vez e só precisam de reenvio (esses aparecem em
        "Enviados", com o badge de rejeitado).
        """
        tipos_com_documento = set(self.documentos.values_list('tipo_documento_id', flat=True))
        return [tipo for tipo in self.tipos_documentos_iniciais() if tipo.id not in tipos_com_documento]

    def documentos_iniciais_completos(self):
        tipos_enviados = set(
            self.documentos.exclude(status='rejeitado').values_list('tipo_documento_id', flat=True)
        )
        return all(tipo.id in tipos_enviados for tipo in self.tipos_documentos_iniciais())

    def todos_documentos_enviados(self):
        tipos_enviados = set(
            self.documentos.exclude(status='rejeitado').values_list('tipo_documento_id', flat=True)
        )
        return all(tipo.id in tipos_enviados for tipo in self.tipos_documentos_obrigatorios())

    def documentos_todos_aprovados(self):
        tipos_aprovados = set(
            self.documentos.filter(status='aprovado').values_list('tipo_documento_id', flat=True)
        )
        return all(tipo.id in tipos_aprovados for tipo in self.tipos_documentos_obrigatorios())

    def _somar_anos(self, data, anos):
        try:
            return data.replace(year=data.year + anos)
        except ValueError:
            return data.replace(year=data.year + anos, day=28)

    def _periodo_ferias_atual(self):
        if self.data_admissao is None:
            return None

        ancora = self.data_base_ferias or self.data_admissao
        hoje = timezone.now().date()
        solicitacoes = list(
            self.solicitacoes_ferias.filter(status='aprovada')
            .order_by('data_solicitada')
            .values_list('data_solicitada', 'dias_solicitados', 'dias_abono')
        )
        indice = 0
        n = 0

        while True:
            aquisitivo_inicio = ancora if n == 0 else self._somar_anos(ancora, n)
            aquisitivo_fim = self._somar_anos(ancora, n + 1) - timedelta(days=1)
            concessivo_fim = self._somar_anos(aquisitivo_fim, 1)

            dias_gozados = 0
            while indice < len(solicitacoes) and solicitacoes[indice][0] <= concessivo_fim:
                dias_gozados += solicitacoes[indice][1] + solicitacoes[indice][2]
                indice += 1
                if dias_gozados >= 30:
                    break

            if dias_gozados >= 30:
                n += 1
                continue

            return {
                'aquisitivo_inicio': aquisitivo_inicio,
                'aquisitivo_fim': aquisitivo_fim,
                'concessivo_fim': concessivo_fim,
                'dias_gozados': dias_gozados,
                'dias_pendentes': max(0, 30 - dias_gozados),
                'vencida': hoje > concessivo_fim,
            }

    def proxima_data_vencimento(self):
        periodo = self._periodo_ferias_atual()
        return periodo['concessivo_fim'] if periodo else None

    def pode_solicitar_ferias(self):
        if self.data_admissao is None:
            return False
        hoje = timezone.now().date()
        um_ano_depois = self._somar_anos(self.data_admissao, 1)
        return hoje >= um_ano_depois

    def dias_ate_direito_ferias(self):
        if self.data_admissao is None:
            return None
        hoje = timezone.now().date()
        um_ano_depois = self._somar_anos(self.data_admissao, 1)
        if hoje >= um_ano_depois:
            return 0
        return (um_ano_depois - hoje).days

    def dias_para_vencer_ferias(self):
        periodo = self._periodo_ferias_atual()
        if periodo is None:
            return None
        return (periodo['concessivo_fim'] - timezone.now().date()).days

    def ferias_vencidas(self):
        periodo = self._periodo_ferias_atual()
        return periodo is not None and periodo['vencida']

    def dias_pendentes_ferias(self):
        periodo = self._periodo_ferias_atual()
        return periodo['dias_pendentes'] if periodo else None

    def dias_ferias_disponiveis_para_solicitar(self):
        """
        Dias que ainda podem entrar numa NOVA solicitação: o saldo do período menos
        o que já está pedido e em análise (gestor/RH). `dias_pendentes_ferias` só
        desconta férias confirmadas, então sozinho deixaria pedir os mesmos dias duas
        vezes enquanto o primeiro pedido espera aprovação.
        """
        pendentes = self.dias_pendentes_ferias()
        if pendentes is None:
            return 0
        em_analise = self.solicitacoes_ferias.filter(
            status__in=SolicitacaoFerias.STATUS_EM_ANALISE,
        ).aggregate(total=models.Sum('dias_solicitados'))['total'] or 0
        return max(0, pendentes - em_analise)


# Quando `Usuario.funcionarios_que_altera` barra a alteração: a mesma frase no
# ponto, na folha e na ficha.
MENSAGEM_ALTERACAO_RESTRITA = 'Você não tem permissão para alterar o ponto, a folha ou o cadastro desta pessoa.'


class Usuario(models.Model):
    PAPEL_CHOICES = [
        ('colaborador', 'Colaborador'),
        ('gestor', 'Gestor'),
        ('dp', 'Departamento Pessoal'),
        ('rh', 'Recursos Humanos'),
        ('seguranca_trabalho', 'Segurança do Trabalho'),
    ]

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE
    )
    funcionario = models.OneToOneField(
        Funcionario,
        on_delete=models.CASCADE
    )
    papel = models.CharField(
        max_length=25,
        choices=PAPEL_CHOICES
    )
    acesso_rh = models.BooleanField(
        default=False,
        help_text='Concede o acesso completo de RH além do papel principal, incluindo '
                   'os módulos exclusivos de RH (que o DP não vê).'
    )
    senha_provisoria = models.BooleanField(default=False)
    # Só gestor entra pelo primeiro nome (os demais, pelo CPF -- que o gestor
    # também continua podendo usar). Preenchido/limpo sozinho no save().
    login_gestor = models.CharField(
        max_length=40, unique=True, null=True, blank=True,
        help_text='Login pelo primeiro nome, só enquanto o papel for Gestor.',
    )

    def __str__(self):
        return f'{self.user.username} ({self.papel})'

    def save(self, *args, **kwargs):
        if self.papel != 'gestor':
            self.login_gestor = None
        elif not self.login_gestor:
            ocupados = set(
                Usuario.objects.exclude(pk=self.pk).exclude(login_gestor=None)
                .values_list('login_gestor', flat=True)
            )
            self.login_gestor = proximo_login_gestor(self.funcionario.nome, ocupados)
        else:
            self.login_gestor = self.login_gestor.strip().lower()
        if kwargs.get('update_fields') is not None:
            kwargs['update_fields'] = {*kwargs['update_fields'], 'login_gestor'}
        super().save(*args, **kwargs)

    def eh_rh(self):
        """RH de fato: vê tudo, inclusive os módulos exclusivos de RH."""
        return self.papel == 'rh' or self.acesso_rh

    def tem_papel_no_sistema(self):
        """Mais que colaborador: gestor, DP, segurança do trabalho, RH ou acesso de RH."""
        return self.papel != 'colaborador' or self.acesso_rh

    def eh_administrador_do_sistema(self):
        """Entra no /admin/ do Django -- acima de qualquer papel do app."""
        return self.user.is_superuser or self.user.is_staff

    def aviso_senha_restrita(self):
        """Quem redefine a senha desta conta, quando não é qualquer um que a opera; '' se for."""
        if self.tem_papel_no_sistema() or self.eh_administrador_do_sistema():
            return 'Conta com papel no sistema: a senha só é redefinida pelo RH.'
        return ''

    def pode_redefinir_senha_de(self, alvo):
        """
        Quem redefine vê a senha nova e pode entrar como o dono da conta, então
        só redefine quem não ganharia poder com isso:
        - colaborador comum: quem opera ele (DP/RH, gestor da equipe);
        - conta com papel (gestor, DP, segurança do trabalho, RH) ou de
          administrador do sistema (superuser/staff, a TI): só o RH. A regra
          "só a TI redefine a senha de administrador" foi retirada a pedido do
          usuário em 16/12/2026.
        """
        if alvo.tem_papel_no_sistema() or alvo.eh_administrador_do_sistema():
            return self.eh_rh()
        return self.opera(alvo.funcionario)

    def funcionarios_que_altera(self):
        """
        De quem esta conta altera ponto (ajuste, aprovação de pedido, jornada,
        atestado, compensação, justificativas), linha da folha e cadastro
        (salário, cargo, setor, inativação). Hoje é quem ela opera: DP/RH altera
        a si mesmo e a outro DP/RH. A regra de 13/11/2026 (só o gerente do RH
        alterava quem é DP/RH) foi desfeita a pedido do usuário em 03/12/2026.
        Ver não é alterar: as telas que alteram filtram por aqui, não por
        `funcionarios_que_opera`.
        """
        return self.funcionarios_que_opera()

    def pode_alterar_ponto_e_folha_de(self, funcionario):
        return self.funcionarios_que_altera().filter(id=funcionario.id).exists()

    def motivo_para_nao_inativar(self, funcionario):
        """
        '' se esta conta inativa/reativa `funcionario` (desligamento); senão, o porquê.
        Só DP/RH, e com a regra de quem altera o cadastro (`funcionarios_que_altera`).
        Ninguém inativa a si mesmo -- cairia do sistema no meio da ação. A conta de
        administrador do sistema também fica de fora: inativada, a TI perderia
        o /admin/ e a configuração dos relógios; quem a inativa é a própria TI, no /admin/.
        """
        if not self.eh_dp_ou_rh():
            return 'Só o RH e o DP inativam ou reativam colaboradores.'
        if funcionario.id == self.funcionario_id:
            return 'Você não pode inativar o seu próprio cadastro. Peça a outra pessoa do RH.'
        conta = getattr(funcionario, 'usuario', None)
        if conta is not None and conta.eh_administrador_do_sistema():
            return 'Conta de administrador do sistema: só a TI inativa ou reativa, pelo /admin/.'
        if not self.pode_alterar_ponto_e_folha_de(funcionario):
            return MENSAGEM_ALTERACAO_RESTRITA
        return ''

    def eh_dp_ou_rh(self):
        """Quem opera os módulos do dia a dia (funcionários, férias, ponto, comodatos...)."""
        return self.papel == 'dp' or self.eh_rh()

    def eh_seguranca_ou_rh(self):
        """Quem opera o módulo de EPI. O DP não entra: não é rotina dele."""
        return self.papel == 'seguranca_trabalho' or self.eh_rh()

    def so_seguranca_trabalho(self):
        """
        Perfil de Segurança do Trabalho sem acesso de RH/DP (pedido do usuário,
        19/11/2026): opera o módulo de EPI e vê a lista de funcionários, mas a
        ficha que abre é só a de EPI (`funcionario_epi`) -- nada de documentos,
        salário, ponto, férias ou acesso. Não entra em `funcionarios_que_opera`.
        """
        return self.papel == 'seguranca_trabalho' and not self.eh_dp_ou_rh()

    def perfil_seguranca_alternavel(self):
        """O RH liga/desliga o perfil de Segurança do Trabalho só em quem é colaborador (ou já é segurança)."""
        return self.papel in ('colaborador', 'seguranca_trabalho')

    def setores_da_equipe(self):
        """Setores do gestor: o dele e os que ele responde (`Setor.gestor`). Vazio para quem não é gestor."""
        if self.papel != 'gestor':
            return Setor.objects.none()
        return Setor.objects.filter(models.Q(gestor_id=self.funcionario_id) | models.Q(id=self.funcionario.setor_id))

    def equipe(self):
        """
        Quem trabalha nos setores do gestor, sem ele e sem outros gestores
        (cargo de confiança: não batem ponto). Todos os status -- quem
        precisa só dos ativos filtra. É a mesma regra do aviso ao gestor em
        `funcionarios.notificacoes._gestores_da_equipe`.
        """
        return (
            Funcionario.objects
            .filter(setor__in=self.setores_da_equipe())
            .exclude(id=self.funcionario_id)
            .exclude(usuario__papel='gestor')
        )

    # Funcionários cujos pedidos não passam por um gestor: o próprio gestor e quem é DP/RH.
    _SEM_INTERMEDIARIO = models.Q(usuario__papel__in=['gestor', 'dp', 'rh']) | models.Q(usuario__acesso_rh=True)

    @classmethod
    def gestores_ativos(cls):
        return cls.objects.filter(papel='gestor', user__is_active=True).exclude(funcionario__status='inativo')

    @classmethod
    def gestores_de(cls, funcionario):
        """
        Quem intermedeia os pedidos de `funcionario` ao RH (regra de 28/12/2026): os
        gestores que têm a pessoa na `equipe()`. Vazio = o pedido vai direto ao RH
        (o próprio gestor, quem já é DP/RH -- que analisa os próprios pedidos desde
        03/12/2026 --, ou setor sem gestor com acesso ativo).
        """
        if Funcionario.objects.filter(cls._SEM_INTERMEDIARIO, id=funcionario.id).exists():
            return cls.objects.none()
        return cls.gestores_ativos().filter(
            models.Q(funcionario__setor_id=funcionario.setor_id)
            | models.Q(funcionario__setores_gerenciados=funcionario.setor_id),
        ).exclude(funcionario=funcionario).distinct()

    @classmethod
    def funcionarios_sem_gestor(cls):
        """O inverso de `gestores_de`, em queryset: de quem o RH analisa os pedidos sem esperar um gestor."""
        gestores = cls.gestores_ativos()
        com_gestor = Setor.objects.filter(
            models.Q(gestor__in=gestores.values('funcionario'))
            | models.Q(id__in=gestores.values('funcionario__setor')),
        )
        return Funcionario.objects.filter(~models.Q(setor__in=com_gestor) | cls._SEM_INTERMEDIARIO)

    def funcionarios_que_opera(self):
        """
        De quem esta conta vê a ficha e opera o ponto e a folha: DP/RH, todos;
        o gestor, a equipe (inclusive dos setores em que não está lotado).
        """
        if self.eh_dp_ou_rh():
            return Funcionario.objects.all()
        return self.equipe()

    def opera(self, funcionario):
        return self.funcionarios_que_opera().filter(id=funcionario.id).exists()
    
class TipoDocumento(models.Model):
    CONDICAO_CHOICES = [
        ('sempre', 'Sempre obrigatório'),
        ('sexo_masculino', 'Apenas para funcionários do sexo masculino'),
        ('sexo_feminino', 'Apenas para funcionários do sexo feminino'),
        ('casado', 'Apenas para funcionários casados(as)'),
        ('filho_menor_idade', 'Apenas para funcionários com filho(a) menor de idade'),
    ]

    nome = models.CharField(max_length=100)
    obrigatorio = models.BooleanField(default=False)
    eh_contrato = models.BooleanField(
        default=False,
        help_text='Marque para o tipo "Contrato de Trabalho": ele é gerado pelo RH em vez de '
                   'enviado pelo colaborador, e fica de fora da checagem inicial de documentos.'
    )
    condicao = models.CharField(
        max_length=20,
        choices=CONDICAO_CHOICES,
        default='sempre',
        help_text='Define quando este documento é exigido, além do campo "obrigatório" estar marcado.'
    )
    # O atestado médico não é enviado em Meus Documentos: vai pelo Meu Perfil, com a data do dia a que se refere.
    NOME_ATESTADO = 'Atestado Médico'

    permite_varios = models.BooleanField(
        default=False,
        help_text='Marque para tipos que podem ser enviados mais de uma vez pelo mesmo funcionário '
                   '(ex.: Atestado Médico): cada envio fica guardado no histórico em vez de substituir o anterior.'
    )

    def __str__(self):
        return self.nome

    def aplica_a(self, funcionario):
        if self.condicao == 'sexo_masculino':
            # Aprendiz é menor de 18: ainda não tem reservista. Ao efetivar, o RH desmarca e volta a valer.
            return funcionario.sexo == 'masculino' and not funcionario.aprendiz
        if self.condicao == 'sexo_feminino':
            return funcionario.sexo == 'feminino'
        if self.condicao == 'casado':
            return funcionario.estado_civil == 'casado'
        if self.condicao == 'filho_menor_idade':
            return funcionario.tem_filho_menor_idade
        return True


class Documento(models.Model):
    STATUS_CHOICES = [
        # Só o atestado enviado pelo colaborador: passa pelo gestor da equipe antes do RH (28/12/2026).
        ('pendente_gestor', 'Aguardando gestor'),
        ('pendente', 'Pendente de análise'),
        ('aprovado', 'Aprovado'),
        ('rejeitado', 'Rejeitado'),
    ]

    funcionario = models.ForeignKey(
        Funcionario,
        on_delete=models.CASCADE,
        related_name='documentos'
    )
    tipo_documento = models.ForeignKey(
        TipoDocumento,
        on_delete=models.PROTECT
    )
    arquivo = models.FileField(upload_to='documentos/%Y/%m/')
    data_upload = models.DateTimeField(auto_now_add=True)
    enviado_por = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pendente')
    motivo_rejeicao = models.TextField(blank=True)
    analisado_por = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='documentos_analisados'
    )
    analisado_em = models.DateTimeField(null=True, blank=True)
    # Atestado: quem da gestão conferiu e encaminhou ao RH.
    analisado_por_gestor = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    analisado_gestor_em = models.DateTimeField(null=True, blank=True)
    # Atestado: o dia a que ele se refere (informado por quem envia). Vazio nos demais documentos.
    data_referencia = models.DateField(null=True, blank=True)

    def __str__(self):
        return f'{self.tipo_documento} - {self.funcionario}'

    @property
    def nome_arquivo(self):
        return os.path.basename(self.arquivo.name)

    @property
    def aguarda_rh(self):
        """É a vez do RH: pendente, ou esperando um gestor que não existe mais (o pedido não pode travar)."""
        return self.status == 'pendente' or (
            self.status == 'pendente_gestor' and not Usuario.gestores_de(self.funcionario).exists()
        )

    @classmethod
    def atestados_para_o_gestor(cls, usuario):
        """Atestados que a equipe enviou e o gestor ainda não encaminhou ao RH; vazio para quem não é gestor."""
        return cls.objects.filter(status='pendente_gestor', funcionario__in=usuario.equipe())

    @classmethod
    def atestados_validados(cls, funcionarios):
        """Atestados enviados pelo colaborador que o RH já validou: servem de anexo em "Lançar atestado"."""
        return cls.objects.filter(
            funcionario__in=funcionarios, tipo_documento__nome=TipoDocumento.NOME_ATESTADO, status='aprovado',
        ).exclude(arquivo='').order_by('-data_referencia', '-data_upload')

    @property
    def rotulo_atestado(self):
        enviado = f'enviado em {timezone.localtime(self.data_upload):%d/%m/%Y}'
        return f'Dia {self.data_referencia:%d/%m/%Y} ({enviado})' if self.data_referencia else enviado.capitalize()

    @classmethod
    def substituir_ou_criar(
        cls, funcionario, tipo_documento, arquivo, enviado_por, data_referencia=None, status='pendente',
    ):
        documento = None
        if not tipo_documento.permite_varios:
            documento = cls.objects.filter(funcionario=funcionario, tipo_documento=tipo_documento).first()
        if documento is None:
            return cls.objects.create(
                funcionario=funcionario,
                tipo_documento=tipo_documento,
                arquivo=arquivo,
                enviado_por=enviado_por,
                data_referencia=data_referencia,
                status=status,
            )

        documento.arquivo.delete(save=False)
        documento.arquivo = arquivo
        documento.enviado_por = enviado_por
        documento.data_upload = timezone.now()
        documento.data_referencia = data_referencia
        documento.status = status
        documento.motivo_rejeicao = ''
        documento.analisado_por = None
        documento.analisado_em = None
        documento.analisado_por_gestor = None
        documento.analisado_gestor_em = None
        documento.save()
        return documento


class SolicitacaoFerias(models.Model):
    STATUS_CHOICES = [
        ('pendente_gestor', 'Aguardando Gestor'),
        ('sugestao_gestor', 'Gestor sugeriu alteração'),
        ('pendente_rh', 'Aguardando RH'),
        ('aprovada', 'Aprovada'),
        ('adiada', 'Adiada pelo colaborador'),
        # Férias que já estavam confirmadas e o RH/DP cancelou (imprevisto): deixa
        # de valer -- não conta como dias gozados nem aparece no espelho de ponto.
        ('cancelada', 'Cancelada'),
    ]

    # Pedidos ainda sem resposta final: seus dias já estão "reservados" do saldo.
    STATUS_EM_ANALISE = ('pendente_gestor', 'sugestao_gestor', 'pendente_rh')

    funcionario = models.ForeignKey(
        Funcionario,
        on_delete=models.CASCADE,
        related_name='solicitacoes_ferias'
    )
    data_solicitada = models.DateField()
    dias_solicitados = models.PositiveIntegerField(default=30)
    dias_abono = models.PositiveIntegerField(
        default=0,
        help_text='Dias convertidos em abono pecuniário nesta solicitação.'
    )

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pendente_gestor')

    data_sugerida = models.DateField(null=True, blank=True)
    dias_sugeridos = models.PositiveIntegerField(null=True, blank=True)
    observacao_gestor = models.TextField(blank=True)

    analisado_por_gestor = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='ferias_analisadas_gestor'
    )
    concluido_por_rh = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='ferias_concluidas_rh'
    )
    aviso_origem = models.ForeignKey(
        'AvisoFerias', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='solicitacoes_geradas',
        help_text='Aviso de vencimento (se algum) que originou esta solicitação.'
    )
    cancelada_por = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='ferias_canceladas'
    )
    cancelada_em = models.DateTimeField(null=True, blank=True)

    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.funcionario.nome} - {self.data_solicitada} ({self.get_status_display()})'

    @property
    def data_fim(self):
        return self.data_solicitada + timedelta(days=self.dias_solicitados - 1)


class Atestado(models.Model):
    """
    Período de afastamento por atestado médico. Usado pelo espelho de ponto
    (`ponto.calculos`) pra mostrar "Atestado" em vez de falta/folga nesses
    dias e não descontar horas -- ver `Funcionario.atestados`.
    """
    funcionario = models.ForeignKey(Funcionario, on_delete=models.CASCADE, related_name='atestados')
    data_inicio = models.DateField()
    data_fim = models.DateField()
    motivo = models.CharField(max_length=200, blank=True, help_text='CID ou motivo, se informado no atestado.')
    # Atestado de comparecimento: só essas horas do dia ficam abonadas (o esperado do
    # dia cai nesse tanto e o resto da jornada segue valendo). Em branco = o dia
    # inteiro abonado. Só vale para um dia (data_inicio == data_fim).
    minutos_abonados = models.PositiveSmallIntegerField(
        null=True, blank=True,
        help_text='Atestado de comparecimento: minutos do dia abonados. Em branco, o dia inteiro.',
    )
    # "Abonar horas" do Espelho e cálculo (28/12/2026): horas de falta abonadas por um
    # `motivo` que não é atestado, sem arquivo. Sempre com `minutos_abonados` e um dia só;
    # cobre só o que faltou no dia, nunca vira extra (ver `ponto.calculos`).
    abono_de_horas = models.BooleanField(
        default=False, help_text='Horas abonadas por outro motivo, sem atestado.',
    )
    # Obrigatório em quem lança pelas telas (`AtestadoForm`, 28/12/2026); vazio nos lançados antes disso.
    # Pode ser o mesmo arquivo de um `Documento` que o colaborador enviou e o RH validou.
    arquivo = models.FileField(upload_to='atestados/%Y/%m/', blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    # O RH e o gestor da equipe lançam (é o abono: o dia não vira falta nem tira a assiduidade).
    lancado_por = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='atestados_lancados',
    )

    class Meta:
        ordering = ['-data_inicio']

    def __str__(self):
        return f'{self.funcionario.nome} ({self.data_inicio:%d/%m/%Y} a {self.data_fim:%d/%m/%Y})'

    @property
    def horas_abonadas_texto(self):
        """'02:00' (vazio quando o atestado abona o dia inteiro)."""
        if not self.minutos_abonados:
            return ''
        return f'{self.minutos_abonados // 60:02d}:{self.minutos_abonados % 60:02d}'


class AvisoFerias(models.Model):
    funcionario = models.ForeignKey(
        Funcionario, on_delete=models.CASCADE, related_name='avisos_ferias'
    )
    data_prevista = models.DateField()
    mensagem = models.TextField(blank=True)
    criado_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    visualizado = models.BooleanField(default=False)
    visualizado_em = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f'{self.funcionario.nome} - {self.data_prevista}'

    @property
    def foi_atendido(self):
        return self.solicitacoes_geradas.exists()
    
class TermoComodato(models.Model):
    MODALIDADE_CHOICES = [
        ('uniforme', 'Uniforme'),
        ('equipamento', 'Equipamento / Aparelho'),
    ]

    STATUS_CHOICES = [
        ('aguardando_assinatura', 'Aguardando assinatura'),
        ('em_validacao', 'Assinado, aguardando validação do RH'),
        ('ativo', 'Ativo (item(ns) emprestado(s))'),
        ('devolvido_total', 'Devolvido integralmente'),
        ('devolvido_parcial', 'Devolvido parcialmente'),
        ('extraviado', 'Extraviado / Danificado'),
    ]

    funcionario = models.ForeignKey(Funcionario, on_delete=models.PROTECT, related_name='comodatos')
    modalidade = models.CharField(max_length=15, choices=MODALIDADE_CHOICES)

    data_emprestimo = models.DateField()
    status = models.CharField(max_length=25, choices=STATUS_CHOICES, default='aguardando_assinatura')

    data_devolucao = models.DateField(null=True, blank=True)
    observacoes_devolucao = models.TextField(blank=True)
    arquivo_gerado = models.FileField(upload_to='comodatos/', null=True, blank=True)
    arquivo_assinado = models.FileField(upload_to='comodatos/assinados/', null=True, blank=True)

    validado_por = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='comodatos_validados'
    )
    validado_em = models.DateTimeField(null=True, blank=True)
    motivo_rejeicao = models.TextField(blank=True)

    gerado_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='comodatos_gerados')
    gerado_em = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'Comodato ({self.get_modalidade_display()}) — {self.funcionario.nome}'
    
class ItemCatalogoComodato(models.Model):
    nome = models.CharField(max_length=100)
    modalidade = models.CharField(max_length=15, choices=TermoComodato.MODALIDADE_CHOICES)
    ativo = models.BooleanField(default=True)

    class Meta:
        ordering = ['nome']

    def __str__(self):
        return self.nome

class ItemComodato(models.Model):
    termo = models.ForeignKey(TermoComodato, on_delete=models.CASCADE, related_name='itens')

    # Opcional no banco só para não quebrar itens antigos; o form exige.
    item_catalogo = models.ForeignKey(
        ItemCatalogoComodato, on_delete=models.PROTECT, null=True, blank=True, related_name='itens',
    )
    # Só em equipamento: identifica qual aparelho foi entregue (nº de série / IMEI).
    numero_serie = models.CharField(max_length=50, blank=True)
    descricao = models.CharField(max_length=200, blank=True)
    tamanho = models.CharField(max_length=10, blank=True)
    quantidade = models.PositiveIntegerField(default=1)
    valor_unitario = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    devolvido = models.BooleanField(default=False)

    def __str__(self):
        return f'{self.descricao} ({self.quantidade}x)'

# ---------- EPI (Segurança do Trabalho) ----------

class ItemCatalogoEPI(models.Model):
    nome = models.CharField(max_length=100)
    numero_ca = models.CharField(
        max_length=20, blank=True,
        help_text='Número do Certificado de Aprovação (CA), exigido pela NR-6. '
                  'Em branco para item sem CA (uniforme, carneira).'
    )
    validade_ca = models.DateField(
        null=True, blank=True, help_text='Data de validade do CA deste modelo de EPI.'
    )
    durabilidade = models.CharField(
        max_length=60, blank=True, help_text='Periodicidade de referência para a troca. Ex.: "6 a 12 meses".'
    )
    criterio_substituicao = models.TextField(blank=True)
    avisar_troca = models.BooleanField(
        default=True,
        help_text='Avisa a Segurança do Trabalho quando a data de troca deste EPI vence numa ficha.',
    )
    ativo = models.BooleanField(default=True)

    class Meta:
        ordering = ['nome']

    def __str__(self):
        return f'{self.nome} (CA {self.numero_ca})' if self.numero_ca else self.nome

    def em_uso(self):
        """Já foi entregue, está numa matriz ou numa ocorrência: excluir apagaria histórico, só inativar."""
        return (self.fichas.exists() or self.matriz_setores.exists()
                or self.ocorrenciaepi_set.exists())


class FichaEPI(models.Model):
    # Mesmo ciclo e mesmos nomes de campo do TermoComodato.
    STATUS_CHOICES = [
        ('aguardando_assinatura', 'Aguardando assinatura'),
        ('em_validacao', 'Assinado, aguardando validação'),
        ('ativo', 'Ativo (EPI(s) em uso)'),
        ('devolvido_total', 'Devolvido integralmente'),
        ('devolvido_parcial', 'Devolvido parcialmente'),
    ]
    # O colaborador já devolveu a ficha assinada (validada ou não).
    STATUS_ASSINADA = ('em_validacao', 'ativo', 'devolvido_total', 'devolvido_parcial')

    funcionario = models.ForeignKey(Funcionario, on_delete=models.PROTECT, related_name='fichas_epi')
    # Não se digita: é o dia em que a ficha assinada pelo colaborador é validada.
    data_entrega = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=25, choices=STATUS_CHOICES, default='aguardando_assinatura')

    data_devolucao = models.DateField(null=True, blank=True)
    observacoes_devolucao = models.TextField(blank=True)

    arquivo_gerado = models.FileField(upload_to='epi/', null=True, blank=True)
    arquivo_assinado = models.FileField(upload_to='epi/assinados/', null=True, blank=True)

    gerado_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='fichas_epi_geradas')
    gerado_em = models.DateTimeField(auto_now_add=True)
    validado_por = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='fichas_epi_validadas'
    )
    validado_em = models.DateTimeField(null=True, blank=True)
    motivo_rejeicao = models.TextField(blank=True)

    def __str__(self):
        return f'Ficha EPI — {self.funcionario.nome}'

    @classmethod
    def com_devolucao_pendente(cls):
        """Fichas de colaboradores desligados (inativos) que ainda têm EPI a devolver."""
        return cls.objects.filter(funcionario__status='inativo', itens__devolvido=False).distinct()

    def registrar_devolucao(self, itens_devolvidos, observacoes=''):
        """Marca os itens como devolvidos e fecha a ficha como devolvida total ou parcialmente."""
        self.itens.filter(id__in=[item.id for item in itens_devolvidos]).update(devolvido=True)
        self.data_devolucao = timezone.now().date()
        self.observacoes_devolucao = observacoes
        self.status = 'devolvido_parcial' if self.itens.filter(devolvido=False).exists() else 'devolvido_total'
        self.save()


class ItemEPI(models.Model):
    ficha = models.ForeignKey(FichaEPI, on_delete=models.CASCADE, related_name='itens')
    item_catalogo = models.ForeignKey(ItemCatalogoEPI, on_delete=models.PROTECT, related_name='fichas')
    quantidade = models.PositiveIntegerField(default=1)
    data_vencimento = models.DateField(
        null=True, blank=True,
        help_text='Data em que este EPI deve ser revisado/trocado. Opcional — deixe em branco se não aplicável.'
    )
    devolvido = models.BooleanField(default=False)
    # Ficha nova gerada em "Troca e devolução" para trocar este EPI vencido.
    # Quando o colaborador a devolve assinada, este item sai do aviso de troca;
    # quando ela é validada, este item sai de uso (devolvido).
    substituido_por = models.ForeignKey(
        FichaEPI, on_delete=models.SET_NULL, null=True, blank=True, related_name='itens_substituidos',
    )

    def __str__(self):
        return f'{self.item_catalogo.nome} ({self.quantidade}x)'

    @staticmethod
    def sem_troca_encaminhada(queryset):
        """Tira os itens cuja ficha nova o colaborador já devolveu assinada."""
        return queryset.exclude(substituido_por__status__in=FichaEPI.STATUS_ASSINADA)

    @property
    def troca_encaminhada(self):
        return self.substituido_por_id is not None and self.substituido_por.status in FichaEPI.STATUS_ASSINADA

    @classmethod
    def com_aviso_de_troca(cls):
        """Troca vencida (hoje inclusive) de EPI com o aviso automático ligado no catálogo.

        Desligado não troca EPI, devolve: esse cai em "Devolução pendente".
        """
        return cls.sem_troca_encaminhada(cls.objects.filter(
            item_catalogo__avisar_troca=True, devolvido=False,
            data_vencimento__isnull=False, data_vencimento__lte=timezone.now().date(),
        ).exclude(ficha__funcionario__status='inativo'))

    def texto_aviso_troca(self):
        return f'EPI {self.item_catalogo.nome} do funcionário {self.ficha.funcionario.nome} está vencido.'


class OcorrenciaEPI(models.Model):
    funcionario = models.ForeignKey(Funcionario, on_delete=models.PROTECT, related_name='ocorrencias_epi')
    tecnico = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name='ocorrencias_epi_registradas'
    )
    data_ocorrencia = models.DateField()
    descricao = models.TextField(help_text='Ex: "Encontrado sem óculos de proteção na linha de produção."')
    item_catalogo = models.ForeignKey(
        ItemCatalogoEPI, on_delete=models.SET_NULL, null=True, blank=True,
        help_text='Qual EPI estava em falta ou sendo usado incorretamente, se aplicável.'
    )
    foto = models.ImageField(upload_to='epi/ocorrencias/', null=True, blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)

    # Aviso: só informa colaborador e gestor, sem consequência. Advertência:
    # vai para o gestor aprovar e depois para o RH confirmar (28/12/2026); só
    # então o colaborador perde assiduidade e vale-alimentação no mês do
    # registro (ver folha.services.calcular_ponto).
    TIPO_CHOICES = [
        ('aviso', 'Apenas aviso'),
        ('advertencia', 'Advertência'),
    ]
    STATUS_ADVERTENCIA_CHOICES = [
        ('pendente_gestor', 'Aguardando aprovação do gestor'),
        ('pendente_rh', 'Aguardando confirmação do RH'),
        ('aprovada', 'Advertência aplicada'),
        ('recusada', 'Recusada'),
    ]
    tipo = models.CharField(max_length=12, choices=TIPO_CHOICES, default='aviso')
    status_advertencia = models.CharField(max_length=16, choices=STATUS_ADVERTENCIA_CHOICES, blank=True)
    decidido_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    decidido_em = models.DateTimeField(null=True, blank=True)
    motivo_recusa = models.TextField(blank=True)
    # `decidido_por` é o gestor; aqui, quem do RH/DP confirmou ou recusou depois dele.
    analisado_rh_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    analisado_rh_em = models.DateTimeField(null=True, blank=True)

    # Termo de advertência: gerado quando o RH confirma; o colaborador
    # assina e a Segurança do Trabalho/RH valida (mesmo ciclo da ficha de EPI).
    STATUS_ASSINATURA_CHOICES = [
        ('aguardando_assinatura', 'Aguardando assinatura do colaborador'),
        ('em_validacao', 'Assinada, aguardando validação'),
        ('assinada', 'Assinatura validada'),
    ]
    status_assinatura = models.CharField(max_length=25, choices=STATUS_ASSINATURA_CHOICES, blank=True)
    arquivo_advertencia = models.FileField(upload_to='epi/advertencias/', null=True, blank=True)
    arquivo_advertencia_assinado = models.FileField(upload_to='epi/advertencias/assinadas/', null=True, blank=True)
    motivo_rejeicao_assinatura = models.TextField(blank=True)
    assinatura_validada_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    assinatura_validada_em = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f'Ocorrência — {self.funcionario.nome} ({self.data_ocorrencia})'

    @property
    def advertencia_aplicada(self):
        return self.tipo == 'advertencia' and self.status_advertencia == 'aprovada'

    @property
    def situacao_advertencia(self):
        if self.status_advertencia == 'recusada':
            return 'Recusada pelo RH' if self.analisado_rh_em else 'Recusada pelo gestor'
        return self.get_status_advertencia_display()

    @property
    def mes_da_perda(self):
        """Advertência aprovada tira assiduidade e V.A do mês em que a ocorrência foi REGISTRADA (decisão de 18/11/2026)."""
        return timezone.localtime(self.criado_em).date().replace(day=1)

    @staticmethod
    def gestores_que_aprovam(funcionario):
        """
        Quem aprova a advertência: o gestor que tem o colaborador na equipe
        (`Usuario.equipe`). Gestor não está na equipe de ninguém, então
        advertência para gestor não tem quem aprove.
        """
        if funcionario.setor_id is None or Usuario.objects.filter(funcionario=funcionario, papel='gestor').exists():
            return User.objects.none()
        return User.objects.filter(
            models.Q(usuario__funcionario__setor_id=funcionario.setor_id)
            | models.Q(usuario__funcionario__setores_gerenciados=funcionario.setor_id),
            usuario__papel='gestor', is_active=True,
        ).exclude(usuario__funcionario=funcionario).distinct()

    @classmethod
    def visiveis_ao_colaborador(cls, funcionario):
        """O colaborador vê os avisos e as advertências aplicadas (a pendente e a recusada, não)."""
        return cls.objects.filter(funcionario=funcionario).filter(
            models.Q(tipo='aviso') | models.Q(tipo='advertencia', status_advertencia='aprovada')
        )


class SolicitacaoTrocaEPI(models.Model):
    """Pedido do colaborador para trocar um EPI que ficou inutilizado antes da data de troca.

    Confirmar baixa o item antigo e gera uma ficha nova (a entrega do substituto,
    que o colaborador assina como qualquer ficha). Um pedido em aberto por item,
    conferido no código: o MySQL ignora UniqueConstraint condicional.
    """
    STATUS_CHOICES = [
        ('pendente', 'Aguardando análise'),
        ('aprovada', 'Troca confirmada'),
        ('recusada', 'Troca recusada'),
    ]

    item = models.ForeignKey(ItemEPI, on_delete=models.CASCADE, related_name='solicitacoes_troca')
    funcionario = models.ForeignKey(Funcionario, on_delete=models.CASCADE, related_name='solicitacoes_troca_epi')
    motivo = models.TextField(help_text='O que aconteceu com o EPI.')
    foto = models.ImageField(upload_to='epi/trocas/', null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pendente')
    criada_em = models.DateTimeField(auto_now_add=True)

    respondida_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    respondida_em = models.DateTimeField(null=True, blank=True)
    motivo_recusa = models.TextField(blank=True)
    nova_ficha = models.ForeignKey(
        FichaEPI, on_delete=models.SET_NULL, null=True, blank=True, related_name='trocas_atendidas',
        help_text='Ficha da entrega do EPI substituto.',
    )

    class Meta:
        ordering = ['-criada_em']

    def __str__(self):
        return f'Troca de {self.item.item_catalogo.nome} — {self.funcionario.nome}'


class MatrizEpiSetor(models.Model):
    """EPIs obrigatórios de um setor: pré-preenchem a ficha de entrega de quem é desse setor."""
    setor = models.ForeignKey(Setor, on_delete=models.CASCADE, related_name='matriz_epi')
    item_catalogo = models.ForeignKey(ItemCatalogoEPI, on_delete=models.PROTECT, related_name='matriz_setores')
    quantidade_padrao = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['setor', 'item_catalogo'], name='unico_item_por_setor_na_matriz')
        ]
        ordering = ['setor__nome', 'item_catalogo__nome']

    def __str__(self):
        return f'{self.setor.nome} — {self.item_catalogo.nome}'


class SolicitacaoSenha(models.Model):
    """Pedido de nova senha feito na tela de login ("Recuperar acesso").

    Não troca senha nenhuma: só avisa o RH/DP, que gera a nova senha provisória
    pela ficha do funcionário. Gerar a senha fecha os pedidos em aberto dele.
    Um pedido em aberto por usuário -- conferido no código, já que o MySQL
    ignora UniqueConstraint condicional.
    """
    usuario = models.ForeignKey(Usuario, on_delete=models.CASCADE, related_name='solicitacoes_senha')
    criada_em = models.DateTimeField(auto_now_add=True)
    atendida_em = models.DateTimeField(null=True, blank=True)
    atendida_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        ordering = ['-criada_em']

    def __str__(self):
        return f'Nova senha — {self.usuario.funcionario.nome} ({self.criada_em:%d/%m/%Y})'

    @classmethod
    def pendentes(cls):
        return cls.objects.filter(atendida_em__isnull=True)


class InscricaoPush(models.Model):
    """Um aparelho (navegador/PWA) inscrito para receber notificações push.

    O mesmo endpoint é sempre um aparelho só: se outra pessoa entra no
    aparelho compartilhado, a inscrição passa para ela (ver pwa_views) e o
    logout desfaz o vínculo, para ninguém receber aviso do outro.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='inscricoes_push')
    endpoint = models.CharField(max_length=500, unique=True)
    p256dh = models.CharField(max_length=200)
    auth = models.CharField(max_length=100)
    navegador = models.CharField(max_length=300, blank=True)
    criada_em = models.DateTimeField(auto_now_add=True)
    atualizada_em = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'Push — {self.user.username} ({self.navegador[:40]})'
