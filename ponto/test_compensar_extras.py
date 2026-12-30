"""ponto/compensar_extras.py (temporário): horas extras do mês direcionadas para cobrir Dias Falta."""
from datetime import date

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import reverse

from folha.models import Fechamento, Justificativa, LinhaFechamento, PeriodoJustificado
from folha.services import calcular_ponto
from funcionarios.models import Atestado, Funcionario, Setor, Usuario

from .calculos import calcular_periodo, situacao_do_dia
from .espelho_pdf import dados_do_espelho
from .forms import TrocaDeDiaForm
from .models import CompensacaoComExtras, FuncionarioJornada, MarcacaoRelogio
from .tests import _bater_ponto, _criar_equipamento, _criar_horario_util

H = 3600
NORMAL = ('08:00', '12:00', '13:00', '17:00')
INICIO, FIM = date(2026, 8, 1), date(2026, 8, 31)
TERCA, QUARTA, QUINTA = date(2026, 8, 4), date(2026, 8, 5), date(2026, 8, 6)


class Base(TestCase):
    """Agosto/2026, 8h/dia: faltou terça e quarta; 10h extras a 50% (sábado 8) e 4h a 100% (domingo 9)."""

    def setUp(self):
        self.equipamento = _criar_equipamento()
        self.setor = Setor.objects.create(nome='Produção')
        self.bia = Funcionario.objects.create(
            nome='Bia Extra', matricula='3302', cargo='Operadora', setor=self.setor, cpf='79922222233',
        )
        FuncionarioJornada.objects.create(funcionario=self.bia, data_inicio=INICIO, horario=_criar_horario_util(4971))
        for dia in range(1, 32):
            data = date(2026, 8, dia)
            if data.weekday() < 5 and data not in (TERCA, QUARTA):
                _bater_ponto(self.bia, self.equipamento, data, *NORMAL)
        _bater_ponto(self.bia, self.equipamento, date(2026, 8, 8), '07:00', '12:00', '13:00', '18:00')
        _bater_ponto(self.bia, self.equipamento, date(2026, 8, 9), '08:00', '12:00')

    def _compensar(self, data, horas):
        return CompensacaoComExtras.objects.create(funcionario=self.bia, data_falta=data, minutos=horas * 60)

    def _totais(self):
        return calcular_periodo(self.bia, INICIO, FIM)['totais']


class CalculoTests(Base):
    def _resumo(self):
        t = self._totais()
        return (
            t['extra_50_segundos'] / H, t['extra_100_segundos'] / H, t['falta_segundos'] / H,
            t['dias_falta'], t['dsr_perdidos'], t['perdeu_assiduidade'],
        )

    def test_sem_lancamento_a_extra_continua_sem_cobrir_dia_falta(self):
        self.assertEqual(self._resumo(), (10, 4, 0, 2, 1, True))

    def test_uma_falta_coberta_a_outra_continua_dia_falta(self):
        self._compensar(TERCA, 8)
        self.assertEqual(self._resumo(), (2, 4, 0, 1, 1, True))

    def test_varias_faltas_consomem_50_e_depois_100_o_resto_e_descontado_em_horas(self):
        self._compensar(TERCA, 8)
        self._compensar(QUARTA, 5)
        # 13h: as 10h de 50% e 3h de 100%; sobram 1h a 100% e 3h de falta, que não usam a hora que sobrou.
        self.assertEqual(self._resumo(), (0, 1, 3, 0, 0, False))

    def test_folha_mantem_assiduidade_e_va(self):
        self._compensar(TERCA, 8)
        self._compensar(QUARTA, 6)
        valores = calcular_ponto(self.bia, INICIO)['valores']
        self.assertEqual(
            (valores['assiduidade'], valores['vale_alimentacao'], valores['faltas_dias'], valores['faltas_minutos']),
            (True, True, 0, 120),
        )

    def test_so_afeta_quem_tem_lancamento(self):
        outro = Funcionario.objects.create(
            nome='Caio', matricula='3303', cargo='Operador', setor=self.setor, cpf='79922222244',
        )
        FuncionarioJornada.objects.create(funcionario=outro, data_inicio=INICIO, horario=_criar_horario_util(4972))
        antes = calcular_periodo(outro, INICIO, FIM)['totais']
        self._compensar(TERCA, 8)
        self.assertEqual(calcular_periodo(outro, INICIO, FIM)['totais'], antes)

    def test_atestado_depois_do_lancamento_devolve_as_extras(self):
        self._compensar(TERCA, 8)
        Atestado.objects.create(funcionario=self.bia, data_inicio=TERCA, data_fim=TERCA)
        totais = self._totais()
        self.assertEqual((totais['extra_50_segundos'], totais['falta_segundos'], totais['dias_falta']), (10 * H, 0, 1))
        self.assertFalse(totais['compensacoes_com_extras'][0]['valendo'])

    def test_suspensao_nao_e_compensada(self):
        self._compensar(TERCA, 8)
        suspensao = Justificativa.objects.create(nome='Suspensão')
        PeriodoJustificado.objects.create(
            funcionario=self.bia, justificativa=suspensao, data_inicio=TERCA, data_fim=TERCA,
        )
        totais = self._totais()
        self.assertEqual((totais['extra_50_segundos'], totais['dias_falta']), (10 * H, 2))

    def test_extras_que_diminuiram_depois_viram_falta_em_horas(self):
        self._compensar(TERCA, 8)
        self._compensar(QUARTA, 8)  # 16h direcionadas, 14h de extras
        totais = self._totais()
        self.assertEqual((totais['falta_segundos'], totais['compensacao_sem_saldo_segundos']), (2 * H, 2 * H))

    def test_situacao_e_pdf(self):
        self._compensar(TERCA, 8)
        dia = calcular_periodo(self.bia, TERCA, TERCA)['dias'][0]  # as telas por dia calculam um dia só
        self.assertEqual(situacao_do_dia(dia, FIM), ('Compensado com extras', 'inativo', False))
        linha = dados_do_espelho(self.bia, INICIO, FIM)['dias'][3]
        self.assertIn('Compensado com extras (', linha['observacao'])


