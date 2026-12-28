"""
Regra de 28/12/2026: o gestor intermedeia os pedidos do colaborador ao RH, e o
que o gestor muda no ponto e na folha só vale depois que o RH/DP aprova. O que
o RH/DP altera é definitivo.
"""
import tempfile
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from funcionarios.models import Atestado, Documento, Funcionario, Setor, SolicitacaoFerias, Usuario
from ponto.calculos import calcular_periodo
from ponto.models import AjustePonto, FuncionarioJornada, Horario, TrocaDeDia

from . import services
from .models import AlteracaoCelula, AlteracaoGestor, Fechamento
from .tests import AGOSTO, BaseFolhaTestCase, _bater

TERCA = date(2026, 8, 4)


class BaseAprovacao(BaseFolhaTestCase):
    def setUp(self):
        super().setUp()
        self.setor_rh = Setor.objects.create(nome='RH')
        self.user_ana = self._conta(self.ana, 'colaborador')
        self.gil = self._pessoa('Gil Gestor', '2001', self.setor, 'gestor')
        self.rh = self._pessoa('Rita Rh', '2002', self.setor_rh, 'rh')
        self.dp = self._pessoa('Dora Dp', '2003', self.setor_rh, 'dp')

    def _conta(self, funcionario, papel, **extra):
        user = User.objects.create_user(username=funcionario.cpf, password='x')
        Usuario.objects.create(user=user, funcionario=funcionario, papel=papel, **extra)
        return user

    def _pessoa(self, nome, matricula, setor, papel, **extra):
        return self._conta(Funcionario.objects.create(
            nome=nome, matricula=matricula, cargo='X', setor=setor, cpf=f'2220000{matricula}',
        ), papel, **extra)

    def _post(self, user, nome, args=(), dados=None):
        self.client.force_login(user)
        return self.client.post(reverse(nome, args=args), dados or {}, follow=True)

    def _aprovar(self, *alteracoes, user=None):
        return self._post(user or self.rh, 'folha:analisar_alteracoes', dados={
            'acao': 'aprovar', 'alteracao': [a.id for a in alteracoes],
        })

    def _pendente(self):
        return AlteracaoGestor.objects.get(status='pendente')


