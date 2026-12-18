from datetime import date, timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from ponto.calculos import calcular_periodo
from ponto.models import FuncionarioJornada
from ponto.tests import _criar_horario_util

from .models import AvisoFerias, Funcionario, Setor, SolicitacaoFerias, Usuario


class CancelarFeriasConfirmadasTests(TestCase):
    def setUp(self):
        self.setor = Setor.objects.create(nome='Produção')
        self.colaborador = self._pessoa('Ana Colaboradora', '11111111111', 'colaborador')
        self.gestor = self._pessoa('Bruno Gestor', '22222222222', 'gestor')
        self.rh = self._pessoa('Diego RH', '44444444444', 'rh')
        self.funcionario = self.colaborador.usuario.funcionario
        self.hoje = timezone.now().date()

    def _pessoa(self, nome, cpf, papel):
        funcionario = Funcionario.objects.create(
            nome=nome, cpf=cpf, cargo='Cargo', setor=self.setor, status='ativo',
            data_admissao=date.today() - timedelta(days=800),
        )
        user = User.objects.create_user(username=cpf, password='senha123')
        Usuario.objects.create(user=user, funcionario=funcionario, papel=papel)
        return user

    def _ferias(self, inicio=None, dias=10, status='aprovada', **extra):
        return SolicitacaoFerias.objects.create(
            funcionario=self.funcionario, data_solicitada=inicio or self.hoje + timedelta(days=20),
            dias_solicitados=dias, status=status, **extra,
        )

    def _cancelar(self, user, solicitacao):
        self.client.force_login(user)
        return self.client.post(reverse('rh_cancelar_ferias', args=[solicitacao.id]))

    def test_rh_cancela_ferias_confirmadas(self):
        ferias = self._ferias()

        resposta = self._cancelar(self.rh, ferias)

        self.assertRedirects(resposta, reverse('concluir_ferias'))
        ferias.refresh_from_db()
        self.assertEqual(ferias.status, 'cancelada')
        self.assertEqual(ferias.cancelada_por, self.rh)
        self.assertIsNotNone(ferias.cancelada_em)

    def test_colaborador_nao_perde_dias_de_ferias(self):
        # Sem nada gozado: 30 dias pendentes. Com 30 dias confirmados, o período fecha
        # e o saldo passa para o período seguinte; cancelada, volta a ter os 30.
        # Admitida há ~400 dias: as férias de hoje+20 caem no período concessivo atual.
        self.funcionario.data_admissao = self.hoje - timedelta(days=400)
        self.funcionario.save()
        ferias = self._ferias(dias=30)
        periodo_com_ferias = self.funcionario._periodo_ferias_atual()

        self._cancelar(self.rh, ferias)

        self.assertGreater(periodo_com_ferias['aquisitivo_inicio'], self.funcionario.data_admissao)
        periodo = self.funcionario._periodo_ferias_atual()
        self.assertEqual(periodo['dias_gozados'], 0)
        self.assertEqual(periodo['dias_pendentes'], 30)
        self.assertLess(periodo['aquisitivo_inicio'], periodo_com_ferias['aquisitivo_inicio'])

    def test_ferias_canceladas_somem_do_espelho_de_ponto(self):
        horario = _criar_horario_util(4090)
        FuncionarioJornada.objects.create(funcionario=self.funcionario, data_inicio=date(2026, 8, 1), horario=horario)
        segunda = date(2026, 8, 3)
        ferias = self._ferias(inicio=segunda, dias=5)
        self.assertTrue(calcular_periodo(self.funcionario, segunda, segunda)['dias'][0]['ferias'])

        # data_fim já passou: a tela não deixa cancelar férias terminadas, então o
        # teste muda o status direto -- o que importa aqui é o espelho.
        ferias.status = 'cancelada'
        ferias.save()

        dia = calcular_periodo(self.funcionario, segunda, segunda)['dias'][0]
        self.assertFalse(dia['ferias'])
        self.assertEqual(dia['segundos_falta_dia'], 8 * 3600)  # volta a ser dia normal de trabalho

    def test_cancelar_em_andamento_funciona(self):
        ferias = self._ferias(inicio=self.hoje - timedelta(days=2), dias=10)

        self._cancelar(self.rh, ferias)

        ferias.refresh_from_db()
        self.assertEqual(ferias.status, 'cancelada')

    def test_ferias_ja_terminadas_nao_podem_ser_canceladas(self):
        ferias = self._ferias(inicio=self.hoje - timedelta(days=30), dias=10)

        self._cancelar(self.rh, ferias)

        ferias.refresh_from_db()
        self.assertEqual(ferias.status, 'aprovada')

    def test_so_cancela_ferias_confirmadas(self):
        ferias = self._ferias(status='pendente_rh')

        self._cancelar(self.rh, ferias)

        ferias.refresh_from_db()
        self.assertEqual(ferias.status, 'pendente_rh')

    def test_gestor_e_colaborador_nao_cancelam(self):
        ferias = self._ferias()

        self._cancelar(self.gestor, ferias)
        self._cancelar(self.colaborador, ferias)

        ferias.refresh_from_db()
        self.assertEqual(ferias.status, 'aprovada')

    def test_cancelar_exige_post(self):
        ferias = self._ferias()
        self.client.force_login(self.rh)

        resposta = self.client.get(reverse('rh_cancelar_ferias', args=[ferias.id]))

        self.assertEqual(resposta.status_code, 405)
        ferias.refresh_from_db()
        self.assertEqual(ferias.status, 'aprovada')

    def test_aviso_de_origem_volta_a_ficar_em_aberto(self):
        aviso = AvisoFerias.objects.create(
            funcionario=self.funcionario, data_prevista=self.hoje + timedelta(days=20), visualizado=True,
        )
        ferias = self._ferias(aviso_origem=aviso)
        self.assertTrue(aviso.foi_atendido)

        self._cancelar(self.rh, ferias)

        self.assertFalse(AvisoFerias.objects.get(id=aviso.id).foi_atendido)
        self.assertEqual(self.funcionario.aviso_ferias_pendente_acao(), aviso)

    def test_colaborador_pode_pedir_novas_ferias_depois_do_cancelamento(self):
        ferias = self._ferias()
        self._cancelar(self.rh, ferias)

        self.client.force_login(self.colaborador)
        resposta = self.client.get(reverse('solicitar_ferias'))

        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, 'Cancelada')
        self.assertFalse(resposta.context['tem_ativa'])

    def test_tela_mostra_botao_so_para_rh(self):
        ferias = self._ferias()
        url = reverse('rh_cancelar_ferias', args=[ferias.id])

        self.client.force_login(self.rh)
        self.assertContains(self.client.get(reverse('concluir_ferias')), url)

        self.client.force_login(self.gestor)
        self.assertNotContains(self.client.get(reverse('concluir_ferias')), url)

    def test_ferias_canceladas_saem_da_lista_de_confirmadas(self):
        ferias = self._ferias()
        self._cancelar(self.rh, ferias)

        resposta = self.client.get(reverse('concluir_ferias'))

        self.assertEqual(list(resposta.context['ferias_confirmadas']), [])


