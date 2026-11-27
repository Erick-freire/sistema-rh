"""
Desligamento pela ficha: o RH/DP inativa quem saiu da empresa e reativa se
precisar (`inativar_funcionario_view` / `reativar_funcionario_view`). Quem
pode segue `Usuario.motivo_para_nao_inativar`: a regra de quem altera o
cadastro, sem inativar a si mesmo nem a conta de administrador do sistema.
"""
from datetime import date
from decimal import Decimal

from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse

from ponto.models import Equipamento, SincronizacaoFuncionario

from .models import MENSAGEM_ALTERACAO_RESTRITA, Funcionario, Setor, TermoComodato, Usuario

SENHA = 'senha-forte-123'


class InativarFuncionarioTests(TestCase):
    def setUp(self):
        self.producao = Setor.objects.create(nome='Produção')
        self.rh_setor = Setor.objects.create(nome='Recursos Humanos')

        self.gerente = self._conta('10000000001', 'gestor', self.rh_setor, acesso_rh=True)
        self.dp = self._conta('10000000002', 'dp', self.rh_setor)
        self.rh = self._conta('10000000003', 'rh', self.rh_setor)
        self.gestor = self._conta('10000000005', 'gestor', self.producao)
        self.seguranca = self._conta('10000000006', 'seguranca_trabalho', self.producao)
        self.colaborador = self._conta('20000000001', 'colaborador', self.producao)

    def _conta(self, cpf, papel, setor, acesso_rh=False):
        funcionario = Funcionario.objects.create(
            nome=f'Pessoa {cpf}', cpf=cpf, cargo='Cargo', setor=setor, status='ativo', salario=Decimal('2000.00'),
        )
        user = User.objects.create_user(username=cpf, password=SENHA)
        return Usuario.objects.create(user=user, funcionario=funcionario, papel=papel, acesso_rh=acesso_rh)

    def _inativar(self, quem, alvo):
        self.client.force_login(quem.user)
        return self.client.post(reverse('inativar_funcionario', args=[alvo.funcionario.id]))

    def _reativar(self, quem, alvo):
        self.client.force_login(quem.user)
        return self.client.post(reverse('reativar_funcionario', args=[alvo.funcionario.id]))

    def _status(self, conta):
        conta.funcionario.refresh_from_db()
        return conta.funcionario.status

    def _mensagens(self, resposta):
        # Sem seguir o redirect, as mensagens de um POST anterior continuam guardadas: a desta ação é a última.
        return [str(m) for m in get_messages(resposta.wsgi_request)]

    def _ultima_mensagem(self, resposta):
        return self._mensagens(resposta)[-1]

    # ----- inativar -----

    def test_rh_inativa_colaborador_e_volta_para_a_ficha(self):
        resposta = self._inativar(self.rh, self.colaborador)

        self.assertRedirects(resposta, reverse('detalhe_funcionario', args=[self.colaborador.funcionario.id]))
        self.assertEqual(self._status(self.colaborador), 'inativo')
        self.assertIn('inativado', self._ultima_mensagem(resposta))

    def test_dp_tambem_inativa(self):
        self._inativar(self.dp, self.colaborador)

        self.assertEqual(self._status(self.colaborador), 'inativo')

    def test_inativado_nao_entra_mais(self):
        self._inativar(self.rh, self.colaborador)

        self.assertIsNone(authenticate(username=self.colaborador.user.username, password=SENHA))

    def test_inativado_sai_do_relogio(self):
        equipamento = Equipamento.objects.create(
            nome='Relógio Portaria', ip='192.168.1.50', porta=443, usuario_admin='admin', senha_admin='admin',
        )
        self.colaborador.funcionario.save()  # já cadastrado no relógio

        self._inativar(self.rh, self.colaborador)

        sincronizacao = SincronizacaoFuncionario.objects.get(
            funcionario=self.colaborador.funcionario, equipamento=equipamento,
        )
        self.assertEqual(sincronizacao.acao_pendente, 'desativar')
        self.assertEqual(sincronizacao.status, 'pendente')

    def test_quem_inativa_e_lembrado_do_comodato_a_devolver(self):
        TermoComodato.objects.create(
            funcionario=self.colaborador.funcionario, modalidade='equipamento',
            data_emprestimo=date(2026, 1, 5), status='ativo',
        )

        resposta = self._inativar(self.rh, self.colaborador)

        self.assertIn('ainda tem item de comodato a devolver', ' '.join(self._mensagens(resposta)))

    def test_gestor_seguranca_e_colaborador_nao_inativam(self):
        for quem in (self.gestor, self.seguranca, self.colaborador):
            with self.subTest(papel=quem.papel):
                alvo = self.colaborador if quem != self.colaborador else self.gestor
                self._inativar(quem, alvo)
                self.assertEqual(self._status(alvo), 'ativo')

    def test_ninguem_inativa_a_si_mesmo(self):
        for quem in (self.gerente, self.dp, self.rh):
            with self.subTest(papel=quem.papel):
                resposta = self._inativar(quem, quem)
                self.assertEqual(self._status(quem), 'ativo')
                self.assertIn('próprio cadastro', self._ultima_mensagem(resposta))

    def test_dp_e_rh_nao_inativam_outro_dp_rh(self):
        resposta = self._inativar(self.dp, self.rh)

        self.assertEqual(self._status(self.rh), 'ativo')
        self.assertEqual(self._ultima_mensagem(resposta), MENSAGEM_ALTERACAO_RESTRITA)

    def test_gerente_do_rh_inativa_dp_e_rh(self):
        self._inativar(self.gerente, self.dp)
        self._inativar(self.gerente, self.rh)

        self.assertEqual(self._status(self.dp), 'inativo')
        self.assertEqual(self._status(self.rh), 'inativo')

    def test_dp_inativa_o_gerente_do_rh(self):
        # Como no resto do cadastro: o DP altera o gerente (ver `funcionarios_que_altera`).
        self._inativar(self.dp, self.gerente)

        self.assertEqual(self._status(self.gerente), 'inativo')

    def test_conta_de_administrador_do_sistema_so_a_ti_inativa(self):
        User.objects.filter(pk=self.gestor.user.pk).update(is_superuser=True)

        resposta = self._inativar(self.rh, self.gestor)

        self.assertEqual(self._status(self.gestor), 'ativo')
        self.assertIn('/admin/', self._ultima_mensagem(resposta))

    # ----- reativar -----

    def test_rh_reativa_e_a_pessoa_volta_a_entrar(self):
        self._inativar(self.rh, self.colaborador)

        self._reativar(self.rh, self.colaborador)

        self.assertEqual(self._status(self.colaborador), 'ativo')
        self.assertIsNotNone(authenticate(username=self.colaborador.user.username, password=SENHA))

    def test_reativar_quem_ja_esta_ativo_nao_muda_nada(self):
        self.colaborador.funcionario.status = 'em_validacao'
        self.colaborador.funcionario.save()

        resposta = self._reativar(self.rh, self.colaborador)

        self.assertEqual(self._status(self.colaborador), 'em_validacao')
        self.assertIn('já está ativo', self._ultima_mensagem(resposta))

    def test_dp_nao_reativa_outro_dp_rh(self):
        self._inativar(self.gerente, self.rh)

        resposta = self._reativar(self.dp, self.rh)

        self.assertEqual(self._status(self.rh), 'inativo')
        self.assertEqual(self._ultima_mensagem(resposta), MENSAGEM_ALTERACAO_RESTRITA)

    # ----- a ficha -----

    def test_ficha_mostra_inativar_para_o_rh(self):
        self.client.force_login(self.rh.user)

        resposta = self.client.get(reverse('detalhe_funcionario', args=[self.colaborador.funcionario.id]))

        self.assertContains(resposta, reverse('inativar_funcionario', args=[self.colaborador.funcionario.id]))
        self.assertNotContains(resposta, reverse('reativar_funcionario', args=[self.colaborador.funcionario.id]))

    def test_ficha_de_inativo_mostra_reativar(self):
        self._inativar(self.rh, self.colaborador)

        resposta = self.client.get(reverse('detalhe_funcionario', args=[self.colaborador.funcionario.id]))

        self.assertContains(resposta, reverse('reativar_funcionario', args=[self.colaborador.funcionario.id]))
        self.assertNotContains(resposta, reverse('inativar_funcionario', args=[self.colaborador.funcionario.id]))

    def test_ficha_explica_quando_nao_pode_inativar(self):
        self.client.force_login(self.dp.user)

        resposta = self.client.get(reverse('detalhe_funcionario', args=[self.rh.funcionario.id]))

        self.assertNotContains(resposta, reverse('inativar_funcionario', args=[self.rh.funcionario.id]))
        self.assertContains(resposta, MENSAGEM_ALTERACAO_RESTRITA)

    def test_gestor_nao_ve_o_card_de_desligamento(self):
        self.client.force_login(self.gestor.user)

        resposta = self.client.get(reverse('detalhe_funcionario', args=[self.colaborador.funcionario.id]))

        self.assertEqual(resposta.status_code, 200)
        self.assertNotContains(resposta, 'Desligamento')
