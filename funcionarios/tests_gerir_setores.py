"""Janela "Gerir setores" da tela inicial: criar, editar, excluir e quem pode."""
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Funcionario, Setor, Usuario


def _usuario(cpf, papel, setor, nome=None):
    funcionario = Funcionario.objects.create(
        nome=nome or f'Pessoa {cpf}', cpf=cpf, cargo='Cargo', setor=setor, status='ativo',
    )
    user = User.objects.create_user(username=cpf, password='senha-forte-123')
    Usuario.objects.create(user=user, funcionario=funcionario, papel=papel)
    return user, funcionario


class GerirSetoresTests(TestCase):
    def setUp(self):
        self.setor = Setor.objects.create(nome='RH')
        self.user_rh, self.func_rh = _usuario('11111111111', 'rh', self.setor, nome='Rita RH')
        self.user_gestor, self.func_gestor = _usuario('22222222222', 'gestor', self.setor, nome='Gil Gestor')
        self.client.force_login(self.user_rh)

    def _criar(self, nome='PRODUÇÃO', gestor=None):
        return self.client.post(reverse('criar_setor'), {
            'nome': nome, 'gestor': (gestor or self.func_gestor).id,
        })

    def test_criar_setor_com_nome_em_maiusculas_e_gestor(self):
        resposta = self._criar()
        self.assertRedirects(resposta, reverse('dashboard') + '?gerir_setores=1', fetch_redirect_response=False)
        setor = Setor.objects.get(nome='PRODUÇÃO')
        self.assertEqual(setor.gestor, self.func_gestor)

    def test_nome_em_minusculas_e_recusado(self):
        self._criar(nome='Produção')
        self.assertFalse(Setor.objects.filter(nome__iexact='Produção').exists())

    def test_gestor_e_obrigatorio(self):
        self.client.post(reverse('criar_setor'), {'nome': 'LOGÍSTICA', 'gestor': ''})
        self.assertFalse(Setor.objects.filter(nome='LOGÍSTICA').exists())

    def test_nome_duplicado_ignora_caixa(self):
        self._criar(nome='RH')  # já existe "RH"
        self.assertEqual(Setor.objects.filter(nome__iexact='RH').count(), 1)

    def test_editar_troca_o_gestor_sem_mexer_no_nome_antigo_em_minusculas(self):
        antigo = Setor.objects.create(nome='Expedição', gestor=self.func_rh)
        self.client.post(reverse('editar_setor', args=[antigo.id]), {
            'nome': 'Expedição', 'gestor': self.func_gestor.id,
        })
        antigo.refresh_from_db()
        self.assertEqual(antigo.gestor, self.func_gestor)
        self.assertEqual(antigo.nome, 'Expedição')

    def test_renomear_exige_maiusculas(self):
        setor = Setor.objects.create(nome='EXPEDIÇÃO', gestor=self.func_rh)
        self.client.post(reverse('editar_setor', args=[setor.id]), {
            'nome': 'Expedição 2', 'gestor': self.func_rh.id,
        })
        setor.refresh_from_db()
        self.assertEqual(setor.nome, 'EXPEDIÇÃO')

    def test_excluir_setor_vazio(self):
        setor = Setor.objects.create(nome='VAZIO', gestor=self.func_rh)
        self.client.post(reverse('excluir_setor', args=[setor.id]))
        self.assertFalse(Setor.objects.filter(id=setor.id).exists())

    def test_nao_exclui_setor_com_funcionarios(self):
        self.client.post(reverse('excluir_setor', args=[self.setor.id]))
        self.assertTrue(Setor.objects.filter(id=self.setor.id).exists())

    def test_gestor_nao_gerencia_setores(self):
        self.client.force_login(self.user_gestor)
        self._criar(nome='CLANDESTINO')
        self.assertFalse(Setor.objects.filter(nome='CLANDESTINO').exists())
        resposta = self.client.get(reverse('dashboard'))
        self.assertNotContains(resposta, 'Gerir setores')

    def test_acoes_recusam_get(self):
        for url in (reverse('criar_setor'), reverse('editar_setor', args=[self.setor.id]),
                    reverse('excluir_setor', args=[self.setor.id])):
            self.assertEqual(self.client.get(url).status_code, 405)

    def test_tela_inicial_do_rh_mostra_gerir_setores_e_lista(self):
        resposta = self.client.get(reverse('dashboard'))
        self.assertContains(resposta, 'Gerir setores')
        self.assertContains(resposta, 'id="modal-setores"')


