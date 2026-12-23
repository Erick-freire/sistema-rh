"""Aba Justificativas do fechamento: afastamento, férias, licença, suspensão, curso... em massa."""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from funcionarios.models import Funcionario, Usuario
from ponto import espelho_pdf
from ponto.calculos import calcular_periodo, situacao_do_dia
from ponto.models import FuncionarioJornada

from . import services
from .models import Fechamento, Justificativa, PeriodoJustificado
from .tests import AGOSTO, BaseFolhaTestCase, _bater, _horario_util


def _justificativa(nome='Férias coletivas', *periodos):
    """`periodos`: (funcionario, início, fim)."""
    justificativa = Justificativa.objects.create(nome=nome)
    for funcionario, inicio, fim in periodos:
        PeriodoJustificado.objects.create(
            justificativa=justificativa, funcionario=funcionario, data_inicio=inicio, data_fim=fim,
        )
    return justificativa


# A Ana (BaseFolhaTestCase) trabalha de segunda a sexta e em agosto/2026 só bateu
# no dia 03: os outros 20 dias úteis do mês são Dia Falta.

class JustificativaNoCalculoTests(BaseFolhaTestCase):
    def test_ferias_abonam_os_dias(self):
        _justificativa('Férias coletivas', (self.ana, date(2026, 8, 10), date(2026, 8, 14)))

        resultado = calcular_periodo(self.ana, date(2026, 8, 10), date(2026, 8, 14))

        for dia in resultado['dias']:
            self.assertFalse(dia['dia_falta'])
            self.assertEqual(dia['segundos_esperados'], 0)
            self.assertEqual(situacao_do_dia(dia, date(2026, 11, 24)), ('Férias coletivas', 'inativo', False))
        self.assertEqual(resultado['totais']['dias_falta'], 0)
        self.assertFalse(resultado['totais']['perdeu_assiduidade'])

    def test_fechamento_conta_so_as_faltas_fora_da_justificativa(self):
        _justificativa('Afastamento INSS', (self.ana, date(2026, 8, 10), date(2026, 8, 14)))

        valores = services.calcular_ponto(self.ana, AGOSTO)['valores']

        self.assertEqual(valores['faltas_dias'], 15)  # 20 - os 5 dias úteis justificados

    def test_mes_todo_justificado_mantem_assiduidade_e_va(self):
        _justificativa('Licença maternidade', (self.ana, date(2026, 8, 4), date(2026, 8, 31)))

        valores = services.calcular_ponto(self.ana, AGOSTO)['valores']

        self.assertEqual(valores['faltas_dias'], 0)
        self.assertTrue(valores['assiduidade'])
        self.assertTrue(valores['vale_alimentacao'])

    def test_suspensao_mostra_o_rotulo_mas_continua_descontando(self):
        _justificativa('Suspensões 2026', (self.ana, date(2026, 8, 10), date(2026, 8, 11)))

        resultado = calcular_periodo(self.ana, date(2026, 8, 10), date(2026, 8, 11))

        for dia in resultado['dias']:
            self.assertTrue(dia['dia_falta'])
            self.assertEqual(situacao_do_dia(dia, date(2026, 11, 24)), ('Suspensões 2026', 'rejeitado', False))
        self.assertEqual(services.calcular_ponto(self.ana, AGOSTO)['valores']['faltas_dias'], 20)
        self.assertFalse(services.calcular_ponto(self.ana, AGOSTO)['valores']['assiduidade'])

    def test_so_o_nome_com_suspensao_desconta(self):
        for nome, abona in (
            ('Suspensão disciplinar', False), ('SUSPENSAO', False), ('Suspensões 2026', False),
            ('Férias coletivas', True), ('Curso NR-35', True), ('Afastamento INSS', True),
        ):
            self.assertEqual(Justificativa(nome=nome).abona, abona, nome)

    def test_justificativa_com_meio_periodo_trabalhado_nao_gera_extra(self):
        # Quem trabalhou 4h num dia justificado fica com as 4h trabalhadas e o resto abonado: sem extra nem falta.
        _justificativa('Curso NR-35', (self.ana, date(2026, 8, 11), date(2026, 8, 11)))
        _bater(self.ana, self.equipamento, date(2026, 8, 11), '08:00', '12:00')

        resultado = calcular_periodo(self.ana, date(2026, 8, 11), date(2026, 8, 11))

        dia = resultado['dias'][0]
        self.assertEqual(dia['segundos_trabalhados'], 4 * 3600)
        self.assertEqual(dia['saldo_segundos'], 0)
        self.assertEqual(dia['segundos_normais'], 4 * 3600)
        self.assertEqual(resultado['totais']['extra_50_segundos'], 0)
        self.assertEqual(resultado['totais']['falta_segundos'], 0)

    def test_suspensao_com_horas_trabalhadas_continua_com_a_jornada(self):
        _justificativa('Suspensão disciplinar', (self.ana, date(2026, 8, 11), date(2026, 8, 11)))
        _bater(self.ana, self.equipamento, date(2026, 8, 11), '08:00', '12:00')

        dia = calcular_periodo(self.ana, date(2026, 8, 11), date(2026, 8, 11))['dias'][0]

        self.assertEqual(dia['saldo_segundos'], -4 * 3600)

    def test_espelho_mostra_o_nome(self):
        _justificativa('Greve dos ônibus', (self.ana, date(2026, 8, 10), date(2026, 8, 10)))

        dia = calcular_periodo(self.ana, date(2026, 8, 10), date(2026, 8, 10))['dias'][0]

        self.assertEqual(situacao_do_dia(dia, date(2026, 11, 24))[0], 'Greve dos ônibus')

    def test_pdf_do_espelho_mostra_a_justificativa(self):
        _justificativa('Férias coletivas', (self.ana, date(2026, 8, 10), date(2026, 8, 10)))

        dados = espelho_pdf.dados_do_espelho(self.ana, date(2026, 8, 10), date(2026, 8, 10))

        self.assertEqual(dados['dias'][0]['observacao'], 'Férias coletivas')
        self.assertTrue(dados['dias'][0]['destaque'])