class TelaTests(Base):
    def setUp(self):
        super().setUp()
        pessoal = Setor.objects.create(nome='RH')
        self.gestor = self._conta('gil', 'gestor', self.setor, '79911111122')
        self.setor.gestor = self.gestor.usuario.funcionario
        self.setor.save()
        self.rh = self._conta('rita', 'rh', pessoal, '79911111133')
        self.client.force_login(self.rh)
        self.espelho = (
            f"{reverse('ponto:listar_calculo')}?funcionario={self.bia.id}&data_inicio={INICIO}&data_fim={FIM}"
        )

    def _conta(self, nome, papel, setor, cpf):
        user = User.objects.create_user(username=nome, password='senha123')
        funcionario = Funcionario.objects.create(
            nome=nome.title(), matricula=cpf[-4:], cargo='Cargo', setor=setor, cpf=cpf,
        )
        Usuario.objects.create(user=user, funcionario=funcionario, papel=papel)
        return user

    def _lancar(self, **dias):
        """`_lancar(d04='8:00')`: 04/08 com 8h."""
        dados = {f'horas_2026-08-{dia[1:]}': horas for dia, horas in dias.items()}
        resposta = self.client.post(
            reverse('ponto:lancar_compensacao_extras', args=[self.bia.id]), {**dados, 'proxima': self.espelho},
        )
        self.assertRedirects(resposta, self.espelho, fetch_redirect_response=False)
        return ' '.join(str(m) for m in get_messages(resposta.wsgi_request))

    def _lancadas(self):
        return list(CompensacaoComExtras.objects.order_by('data_falta').values_list('data_falta', 'minutos'))

    def test_rh_lanca_varios_dias_de_uma_vez(self):
        fechamento = Fechamento.objects.create(competencia=INICIO)
        linha = LinhaFechamento.objects.create(fechamento=fechamento, funcionario=self.bia, ponto_pendente=False)
        tela = self.client.get(self.espelho)
        self.assertContains(tela, 'Compensar com extras')
        self.assertContains(tela, 'name="horas_2026-08-04"')
        self.assertContains(tela, 'name="horas_2026-08-05"')
        self.assertContains(tela, 'data-extra50="600" data-extra100="240"')

        self._lancar(d04='8:00', d05='6:00')

        self.assertEqual(self._lancadas(), [(TERCA, 480), (QUARTA, 360)])
        self.assertEqual(CompensacaoComExtras.objects.first().lancado_por, self.rh)
        linha.refresh_from_db()
        self.assertTrue(linha.ponto_pendente)
        tela = self.client.get(self.espelho)
        self.assertContains(tela, 'Compensado com extras: 08:00')
        self.assertContains(tela, '02:00 descontadas em horas')
        self.assertContains(tela, 'Nenhum Dia falta para compensar')

    def test_lancamentos_em_momentos_diferentes_dividem_o_mesmo_saldo(self):
        self._lancar(d04='8:00')
        self.assertIn('só há 6:00', self._lancar(d05='7:00'))
        self._lancar(d05='6:00')
        self.assertEqual(self._lancadas(), [(TERCA, 480), (QUARTA, 360)])

    def test_recusa_e_nao_grava_nenhum(self):
        casos = [
            (dict(d04='8:00', d05='7:00'), 'só há 14:00'),
            (dict(d04='9:00'), 'faltaram 8:00'),
            (dict(d04='8:00', d06='1:00'), 'não é Dia falta'),
            (dict(d04='abc', d05='2:00'), 'Use horas e minutos'),
            (dict(d04=''), 'Informe as horas'),
        ]
        for dias, esperado in casos:
            with self.subTest(dias=dias):
                self.assertIn(esperado, self._lancar(**dias))
                self.assertEqual(self._lancadas(), [])

    def test_erro_devolve_o_que_foi_digitado(self):
        self._lancar(d04='8:00', d05='7:00')
        tela = self.client.get(self.espelho)
        self.assertContains(tela, 'value="7:00"')
        self.assertContains(tela, 'id="form-compensar-extras" style="margin-top')  # volta aberto

    def test_atrasos_do_mes_saem_antes_do_saldo(self):
        for indice in (2, 3):  # sem as batidas da tarde: -4h
            MarcacaoRelogio.objects.get(id_evento_dispositivo=f'{self.bia.pk}-{QUINTA.isoformat()}-{indice}').delete()
        self.assertContains(self.client.get(self.espelho), 'data-extra50="360" data-extra100="240"')

    def test_sem_saldo_os_dias_continuam_na_lista(self):
        MarcacaoRelogio.objects.filter(momento__date__in=(date(2026, 8, 8), date(2026, 8, 9))).delete()
        tela = self.client.get(self.espelho)
        self.assertContains(tela, 'name="horas_2026-08-04"')
        self.assertContains(tela, 'Sem horas extras para usar neste mês.</p>')

    def test_mes_fechado_nao_lanca_nem_exclui(self):
        compensacao = self._compensar(TERCA, 8)
        Fechamento.objects.create(competencia=INICIO, status='fechado')
        self.assertIn('já foi fechada', self._lancar(d05='2:00'))
        self.client.post(reverse('ponto:excluir_compensacao_extras', args=[compensacao.id]))
        self.assertEqual(self._lancadas(), [(TERCA, 480)])

    def test_excluir_volta_ao_calculo_normal(self):
        antes = self._totais()
        self._lancar(d04='8:00')
        self.client.post(reverse('ponto:excluir_compensacao_extras', args=[CompensacaoComExtras.objects.get().id]))
        self.assertEqual(self._totais(), antes)

    def test_gestor_ve_mas_nao_lanca_nem_exclui(self):
        compensacao = self._compensar(TERCA, 8)
        self.client.force_login(self.gestor)
        tela = self.client.get(self.espelho)
        self.assertContains(tela, 'Faltas compensadas com horas extras')
        self.assertNotContains(tela, 'form-compensar-extras')
        self._lancar(d05='2:00')
        self.client.post(reverse('ponto:excluir_compensacao_extras', args=[compensacao.id]))
        self.assertEqual(self._lancadas(), [(TERCA, 480)])

    @override_settings(COMPENSAR_COM_EXTRAS=False)
    def test_desligado_some_o_botao_e_o_lancado_continua_valendo(self):
        self._compensar(TERCA, 8)
        self.assertNotContains(self.client.get(self.espelho), 'form-compensar-extras')
        self.assertIn('desativada', self._lancar(d05='2:00'))
        self.assertEqual(self._totais()['dias_falta'], 1)

    def test_compensar_em_outro_dia_recusa_dia_ja_compensado(self):
        self._compensar(TERCA, 8)
        form = TrocaDeDiaForm({'data_falta': TERCA, 'data_compensacao': date(2026, 8, 8)}, funcionario=self.bia)
        self.assertFalse(form.is_valid())
        self.assertIn('já foi compensado com horas extras', str(form.errors))