class PedidoDoColaboradorTests(BaseAprovacao):
    def _pedir(self, **dados):
        self._post(self.user_ana, 'ponto:solicitar_ajuste_ponto', dados={
            'data': TERCA.isoformat(), 'tipo_evento': 'entrada', 'horario_ajustado': '08:00', 'motivo': 'Esqueci', **dados,
        })
        return AjustePonto.objects.filter(funcionario=self.ana).order_by('-id').first()

    def _fila(self, user):
        self.client.force_login(user)
        resposta = self.client.get(reverse('ponto:ajustes_pendentes'))
        self.assertEqual(resposta.context['badge_ajustes_pendentes'], len(resposta.context['ajustes']))
        return list(resposta.context['ajustes'])

    def test_vai_para_o_gestor_e_so_depois_para_o_rh(self):
        ajuste = self._pedir()
        self.assertEqual((ajuste.status, self._fila(self.gil), self._fila(self.rh)), ('pendente', [ajuste], []))

        self._post(self.gil, 'ponto:aprovar_ajuste', [ajuste.id])
        ajuste.refresh_from_db()
        self.assertEqual((ajuste.status, ajuste.analisado_por_gestor), ('pendente_rh', self.gil))
        self.assertEqual((self._fila(self.gil), self._fila(self.rh)), ([], [ajuste]))
        self.assertFalse(calcular_periodo(self.ana, TERCA, TERCA)['dias'][0]['marcacoes'])

        self._post(self.rh, 'ponto:aprovar_ajuste', [ajuste.id])
        ajuste.refresh_from_db()
        self.assertEqual((ajuste.status, ajuste.analisado_por), ('aprovado', self.rh))
        self.assertEqual(len(calcular_periodo(self.ana, TERCA, TERCA)['dias'][0]['marcacoes']), 1)

    def test_rh_nao_decide_antes_do_gestor_nem_o_gestor_duas_vezes(self):
        ajuste = self._pedir()
        for acao in ('aprovar', 'rejeitar'):
            self._post(self.rh, f'ponto:{acao}_ajuste', [ajuste.id], {'observacao_rh': 'Não'})
            ajuste.refresh_from_db()
            self.assertEqual(ajuste.status, 'pendente')
        self._post(self.gil, 'ponto:aprovar_ajuste', [ajuste.id])
        self._post(self.gil, 'ponto:rejeitar_ajuste', [ajuste.id], {'observacao_rh': 'Mudei de ideia'})
        ajuste.refresh_from_db()
        self.assertEqual(ajuste.status, 'pendente_rh')

    def test_rh_rejeita_o_que_o_gestor_aprovou(self):
        ajuste = self._pedir()
        self._post(self.gil, 'ponto:aprovar_ajuste', [ajuste.id])
        self._post(self.rh, 'ponto:rejeitar_ajuste', [ajuste.id], {'observacao_rh': 'Câmera mostra outra hora'})
        ajuste.refresh_from_db()
        self.assertEqual((ajuste.status, ajuste.observacao_rh), ('rejeitado', 'Câmera mostra outra hora'))

    def test_gestor_rejeita_e_nao_chega_ao_rh(self):
        ajuste = self._pedir()
        self._post(self.gil, 'ponto:rejeitar_ajuste', [ajuste.id], {'observacao_rh': 'Não confere'})
        ajuste.refresh_from_db()
        self.assertEqual((ajuste.status, self._fila(self.rh)), ('rejeitado', []))

    def test_sem_gestor_ativo_vai_direto_ao_rh_e_pedido_antigo_nao_trava(self):
        antigo = self._pedir()
        User.objects.filter(id=self.gil.id).update(is_active=False)
        self.assertEqual(self._fila(self.rh), [antigo])
        novo = self._pedir(tipo_evento='saida', horario_ajustado='12:00')
        self.assertEqual(novo.status, 'pendente_rh')

    def test_pedido_de_quem_e_dp_rh_nao_espera_gestor(self):
        dp_na_producao = self._pessoa('Dani Dp', '2010', self.setor, 'dp')
        Usuario.objects.filter(user=self.user_ana).update(acesso_rh=True)
        sem_intermediario = Usuario.funcionarios_sem_gestor()
        for funcionario in (dp_na_producao.usuario.funcionario, self.ana, self.gil.usuario.funcionario):
            with self.subTest(funcionario=funcionario.nome):
                self.assertFalse(Usuario.gestores_de(funcionario).exists())
                self.assertIn(funcionario, sem_intermediario)

    def test_gestor_com_acesso_de_rh_ja_confirma(self):
        Usuario.objects.filter(user=self.gil).update(acesso_rh=True)
        ajuste = self._pedir()
        self._post(User.objects.get(id=self.gil.id), 'ponto:aprovar_ajuste', [ajuste.id])
        ajuste.refresh_from_db()
        self.assertEqual(ajuste.status, 'aprovado')

    def test_mes_fechado_nao_aceita_pedido_nem_aprovacao(self):
        ajuste = self._pedir()
        Fechamento.objects.create(competencia=AGOSTO, status='fechado')
        self._post(self.gil, 'ponto:aprovar_ajuste', [ajuste.id])
        ajuste.refresh_from_db()
        self.assertEqual(ajuste.status, 'pendente')
        self.assertEqual(self._pedir(tipo_evento='saida', horario_ajustado='12:00'), ajuste)