class PeriodoJustificadoTests(BaseFolhaTestCase):
    def test_periodos_da_mesma_pessoa_nao_se_cruzam(self):
        _justificativa('Férias', (self.ana, date(2026, 8, 10), date(2026, 8, 14)))
        outra = Justificativa.objects.create(nome='Afastamento')

        with self.assertRaisesMessage(ValidationError, 'Já tem Férias de 10/08/2026 a 14/08/2026'):
            PeriodoJustificado(
                justificativa=outra, funcionario=self.ana, data_inicio=date(2026, 8, 14), data_fim=date(2026, 8, 20),
            ).full_clean()
        # Encostado, sem cruzar, pode.
        PeriodoJustificado(
            justificativa=outra, funcionario=self.ana, data_inicio=date(2026, 8, 15), data_fim=date(2026, 8, 20),
        ).full_clean()

    def test_fim_antes_do_inicio(self):
        justificativa = Justificativa.objects.create(nome='Férias')
        with self.assertRaises(ValidationError):
            PeriodoJustificado(
                justificativa=justificativa, funcionario=self.ana, data_inicio=date(2026, 8, 14), data_fim=date(2026, 8, 10),
            ).full_clean()


class JustificativaViewsTests(BaseFolhaTestCase):
    def setUp(self):
        super().setUp()
        # Em admissão: fica fora do fechamento e da lista de quem colocar (só ativo entra).
        rh = Funcionario.objects.create(
            nome='Rh Teste', matricula='9999', cargo='RH', setor=self.setor, cpf='99999999999', status='em_validacao',
        )
        self.user_rh = User.objects.create_user(username='rhteste', password='senha123')
        Usuario.objects.create(user=self.user_rh, funcionario=rh, papel='rh')
        self.client.force_login(self.user_rh)
        self.bruno = Funcionario.objects.create(
            nome='Bruno Lima', matricula='1500', cargo='Auxiliar', setor=self.setor, cpf='22222222222',
            salario=Decimal('1000.00'),
        )
        FuncionarioJornada.objects.create(funcionario=self.bruno, data_inicio=date(2026, 7, 1), horario=_horario_util(7002))
        self.justificativa = Justificativa.objects.create(nome='Férias coletivas')

    def _colocar(self, *funcionarios, de='2026-08-10', ate='2026-08-14'):
        return self.client.post(
            reverse('folha:colocar_na_justificativa', args=[self.justificativa.id]),
            {'funcionario': [f.id for f in funcionarios], 'data_inicio': de, 'data_fim': ate},
        )

    def _periodos(self, **dados):
        return self.client.post(reverse('folha:periodos_da_justificativa', args=[self.justificativa.id]), dados)

    def _periodo(self, funcionario, de=date(2026, 8, 10), ate=date(2026, 8, 14)):
        return PeriodoJustificado.objects.create(
            justificativa=self.justificativa, funcionario=funcionario, data_inicio=de, data_fim=ate,
        )

    def test_gestor_e_colaborador_nao_acessam(self):
        for papel in ('gestor', 'colaborador'):
            user = User.objects.create_user(username=papel, password='senha123')
            Usuario.objects.create(user=user, funcionario=self.bruno if papel == 'gestor' else self.ana, papel=papel)
            self.client.force_login(user)
            for url in (reverse('folha:justificativas'), reverse('folha:justificativa', args=[self.justificativa.id])):
                self.assertRedirects(self.client.get(url), reverse('dashboard'), fetch_redirect_response=False)
            self._colocar(self.ana)
            self.assertFalse(PeriodoJustificado.objects.exists())

    def test_aba_no_menu_do_fechamento(self):
        resposta = self.client.get(reverse('folha:listar'))

        self.assertContains(resposta, reverse('folha:justificativas'))

    def test_criar_abre_a_tabela(self):
        resposta = self.client.post(reverse('folha:justificativas'), {'nome': '  Afastamento   INSS '})

        criada = Justificativa.objects.get(nome='Afastamento INSS')
        self.assertRedirects(resposta, reverse('folha:justificativa', args=[criada.id]))

    def test_criar_pede_so_o_nome(self):
        pagina = self.client.get(reverse('folha:justificativas'))

        self.assertContains(pagina, 'name="nome"')
        self.assertNotContains(pagina, 'name="tipo"')
        self.assertNotContains(pagina, 'name="observacao"')

    def test_lista_mostra_as_justificativas(self):
        hoje = timezone.localdate()
        self._periodo(self.ana, de=hoje, ate=hoje + timedelta(days=4))

        resposta = self.client.get(reverse('folha:justificativas'))

        self.assertContains(resposta, 'Férias coletivas')
        self.assertContains(resposta, f'{hoje:%d/%m/%Y} a {hoje + timedelta(days=4):%d/%m/%Y}')
        self.assertContains(resposta, '1 em vigor hoje')

    def test_nunca_se_encerra(self):
        # Todos os dias já passaram: a justificativa continua na lista, sem ninguém no momento.
        self._periodo(self.ana)

        resposta = self.client.get(reverse('folha:justificativas'))

        self.assertContains(resposta, 'Férias coletivas')
        self.assertContains(resposta, 'Ninguém no momento')
        self.assertNotContains(resposta, 'Encerradas')

    def test_quem_passou_do_ultimo_dia_sai_da_tabela(self):
        hoje = timezone.localdate()
        passado = self._periodo(self.ana)
        vigente = self._periodo(self.bruno, de=hoje - timedelta(days=2), ate=hoje)

        pagina = self.client.get(reverse('folha:justificativa', args=[self.justificativa.id]))

        self.assertContains(pagina, 'Pessoas e dias (1)')
        self.assertContains(pagina, f'name="periodo" value="{vigente.id}"')
        self.assertNotContains(pagina, f'name="periodo" value="{passado.id}"')
        self.assertNotContains(pagina, f'inicio_{passado.id}')
        # Os dias continuam valendo no espelho.
        self.assertTrue(PeriodoJustificado.objects.filter(id=passado.id).exists())
        self.assertEqual(
            situacao_do_dia(calcular_periodo(self.ana, date(2026, 8, 10), date(2026, 8, 10))['dias'][0], hoje)[0],
            'Férias coletivas',
        )

    def test_busca_por_nome_ao_lado_do_titulo_e_sem_caixa_nome_e_tipo(self):
        hoje = timezone.localdate()
        self._periodo(self.ana, de=hoje, ate=hoje)

        pagina = self.client.get(reverse('folha:justificativa', args=[self.justificativa.id]))

        self.assertContains(pagina, 'data-busca-tabela')
        self.assertNotContains(pagina, 'Nome e tipo')
        self.assertNotContains(pagina, 'name="tipo"')

    def test_colocar_em_massa(self):
        resposta = self._colocar(self.ana, self.bruno)

        self.assertRedirects(resposta, reverse('folha:justificativa', args=[self.justificativa.id]))
        periodos = PeriodoJustificado.objects.filter(justificativa=self.justificativa)
        self.assertEqual({p.funcionario for p in periodos}, {self.ana, self.bruno})
        for periodo in periodos:
            self.assertEqual((periodo.data_inicio, periodo.data_fim), (date(2026, 8, 10), date(2026, 8, 14)))
            self.assertEqual(periodo.lancado_por, self.user_rh)
        # Agosto já passou: os dois saem da tabela sozinhos (e não aparecem mais na tela).
        tabela = self.client.get(reverse('folha:justificativa', args=[self.justificativa.id]))
        self.assertContains(tabela, 'Pessoas e dias (0)')
        for periodo in periodos:
            self.assertNotContains(tabela, f'name="periodo" value="{periodo.id}"')
            self.assertTrue(PeriodoJustificado.objects.filter(id=periodo.id).exists())

    def test_colocar_com_dias_por_vir_aparece_na_tabela(self):
        inicio = timezone.localdate() + timedelta(days=1)
        self._colocar(self.ana, de=inicio.isoformat(), ate=(inicio + timedelta(days=2)).isoformat())

        periodo = PeriodoJustificado.objects.get(justificativa=self.justificativa)
        tabela = self.client.get(reverse('folha:justificativa', args=[self.justificativa.id]))
        self.assertContains(tabela, f'name="inicio_{periodo.id}" value="{inicio:%Y-%m-%d}"')

    def _colocar_dias(self, *funcionarios, dias):
        return self.client.post(
            reverse('folha:colocar_na_justificativa', args=[self.justificativa.id]),
            {'funcionario': [f.id for f in funcionarios], 'modo': 'dias', 'dias': dias},
        )

    def test_colocar_dias_soltos(self):
        # Curso do aprendiz: dias sem sequência; os seguidos (11 e 12) viram uma linha só.
        resposta = self._colocar_dias(self.ana, self.bruno, dias=['2026-08-18', '2026-08-11', '2026-08-12', '2026-08-25'])

        for funcionario in (self.ana, self.bruno):
            self.assertEqual(self._datas(self.justificativa, funcionario), [
                (date(2026, 8, 11), date(2026, 8, 12)),
                (date(2026, 8, 18), date(2026, 8, 18)),
                (date(2026, 8, 25), date(2026, 8, 25)),
            ])
        mensagens = [str(m) for m in get_messages(resposta.wsgi_request)]
        self.assertIn('em 11/08/2026 a 12/08/2026, 18/08/2026, 25/08/2026', mensagens[0])
        dia = calcular_periodo(self.ana, date(2026, 8, 18), date(2026, 8, 18))['dias'][0]
        self.assertEqual(situacao_do_dia(dia, date(2026, 11, 24))[0], 'Férias coletivas')
        self.assertTrue(calcular_periodo(self.ana, date(2026, 8, 19), date(2026, 8, 19))['dias'][0]['dia_falta'])

    def _dias_por_vir(self, *deslocamentos):
        hoje = timezone.localdate()
        return [(hoje + timedelta(days=n)).isoformat() for n in deslocamentos]

    def test_quem_foi_por_dias_aparece_uma_vez_e_os_dias_ficam_no_olho(self):
        self._colocar_dias(self.ana, dias=self._dias_por_vir(1, 2, 8, 13, 14))
        periodos = list(PeriodoJustificado.objects.filter(funcionario=self.ana).order_by('data_inicio'))
        self.assertEqual(len(periodos), 3)
        self.assertTrue(all(periodo.por_dias for periodo in periodos))

        pagina = self.client.get(reverse('folha:justificativa', args=[self.justificativa.id]))

        self.assertContains(pagina, 'Pessoas e dias (1)')
        self.assertContains(pagina, 'name="periodo" value="%s"' % ','.join(str(p.id) for p in periodos))
        self.assertNotContains(pagina, f'name="inicio_{periodos[0].id}"')
        hoje = timezone.localdate()
        dias = ','.join(f'{hoje + timedelta(days=n):%d/%m/%Y}' for n in (1, 2, 8, 13, 14))
        self.assertContains(pagina, f'data-ver-dias="{dias}"')

    def test_periodo_continua_com_de_e_ate(self):
        self._colocar(self.bruno, de=self._dias_por_vir(1)[0], ate=self._dias_por_vir(3)[0])
        periodo = PeriodoJustificado.objects.get(funcionario=self.bruno)
        self.assertFalse(periodo.por_dias)

        pagina = self.client.get(reverse('folha:justificativa', args=[self.justificativa.id]))

        self.assertContains(pagina, f'name="inicio_{periodo.id}"')
        self.assertNotContains(pagina, 'data-ver-dias="')

    def test_retirar_a_linha_de_dias_tira_todos_os_dias(self):
        self._colocar_dias(self.ana, dias=self._dias_por_vir(1, 5, 9))
        ids = ','.join(str(i) for i in PeriodoJustificado.objects.values_list('id', flat=True))

        self._periodos(acao='retirar', periodo=[ids])

        self.assertFalse(PeriodoJustificado.objects.exists())

    def test_aplicar_datas_nao_mexe_em_quem_foi_por_dias(self):
        self._colocar_dias(self.ana, dias=self._dias_por_vir(1, 5))
        antes = self._datas(self.justificativa, self.ana)
        ids = ','.join(str(i) for i in PeriodoJustificado.objects.values_list('id', flat=True))

        self._periodos(acao='aplicar', periodo=[ids], aplicar_inicio='', aplicar_fim=self._dias_por_vir(20)[0])

        self.assertEqual(self._datas(self.justificativa, self.ana), antes)
        pagina = self.client.get(reverse('folha:justificativa', args=[self.justificativa.id]))
        self.assertContains(pagina, 'foi colocado(a) por dias')

    def test_colocar_dias_sem_dia_ou_com_dia_invalido_nao_grava(self):
        self._colocar_dias(self.ana, dias=[])
        self._colocar_dias(self.ana, dias=['2026-08-11', 'xyz'])

        self.assertFalse(PeriodoJustificado.objects.exists())

    def test_colocar_dias_em_mes_fechado_nao_aceita(self):
        Fechamento.objects.create(competencia=AGOSTO, status='fechado')

        self._colocar_dias(self.ana, dias=['2026-09-01', '2026-08-31'])

        self.assertFalse(PeriodoJustificado.objects.exists())

    def test_tela_tem_o_modo_dias(self):
        pagina = self.client.get(reverse('folha:justificativa', args=[self.justificativa.id]))

        self.assertContains(pagina, 'name="modo" value="dias"')
        self.assertContains(pagina, 'data-calendario')

    def test_colocar_marca_para_recalcular_so_quem_mudou(self):
        fechamento = self._abrir_calculado()
        self.assertFalse(fechamento.linhas.filter(ponto_pendente=True).exists())
        self.assertEqual(fechamento.linhas.get(funcionario=self.ana).faltas_dias, 20)

        resposta = self._colocar(self.ana)

        self.assertTrue(fechamento.linhas.get(funcionario=self.ana).ponto_pendente)
        self.assertFalse(fechamento.linhas.get(funcionario=self.bruno).ponto_pendente)
        mensagens = [str(m) for m in get_messages(resposta.wsgi_request)]
        self.assertIn('fechamento de agosto/2026 recalcula', mensagens[0])
        services.calcular_pendentes(fechamento)
        self.assertEqual(fechamento.linhas.get(funcionario=self.ana).faltas_dias, 15)

    def _datas(self, justificativa, funcionario):
        return list(
            PeriodoJustificado.objects.filter(justificativa=justificativa, funcionario=funcionario)
            .order_by('data_inicio').values_list('data_inicio', 'data_fim')
        )

    def test_colocar_passa_por_cima_de_outra_justificativa(self):
        inss = _justificativa('Afastamento INSS', (self.ana, date(2026, 8, 12), date(2026, 8, 20)))
        fechamento = self._abrir_calculado()

        resposta = self._colocar(self.ana, self.bruno)

        # Os dois entram; o afastamento da Ana perde os dias 12 a 14.
        self.assertEqual(self._datas(self.justificativa, self.ana), [(date(2026, 8, 10), date(2026, 8, 14))])
        self.assertEqual(self._datas(self.justificativa, self.bruno), [(date(2026, 8, 10), date(2026, 8, 14))])
        self.assertEqual(self._datas(inss, self.ana), [(date(2026, 8, 15), date(2026, 8, 20))])
        dia = calcular_periodo(self.ana, date(2026, 8, 12), date(2026, 8, 12))['dias'][0]
        self.assertEqual(situacao_do_dia(dia, date(2026, 11, 24))[0], 'Férias coletivas')
        self.assertTrue(fechamento.linhas.get(funcionario=self.ana).ponto_pendente)
        mensagens = [str(m) for m in get_messages(resposta.wsgi_request)]
        self.assertIn('1 período(s) de outra justificativa deram lugar a esta', mensagens[0])
        # O que mudou fica na página (o aviso some sozinho) e sai na visita seguinte.
        pagina = self.client.get(reverse('folha:justificativa', args=[self.justificativa.id]))
        self.assertContains(
            pagina, 'Ana Souza: Afastamento INSS agora vai de 15/08/2026 a 20/08/2026 (era 12/08/2026 a 20/08/2026).',
        )
        pagina = self.client.get(reverse('folha:justificativa', args=[self.justificativa.id]))
        self.assertNotContains(pagina, 'agora vai de')

    def test_colocar_por_cima_de_todos_os_dias_tira_da_outra(self):
        inss = _justificativa('Afastamento INSS', (self.ana, date(2026, 8, 11), date(2026, 8, 13)))

        self._colocar(self.ana)

        self.assertEqual(self._datas(inss, self.ana), [])
        pagina = self.client.get(reverse('folha:justificativa', args=[self.justificativa.id]))
        self.assertContains(pagina, 'Ana Souza saiu de Afastamento INSS (11/08/2026 a 13/08/2026).')

    def test_colocar_no_meio_divide_a_outra_em_duas_partes(self):
        # A outra começa em julho, com a folha de julho já fechada: os dias de julho não mudam, então pode.
        Fechamento.objects.create(competencia=date(2026, 7, 1), status='fechado')
        inss = _justificativa('Afastamento INSS', (self.ana, date(2026, 7, 20), date(2026, 8, 31)))

        self._colocar(self.ana)

        self.assertEqual(self._datas(inss, self.ana), [
            (date(2026, 7, 20), date(2026, 8, 9)), (date(2026, 8, 15), date(2026, 8, 31)),
        ])
        self.assertEqual(self._datas(self.justificativa, self.ana), [(date(2026, 8, 10), date(2026, 8, 14))])

    def test_colocar_de_novo_na_mesma_junta_os_periodos(self):
        self._periodo(self.ana, de=date(2026, 8, 10), ate=date(2026, 8, 14))

        self._colocar(self.ana, de='2026-08-12', ate='2026-08-20')

        self.assertEqual(self._datas(self.justificativa, self.ana), [(date(2026, 8, 10), date(2026, 8, 20))])

    def test_mudar_datas_na_tabela_tambem_passa_por_cima(self):
        periodo = self._periodo(self.ana)
        inss = _justificativa('Afastamento INSS', (self.ana, date(2026, 8, 17), date(2026, 8, 31)))

        self._periodos(**{'acao': 'salvar', f'inicio_{periodo.id}': '2026-08-10', f'fim_{periodo.id}': '2026-08-20'})

        self.assertEqual(self._datas(self.justificativa, self.ana), [(date(2026, 8, 10), date(2026, 8, 20))])
        self.assertEqual(self._datas(inss, self.ana), [(date(2026, 8, 21), date(2026, 8, 31))])

    def test_aplicar_em_duas_linhas_da_mesma_pessoa_vira_uma(self):
        primeira = self._periodo(self.ana, de=date(2026, 8, 3), ate=date(2026, 8, 4))
        segunda = self._periodo(self.ana, de=date(2026, 8, 10), ate=date(2026, 8, 11))

        self._periodos(acao='aplicar', periodo=[primeira.id, segunda.id], aplicar_inicio='', aplicar_fim='2026-08-20')

        self.assertEqual(self._datas(self.justificativa, self.ana), [(date(2026, 8, 3), date(2026, 8, 20))])

    def test_lista_de_quem_colocar_mostra_a_outra_justificativa(self):
        inicio = timezone.localdate() + timedelta(days=20)
        fim = inicio + timedelta(days=14)
        _justificativa('Férias de fim de ano', (self.ana, inicio, fim))

        pagina = self.client.get(reverse('folha:justificativa', args=[self.justificativa.id]))

        self.assertContains(pagina, f'tem Férias de fim de ano ({inicio:%d/%m/%Y} a {fim:%d/%m/%Y})')

    def test_mes_com_folha_fechada_nao_aceita(self):
        Fechamento.objects.create(competencia=AGOSTO, status='fechado')

        self._colocar(self.ana)

        self.assertFalse(PeriodoJustificado.objects.exists())

    def test_salvar_datas_da_tabela(self):
        periodo_ana, periodo_bruno = self._periodo(self.ana), self._periodo(self.bruno)

        self._periodos(**{
            'acao': 'salvar',
            f'inicio_{periodo_ana.id}': '2026-08-10', f'fim_{periodo_ana.id}': '2026-08-20',
            f'inicio_{periodo_bruno.id}': '2026-08-10', f'fim_{periodo_bruno.id}': '2026-08-14',
        })

        periodo_ana.refresh_from_db()
        periodo_bruno.refresh_from_db()
        self.assertEqual(periodo_ana.data_fim, date(2026, 8, 20))
        self.assertEqual(periodo_bruno.data_fim, date(2026, 8, 14))

    def test_salvar_com_fim_antes_do_inicio_nao_grava(self):
        periodo = self._periodo(self.ana)

        self._periodos(**{'acao': 'salvar', f'inicio_{periodo.id}': '2026-08-10', f'fim_{periodo.id}': '2026-08-01'})

        periodo.refresh_from_db()
        self.assertEqual(periodo.data_fim, date(2026, 8, 14))

    def test_aplicar_so_o_fim_nas_marcadas(self):
        periodo_ana = self._periodo(self.ana, de=date(2026, 8, 10))
        periodo_bruno = self._periodo(self.bruno, de=date(2026, 8, 12))

        self._periodos(acao='aplicar', periodo=[periodo_ana.id, periodo_bruno.id], aplicar_inicio='', aplicar_fim='2026-08-31')

        periodo_ana.refresh_from_db()
        periodo_bruno.refresh_from_db()
        self.assertEqual((periodo_ana.data_inicio, periodo_ana.data_fim), (date(2026, 8, 10), date(2026, 8, 31)))
        self.assertEqual((periodo_bruno.data_inicio, periodo_bruno.data_fim), (date(2026, 8, 12), date(2026, 8, 31)))

    def test_retirar_as_marcadas(self):
        fechamento = self._abrir_calculado()
        periodo_ana, periodo_bruno = self._periodo(self.ana), self._periodo(self.bruno)

        self._periodos(acao='retirar', periodo=[periodo_ana.id])

        self.assertEqual(list(PeriodoJustificado.objects.all()), [periodo_bruno])
        self.assertTrue(fechamento.linhas.get(funcionario=self.ana).ponto_pendente)

    def test_retirar_em_mes_fechado_nao_retira(self):
        periodo = self._periodo(self.ana)
        Fechamento.objects.create(competencia=AGOSTO, status='fechado')

        self._periodos(acao='retirar', periodo=[periodo.id])

        self.assertTrue(PeriodoJustificado.objects.filter(id=periodo.id).exists())

    def test_linha_em_mes_fechado_fica_travada_na_tabela(self):
        hoje = timezone.localdate()
        self._periodo(self.ana, de=hoje, ate=hoje)
        Fechamento.objects.create(competencia=hoje.replace(day=1), status='fechado')

        pagina = self.client.get(reverse('folha:justificativa', args=[self.justificativa.id]))

        self.assertContains(pagina, 'folha fechada')

    def test_nome_e_tipo_nao_se_editam_mais(self):
        self.client.post(
            reverse('folha:justificativa', args=[self.justificativa.id]), {'nome': 'Suspensões'},
        )

        self.justificativa.refresh_from_db()
        self.assertEqual(self.justificativa.nome, 'Férias coletivas')

    def test_excluir(self):
        self._periodo(self.ana)

        resposta = self.client.post(reverse('folha:excluir_justificativa', args=[self.justificativa.id]))

        self.assertRedirects(resposta, reverse('folha:justificativas'))
        self.assertFalse(Justificativa.objects.exists())
        self.assertFalse(PeriodoJustificado.objects.exists())

    def test_excluir_guarda_os_dias_de_mes_fechado(self):
        fechada = self._periodo(self.ana)  # agosto
        aberta = self._periodo(self.bruno, de=date(2026, 9, 1), ate=date(2026, 9, 2))
        Fechamento.objects.create(competencia=AGOSTO, status='fechado')

        resposta = self.client.post(reverse('folha:excluir_justificativa', args=[self.justificativa.id]))

        self.assertRedirects(resposta, reverse('folha:justificativas'))
        self.justificativa.refresh_from_db()
        self.assertIsNotNone(self.justificativa.excluida_em)
        self.assertEqual(list(PeriodoJustificado.objects.all()), [fechada])
        self.assertFalse(PeriodoJustificado.objects.filter(id=aberta.id).exists())
        # Some da aba, mas o espelho de agosto continua igual.
        lista = self.client.get(reverse('folha:justificativas'))
        self.assertNotContains(lista, reverse('folha:justificativa', args=[self.justificativa.id]))
        self.assertEqual(self.client.get(reverse('folha:justificativa', args=[self.justificativa.id])).status_code, 404)
        dia = calcular_periodo(self.ana, date(2026, 8, 10), date(2026, 8, 10))['dias'][0]
        self.assertEqual(situacao_do_dia(dia, date(2026, 11, 24))[0], 'Férias coletivas')

    def test_excluir_com_linha_entre_mes_fechado_e_aberto_e_recusado(self):
        self._periodo(self.ana, de=date(2026, 8, 28), ate=date(2026, 9, 3))
        Fechamento.objects.create(competencia=AGOSTO, status='fechado')

        self.client.post(reverse('folha:excluir_justificativa', args=[self.justificativa.id]))

        self.justificativa.refresh_from_db()
        self.assertIsNone(self.justificativa.excluida_em)
        self.assertEqual(PeriodoJustificado.objects.count(), 1)

    def test_espelho_lista_e_rotula_os_dias(self):
        self.justificativa.nome = 'Greve dos ônibus'
        self.justificativa.save()
        self._periodo(self.ana, de=date(2026, 8, 10), ate=date(2026, 8, 10))

        resposta = self.client.get(
            reverse('ponto:listar_calculo'),
            {'funcionario': self.ana.id, 'data_inicio': '2026-08-10', 'data_fim': '2026-08-10'},
        )

        self.assertContains(resposta, reverse('folha:justificativa', args=[self.justificativa.id]))
        self.assertContains(resposta, 'placeholder="Greve dos ônibus"')