class GraficosDaTelaInicialTests(TestCase):
    """/dashboard/dados/: dados dos gráficos, direto do banco e recortados pelo escopo."""

    def setUp(self):
        from datetime import date
        self.date = date
        self.moinho = Setor.objects.create(nome='MOINHO')
        self.expedicao = Setor.objects.create(nome='EXPEDIÇÃO')
        self.user_rh, self.func_rh = _usuario('11111111111', 'rh', self.moinho)
        self.client.force_login(self.user_rh)

        def pessoa(cpf, setor, admissao=None, demissao=None, status='ativo'):
            return Funcionario.objects.create(
                nome=f'P{cpf}', cpf=cpf, cargo='X', setor=setor, status=status,
                data_admissao=admissao, data_demissao=demissao,
            )
        pessoa('30000000001', self.moinho, admissao=date(2026, 8, 3))
        pessoa('30000000002', self.moinho, admissao=date(2026, 9, 1))
        pessoa('30000000003', self.expedicao, admissao=date(2026, 7, 10), demissao=date(2026, 11, 5), status='inativo')
        pessoa('30000000004', self.expedicao, admissao=date(2026, 2, 1))  # 1º semestre

    def _dados(self, **filtros):
        return self.client.get(reverse('dashboard_dados'), filtros).json()

    def test_funcionarios_ativos_por_setor(self):
        dados = self._dados(grafico='funcionarios_por_setor')
        totais = {s['nome']: s['total'] for s in dados['setores']}
        self.assertEqual(totais['MOINHO'], 3)   # os 2 + a pessoa de RH
        self.assertEqual(totais['EXPEDIÇÃO'], 1)  # o inativo não conta
        self.assertEqual(dados['setores'][0]['nome'], 'MOINHO')  # maior primeiro

    def test_filtro_por_nome_do_setor(self):
        dados = self._dados(grafico='funcionarios_por_setor', busca='exped')
        self.assertEqual([s['nome'] for s in dados['setores']], ['EXPEDIÇÃO'])

    def test_movimentacao_do_semestre(self):
        dados = self._dados(grafico='movimentacao', semestre='2026-2')
        por_setor = {s['nome']: s for s in dados['setores']}
        self.assertEqual(por_setor['MOINHO']['admissoes'], 2)
        self.assertEqual(por_setor['EXPEDIÇÃO']['admissoes'], 1)
        self.assertEqual(por_setor['EXPEDIÇÃO']['demissoes'], 1)
        self.assertEqual((dados['total_admissoes'], dados['total_demissoes']), (3, 1))

    def test_semestre_anterior_nao_mistura(self):
        dados = self._dados(grafico='movimentacao', semestre='2026-1')
        self.assertEqual([s['nome'] for s in dados['setores']], ['EXPEDIÇÃO'])
        self.assertEqual(dados['setores'][0]['admissoes'], 1)

    def test_semestre_invalido(self):
        self.assertEqual(self.client.get(reverse('dashboard_dados'), {'grafico': 'movimentacao', 'semestre': 'x'}).status_code, 400)

    def test_gestor_so_ve_a_propria_equipe(self):
        gestor_user, gestor_func = _usuario('22222222222', 'gestor', self.expedicao)
        self.expedicao.gestor = gestor_func
        self.expedicao.save()
        self.client.force_login(gestor_user)
        dados = self._dados(grafico='funcionarios_por_setor')
        self.assertNotIn('MOINHO', [s['nome'] for s in dados['setores']])

    def test_inativar_e_reativar_guardam_a_data_de_demissao(self):
        alvo = Funcionario.objects.get(cpf='30000000001')
        self.client.post(reverse('inativar_funcionario', args=[alvo.id]))
        alvo.refresh_from_db()
        self.assertEqual(alvo.status, 'inativo')
        self.assertIsNotNone(alvo.data_demissao)
        self.client.post(reverse('reativar_funcionario', args=[alvo.id]))
        alvo.refresh_from_db()
        self.assertIsNone(alvo.data_demissao)

    def test_tela_inicial_sem_precisa_da_sua_acao_e_atalhos(self):
        resposta = self.client.get(reverse('dashboard'))
        self.assertNotContains(resposta, 'Precisa da sua ação')
        self.assertNotContains(resposta, 'Atalhos')
        self.assertContains(resposta, 'id="grafico-movimentacao"')