class SolicitarFeriasPorPeriodoTests(TestCase):
    def setUp(self):
        setor = Setor.objects.create(nome='Produção')
        funcionario = Funcionario.objects.create(
            nome='Ana', cpf='11111111111', cargo='Cargo', setor=setor, status='ativo',
            data_admissao=date.today() - timedelta(days=800),
        )
        self.user = User.objects.create_user(username='11111111111', password='senha123')
        Usuario.objects.create(user=self.user, funcionario=funcionario, papel='colaborador')
        self.funcionario = funcionario
        self.inicio = date.today() + timedelta(days=40)
        self.client.force_login(self.user)

    def _pedir(self, fim):
        return self.client.post(reverse('solicitar_ferias'), {
            'data_solicitada': self.inicio.isoformat(), 'data_fim': fim.isoformat(),
        })

    def test_dias_sao_calculados_do_inicio_ao_fim_inclusive(self):
        self._pedir(self.inicio + timedelta(days=13))

        ferias = SolicitacaoFerias.objects.get(funcionario=self.funcionario)
        self.assertEqual(ferias.dias_solicitados, 14)
        self.assertEqual(ferias.data_fim, self.inicio + timedelta(days=13))

    def test_um_dia_so(self):
        self._pedir(self.inicio)

        self.assertEqual(SolicitacaoFerias.objects.get(funcionario=self.funcionario).dias_solicitados, 1)

    def test_fim_antes_do_inicio_e_recusado(self):
        resposta = self._pedir(self.inicio - timedelta(days=1))

        self.assertContains(resposta, 'não pode ser antes do início')
        self.assertFalse(SolicitacaoFerias.objects.exists())

    def test_periodo_acima_de_30_dias_e_recusado(self):
        resposta = self._pedir(self.inicio + timedelta(days=30))  # 31 dias

        self.assertContains(resposta, 'máximo por solicitação')
        self.assertFalse(SolicitacaoFerias.objects.exists())

    def test_tela_nao_tem_mais_campo_de_dias(self):
        resposta = self.client.get(reverse('solicitar_ferias'))

        self.assertContains(resposta, 'name="data_fim"')
        self.assertNotContains(resposta, 'name="dias_solicitados"')
        self.assertNotContains(resposta, 'dias-chips')

    # ---- várias solicitações com o saldo que sobra

    def _pedir_periodo(self, inicio_offset, dias):
        inicio = date.today() + timedelta(days=inicio_offset)
        return self.client.post(reverse('solicitar_ferias'), {
            'data_solicitada': inicio.isoformat(), 'data_fim': (inicio + timedelta(days=dias - 1)).isoformat(),
        })

    def test_pode_pedir_de_novo_com_o_saldo_que_sobrou(self):
        self._pedir_periodo(40, 11)

        tela = self.client.get(reverse('solicitar_ferias'))
        self.assertContains(tela, 'name="data_fim"')
        self.assertContains(tela, '<strong>19 dias disponíveis</strong>')

        self._pedir_periodo(100, 19)

        self.assertEqual(
            sorted(SolicitacaoFerias.objects.values_list('dias_solicitados', flat=True)), [11, 19],
        )

    def test_nao_pede_mais_dias_do_que_sobrou(self):
        self._pedir_periodo(40, 11)

        resposta = self._pedir_periodo(100, 20)

        self.assertContains(resposta, 'só tem 19 dias disponíveis')
        self.assertEqual(SolicitacaoFerias.objects.count(), 1)

    def test_acabou_o_saldo_some_o_formulario(self):
        self._pedir_periodo(40, 11)
        self._pedir_periodo(100, 19)

        tela = self.client.get(reverse('solicitar_ferias'))

        self.assertNotContains(tela, 'name="data_fim"')
        self.assertContains(tela, 'já estão solicitados')
        self._pedir_periodo(200, 1)
        self.assertEqual(SolicitacaoFerias.objects.count(), 2)

    def test_periodos_nao_podem_se_sobrepor(self):
        self._pedir_periodo(40, 11)  # dias 40 a 50

        resposta = self._pedir_periodo(50, 5)  # começa no último dia do outro

        self.assertContains(resposta, 'se sobrepõe a outra solicitação')
        self.assertEqual(SolicitacaoFerias.objects.count(), 1)

    def test_pedido_recusado_ou_adiado_devolve_os_dias(self):
        self._pedir_periodo(40, 30)
        SolicitacaoFerias.objects.update(status='adiada')

        self.assertEqual(self.funcionario.dias_ferias_disponiveis_para_solicitar(), 30)

    def test_ferias_confirmadas_tambem_descontam_do_saldo(self):
        # Admissão há ~400 dias: as férias de hoje+40 caem no período concessivo atual.
        self.funcionario.data_admissao = date.today() - timedelta(days=400)
        self.funcionario.save()
        SolicitacaoFerias.objects.create(
            funcionario=self.funcionario, data_solicitada=self.inicio, dias_solicitados=12, status='aprovada',
        )

        self.assertEqual(self.funcionario.dias_ferias_disponiveis_para_solicitar(), 18)