class FeriasDeTodosOsSetoresTests(BaseAprovacao):
    def test_gestor_ve_e_aprova_o_setor_que_responde_sem_estar_lotado(self):
        envase = Setor.objects.create(nome='Envase', gestor=self.gil.usuario.funcionario)
        davi = Funcionario.objects.create(nome='Davi', matricula='3', cargo='X', setor=envase, cpf='33300000000')
        ferias = SolicitacaoFerias.objects.create(funcionario=davi, data_solicitada=date(2027, 3, 1), dias_solicitados=30)
        outro = self._pessoa('Olga', '2009', Setor.objects.create(nome='Outro'), 'gestor')

        self.client.force_login(outro)
        self.assertEqual(list(self.client.get(reverse('gestor_listar_ferias')).context['solicitacoes']), [])
        self._post(outro, 'gestor_aprovar_ferias', [ferias.id])
        ferias.refresh_from_db()
        self.assertEqual(ferias.status, 'pendente_gestor')

        self.client.force_login(self.gil)
        resposta = self.client.get(reverse('gestor_listar_ferias'))
        self.assertEqual(list(resposta.context['solicitacoes']), [ferias])
        self.assertEqual(resposta.context['badge_ferias_gestor'], 1)
        self._post(self.gil, 'gestor_aprovar_ferias', [ferias.id])
        ferias.refresh_from_db()
        self.assertEqual(ferias.status, 'pendente_rh')


