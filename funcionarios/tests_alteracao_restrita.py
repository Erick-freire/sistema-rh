"""
Quem altera ponto, atestado, jornada, folha e cadastro: `Usuario.funcionarios_que_altera`.
A regra de 13/11/2026 (DP/RH não alterava a si nem outro DP/RH; só o gerente do
RH) foi desfeita a pedido do usuário em 03/12/2026: DP/RH altera a si mesmo e a
todos, e o gestor comum, a equipe. A linha da folha está em
`folha.tests.LinhaDeQuemEDpRhTests`.
"""
import tempfile
from datetime import date, time
from decimal import Decimal

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from ponto.models import AjustePonto

from .models import MENSAGEM_ALTERACAO_RESTRITA, Atestado, Funcionario, Setor, Usuario


def _atestado_pdf():
    """O arquivo que "Lançar atestado" exige desde 28/12/2026."""
    return SimpleUploadedFile('atestado.pdf', b'%PDF-1.4 atestado', content_type='application/pdf')


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class AlteracaoPorDpRhTests(TestCase):
    def setUp(self):
        self.producao = Setor.objects.create(nome='Produção')
        self.rh_setor = Setor.objects.create(nome='Recursos Humanos')

        self.gerente = self._conta('10000000001', 'gestor', self.rh_setor, acesso_rh=True)
        self.dp = self._conta('10000000002', 'dp', self.rh_setor)
        self.rh = self._conta('10000000003', 'rh', self.rh_setor)
        self.rh_por_acesso = self._conta('10000000004', 'colaborador', self.rh_setor, acesso_rh=True)
        self.gestor = self._conta('10000000005', 'gestor', self.producao)
        self.colaborador = self._conta('20000000001', 'colaborador', self.producao)
        self.dp_na_producao = self._conta('20000000002', 'dp', self.producao)

    def _conta(self, cpf, papel, setor, acesso_rh=False):
        funcionario = Funcionario.objects.create(
            nome=f'Pessoa {cpf}', cpf=cpf, cargo='Cargo', setor=setor, status='ativo', salario=Decimal('2000.00'),
        )
        user = User.objects.create_user(username=cpf, password='senha-forte-123')
        return Usuario.objects.create(user=user, funcionario=funcionario, papel=papel, acesso_rh=acesso_rh)

    def _confere(self, quem, permitidos, negados):
        for alvo in permitidos:
            with self.subTest(quem=quem.user.username, alvo=alvo.user.username):
                self.assertTrue(quem.pode_alterar_ponto_e_folha_de(alvo.funcionario))
        for alvo in negados:
            with self.subTest(quem=quem.user.username, alvo=alvo.user.username):
                self.assertFalse(quem.pode_alterar_ponto_e_folha_de(alvo.funcionario))

    def _mensagens(self, resposta):
        return [str(m) for m in get_messages(resposta.wsgi_request)]

    # ----- a regra -----

    def test_dp_e_rh_alteram_a_si_e_a_todos(self):
        todos = [self.gerente, self.dp, self.rh, self.rh_por_acesso, self.dp_na_producao, self.colaborador, self.gestor]
        for quem in (self.gerente, self.dp, self.rh, self.rh_por_acesso):
            self._confere(quem, todos, [])

    def test_gestor_comum_altera_so_a_equipe(self):
        self._confere(self.gestor, [self.colaborador, self.dp_na_producao], [self.gestor, self.dp, self.gerente])

    # ----- ponto -----

    def _ajuste(self, conta):
        return AjustePonto.objects.create(
            funcionario=conta.funcionario, data=date(2026, 11, 10), tipo_evento='entrada',
            horario_ajustado=time(8, 0), motivo='Esqueci de bater', usuario=conta.user, solicitado_por=conta.user,
        )

    def test_dp_aprova_o_proprio_pedido_de_ajuste(self):
        ajuste = self._ajuste(self.dp)
        self.client.force_login(self.dp.user)

        self.client.post(reverse('ponto:aprovar_ajuste', args=[ajuste.id]))

        ajuste.refresh_from_db()
        self.assertEqual(ajuste.status, 'aprovado')
        self.assertEqual(ajuste.analisado_por, self.dp.user)

    def test_fila_mostra_o_proprio_pedido_com_os_botoes(self):
        proprio = self._ajuste(self.dp)
        do_rh = self._ajuste(self.rh)
        self.client.force_login(self.dp.user)

        resposta = self.client.get(reverse('ponto:ajustes_pendentes'))

        self.assertNotContains(resposta, 'Sem permissão para analisar')
        self.assertContains(resposta, reverse('ponto:aprovar_ajuste', args=[proprio.id]))
        self.assertContains(resposta, reverse('ponto:aprovar_ajuste', args=[do_rh.id]))

    def test_dp_ajusta_a_propria_batida_no_espelho(self):
        self.client.force_login(self.dp.user)

        resposta = self.client.get(reverse('ponto:ajustar_marcacao', args=[self.dp.funcionario_id, '2026-11-10']))

        self.assertEqual(resposta.status_code, 200)

    def test_dp_nao_cai_no_bloqueio_ao_trocar_a_propria_jornada(self):
        self.client.force_login(self.dp.user)

        resposta = self.client.post(
            reverse('ponto:atribuir_jornada', args=[self.dp.funcionario_id]), {'data_inicio': '2026-11-01'},
        )

        self.assertNotIn(MENSAGEM_ALTERACAO_RESTRITA, self._mensagens(resposta))

    def test_dp_lanca_atestado_para_si(self):
        self.client.force_login(self.dp.user)

        resposta = self.client.post(
            reverse('lancar_atestado', args=[self.dp.funcionario_id]),
            {'arquivo': _atestado_pdf(), 'data_inicio': '2026-11-10', 'data_fim': '2026-11-12'},
        )

        self.assertTrue(Atestado.objects.filter(funcionario=self.dp.funcionario).exists())
        self.assertNotIn(MENSAGEM_ALTERACAO_RESTRITA, self._mensagens(resposta))

    # ----- cadastro -----

    def _salario(self, quem, alvo, salario):
        self.client.force_login(quem.user)
        return self.client.post(reverse('editar_dados_funcionario', args=[alvo.funcionario_id]), {
            'matricula': f'9{alvo.funcionario_id}', 'codigo_empresa': '453', 'setor': alvo.funcionario.setor_id,
            'cargo': 'Cargo', 'salario': salario, 'data_admissao': '',
        })

    def test_dp_altera_o_proprio_salario(self):
        self._salario(self.dp, self.dp, '2500.00')

        self.dp.funcionario.refresh_from_db()
        self.assertEqual(self.dp.funcionario.salario, Decimal('2500.00'))

    def test_rh_altera_o_salario_de_outro_dp(self):
        resposta = self._salario(self.rh, self.dp, '2600.00')

        self.dp.funcionario.refresh_from_db()
        self.assertEqual(self.dp.funcionario.salario, Decimal('2600.00'))
        self.assertNotIn(MENSAGEM_ALTERACAO_RESTRITA, self._mensagens(resposta))