class DpColocaASiMesmoTests(BaseFolhaTestCase):
    """Justificativa é ponto: desde 03/12/2026 quem é DP/RH coloca e tira a si mesmo (regra do usuário)."""

    def setUp(self):
        super().setUp()
        self.dora = Funcionario.objects.create(nome='Dora DP', matricula='3001', cargo='DP', setor=self.setor, cpf='33333333333')
        user = User.objects.create_user(username='dora', password='senha123')
        Usuario.objects.create(user=user, funcionario=self.dora, papel='dp')
        self.client.force_login(user)
        self.justificativa = Justificativa.objects.create(nome='Férias coletivas')

    def test_aparece_e_entra(self):
        url = reverse('folha:justificativa', args=[self.justificativa.id])
        pagina = self.client.get(url)
        self.assertContains(pagina, 'name="funcionario" value="%d"' % self.dora.id)

        self.client.post(
            reverse('folha:colocar_na_justificativa', args=[self.justificativa.id]),
            {'funcionario': [self.dora.id], 'data_inicio': '2026-08-10', 'data_fim': '2026-08-14'},
        )

        self.assertTrue(PeriodoJustificado.objects.filter(funcionario=self.dora).exists())

    def test_tira_a_propria_linha(self):
        periodo = PeriodoJustificado.objects.create(
            justificativa=self.justificativa, funcionario=self.dora, data_inicio=date(2026, 8, 10), data_fim=date(2026, 8, 14),
        )

        self.client.post(
            reverse('folha:periodos_da_justificativa', args=[self.justificativa.id]), {'acao': 'retirar', 'periodo': [periodo.id]},
        )

        self.assertFalse(PeriodoJustificado.objects.filter(id=periodo.id).exists())