class FolhaDoGestorTests(BaseAprovacao):
    def setUp(self):
        super().setUp()
        self.fechamento = self._abrir_calculado()
        self.linha = self.fechamento.linhas.get(funcionario=self.ana)

    def _salvar(self, user, valor, campo='premio_bonus'):
        self.client.force_login(user)
        resposta = self.client.post(reverse('folha:salvar_celula', args=[self.linha.id]), {'campo': campo, 'valor': valor})
        self.linha.refresh_from_db()
        return resposta

    def test_celula_do_gestor_so_vale_depois_do_rh(self):
        resposta = self._salvar(self.gil, '150,00')
        self.assertEqual((resposta.json()['texto'], resposta.json()['pendente']), ('', '→ 150,00'))
        self.assertIsNone(self.linha.premio_bonus)
        for user in (self.gil, self.rh):
            self.client.force_login(user)
            self.assertContains(self.client.get(reverse('folha:detalhe', args=[self.fechamento.id])), '→ 150,00')

        self._aprovar(self._pendente())
        self.linha.refresh_from_db()
        self.assertEqual(self.linha.premio_bonus, Decimal('150.00'))
        historico = AlteracaoCelula.objects.get()
        self.assertEqual((historico.alterado_por, historico.aprovado_por), (self.gil, self.rh))
        # Aprovada não vira valor do RH: o gestor pode pedir outra mudança.
        self.assertEqual(self._salvar(self.gil, '180,00').status_code, 200)

    def test_rejeitada_nao_muda_nada_e_exige_motivo(self):
        self._salvar(self.gil, '150,00')
        alteracao = self._pendente()
        self._post(self.rh, 'folha:analisar_alteracoes', dados={'acao': 'rejeitar', 'alteracao': alteracao.id})
        self.assertEqual(self._pendente(), alteracao)
        self._post(self.rh, 'folha:analisar_alteracoes', dados={'acao': 'rejeitar', 'alteracao': alteracao.id, 'motivo': 'Sem saldo'})
        alteracao.refresh_from_db()
        self.linha.refresh_from_db()
        self.assertEqual((alteracao.status, alteracao.observacao, self.linha.premio_bonus), ('rejeitada', 'Sem saldo', None))
        self.client.force_login(self.gil)
        self.assertContains(self.client.get(reverse('folha:alteracoes')), 'Sem saldo')

    def test_rh_e_dp_sao_definitivos_e_travam_a_celula(self):
        for user, valor in ((self.rh, '100,00'), (self.dp, '80,00')):
            with self.subTest(user=user.usuario.papel):
                AlteracaoCelula.objects.all().delete()
                self._salvar(self.gil, '150,00')
                pendente = self._pendente()
                self.assertEqual(self._salvar(user, valor).status_code, 200)
                pendente.refresh_from_db()
                self.assertEqual(pendente.status, 'superada')
                antes = self.linha.premio_bonus
                self.assertEqual(self._salvar(self.gil, '999,00').status_code, 403)
                self.assertEqual(self.linha.premio_bonus, antes)
                self.assertFalse(AlteracaoGestor.objects.filter(status='pendente').exists())
        self.assertEqual(self._salvar(self.rh, '90,00').status_code, 200)  # entre eles, passa por cima

    def test_nova_alteracao_troca_a_anterior_e_voltar_ao_valor_atual_desiste(self):
        self._salvar(self.gil, '150,00')
        self._salvar(self.gil, '200,00')
        self.assertEqual(self._pendente().valor_novo, '200,00')
        self.assertEqual(self._salvar(self.gil, '').json()['pendente'], '')
        self.assertFalse(AlteracaoGestor.objects.filter(status='pendente').exists())

    def test_todas_as_colunas_editaveis_passam_pela_aprovacao_em_lote(self):
        valores = {
            'moeda': '10,00', 'horas': '2:00', 'dias': '3', 'percentual': '30', 'sim': '1', 'vale_transporte': '6%',
        }
        from . import colunas
        editaveis = [c for c in colunas.COLUNAS if c.editavel]
        antes = {c.campo: colunas.exibir_da_linha(self.linha, c) for c in editaveis}
        for coluna in editaveis:
            valor = ('' if getattr(self.linha, coluna.campo) else '1') if coluna.tipo == 'sim_nao' else valores[coluna.tipo]
            self.assertEqual(self._salvar(self.gil, valor, coluna.campo).status_code, 200, coluna.campo)
        self.assertEqual({c.campo: colunas.exibir_da_linha(self.linha, c) for c in editaveis}, antes)
        pendentes = list(AlteracaoGestor.objects.filter(status='pendente'))
        self.assertEqual(len(pendentes), len(editaveis))

        self._aprovar(*pendentes)

        self.linha.refresh_from_db()
        for alteracao in AlteracaoGestor.objects.all():
            coluna = colunas.COLUNAS_POR_CAMPO[alteracao.dados['campo']]
            self.assertEqual(alteracao.status, 'aprovada')
            self.assertEqual(colunas.exibir_da_linha(self.linha, coluna), alteracao.valor_novo, coluna.campo)

    def test_competencia_nao_fecha_com_pendencia(self):
        self._salvar(self.gil, '150,00')
        self._post(self.rh, 'folha:fechar', [self.fechamento.id])
        self.fechamento.refresh_from_db()
        self.assertTrue(self.fechamento.aberto)
        self._aprovar(self._pendente())
        pedido = AjustePonto.objects.create(
            funcionario=self.ana, data=TERCA, tipo_evento='entrada', horario_ajustado='08:00', motivo='x', status='pendente_rh',
        )
        self._post(self.rh, 'folha:fechar', [self.fechamento.id])
        self.fechamento.refresh_from_db()
        self.assertTrue(self.fechamento.aberto)
        pedido.delete()
        self._post(self.rh, 'folha:fechar', [self.fechamento.id])
        self.fechamento.refresh_from_db()
        self.assertFalse(self.fechamento.aberto)

    def test_incluir_e_remover_pessoa_esperam_o_rh(self):
        self._salvar(self.gil, '150,00')
        self._post(self.gil, 'folha:remover_linha', [self.linha.id])
        self.assertTrue(self.fechamento.linhas.filter(funcionario=self.ana).exists())
        self._aprovar(AlteracaoGestor.objects.get(tipo='linha_remover'))
        self.assertFalse(self.fechamento.linhas.filter(funcionario=self.ana).exists())
        self.assertEqual(AlteracaoGestor.objects.get(tipo='celula').status, 'superada')

        self._post(self.gil, 'folha:incluir_funcionario', [self.fechamento.id], {'funcionario': self.ana.id})
        self.assertFalse(self.fechamento.linhas.filter(funcionario=self.ana).exists())
        self._aprovar(self._pendente())
        self.assertTrue(self.fechamento.linhas.filter(funcionario=self.ana).exists())

    def test_gestor_nao_aprova_e_so_ve_as_proprias(self):
        self._salvar(self.gil, '150,00')
        alteracao = self._pendente()
        self._aprovar(alteracao, user=self.gil)
        alteracao.refresh_from_db()
        self.assertEqual(alteracao.status, 'pendente')
        self.client.force_login(self._pessoa('Olga', '2009', self.setor, 'gestor'))
        self.assertEqual(self.client.get(reverse('folha:alteracoes')).context['pendentes'], [])


class PontoDoGestorTests(BaseAprovacao):
    def _batidas(self, dia):
        return [f'{timezone.localtime(e.momento):%H:%M}' for e in calcular_periodo(self.ana, dia, dia)['dias'][0]['marcacoes']]

    def _espelho(self, user, dia, **celulas):
        dados = {}
        for indice, (valor, origem) in celulas.items():
            dados[f'b_{dia:%Y%m%d}_{indice[1:]}'] = valor
            dados[f'o_{dia:%Y%m%d}_{indice[1:]}'] = origem
        return self._post(user, 'ponto:salvar_espelho', [self.ana.id], dados)

    def _espelho_na_tela(self, user):
        self.client.force_login(user)
        return self.client.get(
            reverse('ponto:listar_calculo') + f'?funcionario={self.ana.id}&data_inicio=2026-08-01&data_fim=2026-08-31',
        )

    def test_espelho_do_gestor_espera_o_rh_e_recalcula_a_folha(self):
        fechamento = self._abrir_calculado()
        self._espelho(self.gil, TERCA, c0=('08:00', ''), c1=('12:00', ''))
        self.assertEqual(self._batidas(TERCA), [])
        self.assertContains(self._espelho_na_tela(self.gil), '→ 08:00')
        self.assertContains(self._espelho_na_tela(self.rh), 'Aguardando a aprovação do RH')

        self._aprovar(*AlteracaoGestor.objects.all())

        self.assertEqual(self._batidas(TERCA), ['08:00', '12:00'])
        ajuste = AjustePonto.objects.first()
        self.assertEqual((ajuste.solicitado_por, ajuste.analisado_por), (self.gil, self.rh))
        self.assertTrue(fechamento.linhas.get(funcionario=self.ana).ponto_pendente)

    def test_correcao_encadeada_no_mesmo_lote(self):
        _bater(self.ana, self.equipamento, TERCA, '08:00', '12:00')
        ids = [e.marcacao_id for e in calcular_periodo(self.ana, TERCA, TERCA)['dias'][0]['marcacoes']]
        self._espelho(self.gil, TERCA, c0=('12:00', f'm{ids[0]}'), c1=('13:00', f'm{ids[1]}'))
        self._aprovar(*AlteracaoGestor.objects.all())
        self.assertEqual(self._batidas(TERCA), ['12:00', '13:00'])

    def test_lapis_e_lixeira_do_gestor(self):
        dados = {'data': TERCA.isoformat(), 'tipo_evento': 'entrada', 'horario_ajustado': '08:00', 'motivo': 'Esqueceu'}
        self._post(self.gil, 'ponto:ajustar_marcacao', [self.ana.id, TERCA.isoformat()], dados)
        self.assertEqual(self._batidas(TERCA), [])
        self._aprovar(self._pendente())
        self.assertEqual(self._batidas(TERCA), ['08:00'])
        self._post(self.gil, 'ponto:excluir_ajuste', [AjustePonto.objects.get().id])
        self.assertEqual(self._batidas(TERCA), ['08:00'])
        self._aprovar(self._pendente())
        self.assertEqual(self._batidas(TERCA), [])

    def test_batida_do_rh_o_gestor_nao_muda_nem_exclui(self):
        self._espelho(self.gil, TERCA, c0=('07:00', ''))
        self._espelho(self.rh, TERCA, c0=('08:00', ''))
        self.assertEqual(AlteracaoGestor.objects.get().status, 'superada')
        ajuste = AjustePonto.objects.get()
        self._espelho(self.gil, TERCA, c0=('09:00', f'a{ajuste.id}'))
        self._post(self.gil, 'ponto:excluir_ajuste', [ajuste.id])
        self.assertFalse(AlteracaoGestor.objects.filter(status='pendente').exists())
        self.assertNotContains(self._espelho_na_tela(self.gil), f'value="a{ajuste.id}"')
        self._espelho(self.dp, TERCA, c0=('08:10', f'a{ajuste.id}'))
        self.assertEqual(self._batidas(TERCA), ['08:10'])

    def test_batida_que_mudou_depois_do_pedido_nao_e_aplicada(self):
        self._espelho(self.gil, TERCA, c0=('08:00', ''))
        self._post(self.rh, 'ponto:ajustar_marcacao', [self.ana.id, TERCA.isoformat()], {
            'data': TERCA.isoformat(), 'tipo_evento': 'entrada', 'horario_ajustado': '08:00', 'motivo': 'x',
        })
        self._aprovar(self._pendente())
        self.assertEqual(self._pendente().status, 'pendente')
        self.assertEqual(self._batidas(TERCA), ['08:00'])

    def test_atestado_compensacao_e_jornada_esperam_o_rh(self):
        self._post(self.gil, 'lancar_atestado', [self.ana.id], {'data_inicio': '2026-08-05', 'data_fim': '2026-08-06'})
        self._post(self.gil, 'ponto:lancar_troca_de_dia', [self.ana.id], {'data_falta': '2026-08-07', 'data_compensacao': '2026-08-08'})
        novo = Horario.objects.create(numero=7002, nome='Novo')
        self._post(self.gil, 'ponto:atribuir_jornada', [self.ana.id], {'data_inicio': '2026-08-10', 'horario': novo.id})
        self.assertEqual((Atestado.objects.count(), TrocaDeDia.objects.count(), FuncionarioJornada.objects.count()), (0, 0, 1))

        self._aprovar(*AlteracaoGestor.objects.all())

        self.assertEqual(Atestado.objects.get().lancado_por, self.gil)
        self.assertEqual(TrocaDeDia.objects.get().lancado_por, self.gil)
        self.assertEqual(FuncionarioJornada.vigente_em(self.ana, date(2026, 8, 10)).horario, novo)

        # As exclusões também.
        self._post(self.gil, 'excluir_atestado', [Atestado.objects.get().id])
        self._post(self.gil, 'ponto:excluir_troca_de_dia', [TrocaDeDia.objects.get().id])
        self.assertEqual((Atestado.objects.count(), TrocaDeDia.objects.count()), (1, 1))
        self._aprovar(*AlteracaoGestor.objects.filter(status='pendente'))
        self.assertEqual((Atestado.objects.count(), TrocaDeDia.objects.count()), (0, 0))

    def test_atestado_e_compensacao_do_rh_o_gestor_nao_exclui(self):
        self._post(self.rh, 'lancar_atestado', [self.ana.id], {'data_inicio': '2026-08-05', 'data_fim': '2026-08-06'})
        self._post(self.rh, 'ponto:lancar_troca_de_dia', [self.ana.id], {'data_falta': '2026-08-07', 'data_compensacao': '2026-08-08'})
        self._post(self.gil, 'excluir_atestado', [Atestado.objects.get().id])
        self._post(self.gil, 'ponto:excluir_troca_de_dia', [TrocaDeDia.objects.get().id])
        self.assertFalse(AlteracaoGestor.objects.exists())

    def test_mes_fechado_nao_aceita_correcao_de_ninguem(self):
        self._espelho(self.rh, TERCA, c0=('08:00', ''))
        ajuste = AjustePonto.objects.get()
        fechamento = Fechamento.objects.create(competencia=AGOSTO, status='fechado')
        dados = {'data': '2026-08-05', 'tipo_evento': 'entrada', 'horario_ajustado': '08:00', 'motivo': 'x'}
        for user in (self.gil, self.rh, self.dp):
            self._post(user, 'ponto:ajustar_marcacao', [self.ana.id, '2026-08-05'], dados)
            self._espelho(user, TERCA, c1=('12:00', ''))
            self._post(user, 'ponto:excluir_ajuste', [ajuste.id])
        self.assertEqual(self._batidas(TERCA), ['08:00'])
        self.assertEqual((AjustePonto.objects.count(), AlteracaoGestor.objects.count()), (1, 0))
        self.assertNotContains(self._espelho_na_tela(self.rh), 'name="b_20260804_0"')

        services.reabrir(fechamento)
        self._espelho(self.rh, TERCA, c1=('12:00', ''))
        self.assertEqual(self._batidas(TERCA), ['08:00', '12:00'])

    def test_saida_da_madrugada_do_dia_1_pertence_ao_mes_anterior(self):
        # Turno de 31/08 em aberto: a saída lançada em 01/09 muda a folha de agosto, que está fechada.
        _bater(self.ana, self.equipamento, date(2026, 8, 31), '22:00')
        Fechamento.objects.create(competencia=AGOSTO, status='fechado')
        ajuste = AjustePonto.objects.create(
            funcionario=self.ana, data=date(2026, 9, 1), tipo_evento='saida', horario_ajustado='05:00', motivo='x',
            status='pendente_rh',
        )
        self._post(self.rh, 'ponto:aprovar_ajuste', [ajuste.id])
        ajuste.refresh_from_db()
        self.assertEqual(ajuste.status, 'pendente_rh')


class AtestadoPassaPeloGestorTests(BaseAprovacao):
    def _enviar(self):
        with tempfile.TemporaryDirectory() as pasta, self.settings(MEDIA_ROOT=pasta):
            self._post(self.user_ana, 'enviar_atestado', dados={
                'data_referencia': '2026-08-04',
                'arquivo': SimpleUploadedFile('atestado.pdf', b'%PDF-1.4 teste', content_type='application/pdf'),
            })
        return Documento.objects.latest('id')

    def test_gestor_confere_e_o_rh_valida(self):
        documento = self._enviar()
        self.assertEqual(documento.status, 'pendente_gestor')
        self._post(self.rh, 'aprovar_documento', [documento.id])
        documento.refresh_from_db()
        self.assertEqual(documento.status, 'pendente_gestor')

        self.client.force_login(self.gil)
        tela = self.client.get(reverse('ponto:ajustes_pendentes'))
        self.assertContains(tela, reverse('encaminhar_atestado', args=[documento.id]))
        self.assertEqual(tela.context['badge_ajustes_pendentes'], 1)
        self._post(self.gil, 'encaminhar_atestado', [documento.id])
        documento.refresh_from_db()
        self.assertEqual((documento.status, documento.analisado_por_gestor), ('pendente', self.gil))
        self._post(self.rh, 'aprovar_documento', [documento.id])
        documento.refresh_from_db()
        self.assertEqual(documento.status, 'aprovado')

    def test_gestor_recusa_com_motivo_e_de_fora_nao_mexe(self):
        documento = self._enviar()
        olga = self._pessoa('Olga', '2009', Setor.objects.create(nome='Outro'), 'gestor')
        self.assertEqual(self._post(olga, 'encaminhar_atestado', [documento.id]).status_code, 404)
        self._post(self.gil, 'recusar_atestado', [documento.id], {'motivo': 'Ilegível'})
        documento.refresh_from_db()
        self.assertEqual((documento.status, documento.motivo_rejeicao), ('rejeitado', 'Ilegível'))

    def test_sem_gestor_vai_direto_ao_rh(self):
        Usuario.objects.filter(user=self.gil).update(papel='colaborador')
        self.assertEqual(self._enviar().status, 'pendente')
