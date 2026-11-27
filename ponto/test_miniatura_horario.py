"""
Miniatura do horário na tela Espelho e cálculo (pedido de 27/11/2026): ver de
segunda a domingo o horário que a pessoa deve seguir, conferir o escolhido em
"Nova jornada" e cadastrar um horário novo digitando a grade, sem sair da tela.
"""
import json
from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from funcionarios.models import Funcionario, Setor, Usuario

from .miniatura_horario import miniatura, nome_padrao, proximo_numero
from .models import FuncionarioJornada, Horario, HorarioDia

SEXTA_MAIS_CEDO = {  # o horário 1002 real: de segunda a quinta até 17:00, sexta até 16:00
    'entrada1': '07:00', 'saida1': '11:30', 'entrada2': '12:30', 'saida2': '15:00', 'entrada3': '15:20', 'saida3': '17:00',
}


def _criar_horario(numero, nome='', sexta_saida3='16:00', eh_12x36=False):
    horario = Horario.objects.create(numero=numero, nome=nome, eh_12x36=eh_12x36)
    for dia in range(1, 6):
        horas = dict(SEXTA_MAIS_CEDO)
        if dia == 5:
            horas['saida3'] = sexta_saida3
        HorarioDia.objects.create(horario=horario, dia_semana=dia, **horas)
    for dia in (6, 7):
        HorarioDia.objects.create(horario=horario, dia_semana=dia)
    return horario


def _post_horario(numero, nome='', **extras):
    """POST da janela "Novo horário": a grade de 7 dias, com segunda a quinta iguais e a sexta saindo 16:00."""
    dados = {
        'numero': str(numero), 'nome': nome,
        'dias-TOTAL_FORMS': '7', 'dias-INITIAL_FORMS': '0', 'dias-MIN_NUM_FORMS': '0', 'dias-MAX_NUM_FORMS': '7',
    }
    for i in range(7):
        dados[f'dias-{i}-dia_semana'] = str(i + 1)
        for campo, valor in SEXTA_MAIS_CEDO.items():
            dados[f'dias-{i}-{campo}'] = valor if i < 5 else ''
    dados['dias-4-saida3'] = '16:00'
    dados.update(extras)
    return dados


class MiniaturaTests(TestCase):
    def test_grade_de_segunda_a_domingo_com_as_horas_de_cada_dia(self):
        horario = _criar_horario(1002, nome='07:00/11:30/12:30/15:00/15:20/17:00')

        dados = miniatura(Horario.objects.prefetch_related('dias').get(id=horario.id))

        self.assertEqual(dados['titulo'], '1002 - 07:00/11:30/12:30/15:00/15:20/17:00')
        self.assertEqual([dia['sigla'] for dia in dados['dias']], ['Seg', 'Ter', 'Qua', 'Qui', 'Sex', 'Sáb', 'Dom'])
        self.assertEqual(dados['dias'][0]['horas'], ['07:00', '11:30', '12:30', '15:00', '15:20', '17:00'])
        self.assertEqual(dados['dias'][4]['horas'][5], '16:00')
        self.assertEqual(dados['dias'][5]['horas'], [''] * 6)
        # 4h30 + 2h30 + 1h40 = 8h40 de segunda a quinta; a sexta, uma hora a menos.
        self.assertEqual(dados['dias'][0]['segundos'], 8 * 3600 + 40 * 60)
        self.assertEqual(dados['dias'][4]['segundos'], 7 * 3600 + 40 * 60)
        self.assertEqual(dados['dias'][6]['segundos'], 0)
        self.assertEqual(dados['segundos_semana'], 4 * (8 * 3600 + 40 * 60) + 7 * 3600 + 40 * 60)

    def test_12x36_nao_tem_total_da_semana(self):
        horario = _criar_horario(1001, eh_12x36=True)

        self.assertIsNone(miniatura(horario)['segundos_semana'])

    def test_dia_sem_registro_aparece_vazio(self):
        horario = Horario.objects.create(numero=1007)

        dados = miniatura(horario)

        self.assertEqual(len(dados['dias']), 7)
        self.assertTrue(all(dia['horas'] == [''] * 6 and dia['segundos'] == 0 for dia in dados['dias']))

    def test_nome_padrao_e_o_primeiro_dia_trabalhado(self):
        horario = Horario.objects.create(numero=1016)
        HorarioDia.objects.create(horario=horario, dia_semana=1)
        HorarioDia.objects.create(horario=horario, dia_semana=2, entrada1='07:00', saida1='11:00')

        self.assertEqual(nome_padrao(horario), '07:00/11:00')
        self.assertEqual(nome_padrao(Horario.objects.create(numero=1004)), '')

    def test_proximo_numero(self):
        self.assertEqual(proximo_numero(), 1)
        _criar_horario(1048)
        self.assertEqual(proximo_numero(), 1049)


class _ComFuncionario(TestCase):
    def setUp(self):
        self.setor = Setor.objects.create(nome='Produção')
        self.funcionario = Funcionario.objects.create(
            nome='Meire Teste', matricula='183', cargo='Operadora', setor=self.setor, cpf='18300000001',
        )
        self.horario = _criar_horario(1002, nome='07:00/11:30/12:30/15:00/15:20/17:00')
        FuncionarioJornada.objects.create(funcionario=self.funcionario, data_inicio=date(2026, 1, 5), horario=self.horario)

    def _entrar(self, papel, cpf, **extras):
        pessoa = Funcionario.objects.create(nome=f'{papel} teste', cargo=papel, setor=self.setor, cpf=cpf)
        user = User.objects.create_user(username=cpf, password='senha-forte-123')
        Usuario.objects.create(user=user, funcionario=pessoa, papel=papel, **extras)
        self.client.force_login(user)
        return pessoa

    def _tela(self, **parametros):
        return self.client.get(reverse('ponto:listar_calculo'), {
            'funcionario': self.funcionario.id, 'data_inicio': '2026-11-02', 'data_fim': '2026-11-06', **parametros,
        })


class EspelhoMostraMiniaturaTests(_ComFuncionario):
    def test_rh_ve_o_horario_da_jornada_e_pode_criar_horario(self):
        self._entrar('rh', '90000000001')

        resposta = self._tela()

        self.assertContains(resposta, f'data-ver-horario="{self.horario.id}"')
        self.assertContains(resposta, 'desde 05/01/2026')
        self.assertContains(resposta, 'data-ver-horario-do-select title=')
        # Dados de todos os horários, para a miniatura do que for escolhido em "Nova jornada".
        self.assertContains(resposta, 'id="miniaturas-horarios"')
        dados = resposta.context['miniaturas']
        self.assertEqual([h['numero'] for h in dados], [1002])
        json.dumps(dados)  # vai para a página como JSON
        # Janela "Novo horário": posta no cadastro de horário e volta para esta tela.
        self.assertContains(resposta, 'id="modal-novo-horario"')
        self.assertContains(resposta, 'data-novo-horario title=')
        self.assertContains(resposta, 'data-criar-a-partir title=')
        self.assertContains(resposta, f'action="{reverse("ponto:cadastrar_horario")}"')
        self.assertContains(resposta, 'name="proxima"')
        self.assertContains(resposta, 'name="dias-4-saida3"')
        self.assertContains(resposta, 'value="1003"')  # número sugerido: o maior + 1

    def test_gestor_ve_a_miniatura_mas_nao_cria_horario(self):
        gestor = self._entrar('gestor', '90000000002')
        self.setor.gestor = gestor
        self.setor.save()

        resposta = self._tela()

        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, f'data-ver-horario="{self.horario.id}"')
        # O script da página cita os seletores; o que não pode aparecer são os elementos.
        self.assertNotContains(resposta, 'id="modal-novo-horario"')
        self.assertNotContains(resposta, 'data-novo-horario title=')
        self.assertNotContains(resposta, 'data-criar-a-partir title=')
        self.assertNotContains(resposta, 'name="dias-0-entrada1"')

    def test_sem_jornada_nao_tem_botao_ver_horario(self):
        self._entrar('rh', '90000000003')
        FuncionarioJornada.objects.filter(funcionario=self.funcionario).delete()

        resposta = self._tela()

        self.assertNotContains(resposta, 'data-ver-horario="')
        self.assertContains(resposta, 'Nenhuma jornada cadastrada')

    def test_horario_criado_vem_escolhido_em_nova_jornada(self):
        self._entrar('rh', '90000000004')
        novo = _criar_horario(1049, nome='Sai 17h na sexta', sexta_saida3='17:00')

        resposta = self._tela(novo_horario=novo.id)

        self.assertContains(resposta, f'<option value="{novo.id}" selected>')
        self.assertContains(resposta, 'cadastrado e já escolhido abaixo')

    def test_novo_horario_invalido_e_ignorado(self):
        self._entrar('rh', '90000000005')

        for valor in ('abc', '²', '99999999999999999999', '999'):
            resposta = self._tela(novo_horario=valor)
            self.assertEqual(resposta.status_code, 200)
            self.assertIsNone(resposta.context['novo_horario'])


class CadastrarHorarioPelaJanelaTests(_ComFuncionario):
    def setUp(self):
        super().setUp()
        self._entrar('rh', '90000000010')
        self.proxima = f"{reverse('ponto:listar_calculo')}?funcionario={self.funcionario.id}&data_inicio=2026-11-01"

    def test_salva_e_volta_para_o_espelho_com_o_horario_escolhido(self):
        resposta = self.client.post(reverse('ponto:cadastrar_horario'), _post_horario(1049, proxima=self.proxima))

        horario = Horario.objects.get(numero=1049)
        self.assertRedirects(resposta, f'{self.proxima}&novo_horario={horario.id}', fetch_redirect_response=False)
        self.assertEqual(horario.dias.get(dia_semana=5).saida3.strftime('%H:%M'), '16:00')
        self.assertTrue(horario.dias.get(dia_semana=6).folga)
        # Sem nome: fica com os horários do primeiro dia trabalhado, como os do Secullum.
        self.assertEqual(horario.nome, '07:00/11:30/12:30/15:00/15:20/17:00')

    def test_nome_digitado_e_mantido(self):
        self.client.post(reverse('ponto:cadastrar_horario'), _post_horario(1049, nome='5x2 sai 16h na sexta', proxima=self.proxima))

        self.assertEqual(Horario.objects.get(numero=1049).nome, '5x2 sai 16h na sexta')

    def test_proxima_troca_o_novo_horario_anterior(self):
        anterior = f'{self.proxima}&novo_horario=7'

        resposta = self.client.post(reverse('ponto:cadastrar_horario'), _post_horario(1049, proxima=anterior))

        horario = Horario.objects.get(numero=1049)
        self.assertRedirects(resposta, f'{self.proxima}&novo_horario={horario.id}', fetch_redirect_response=False)

    def test_proxima_de_outro_site_e_ignorada(self):
        resposta = self.client.post(reverse('ponto:cadastrar_horario'), _post_horario(1049, proxima='https://exemplo.com/'))

        self.assertRedirects(resposta, reverse('ponto:listar_horarios'), fetch_redirect_response=False)

    def test_com_erro_mostra_a_pagina_do_horario_e_guarda_a_volta(self):
        dados = _post_horario(1002, proxima=self.proxima)  # número já usado

        resposta = self.client.post(reverse('ponto:cadastrar_horario'), dados)

        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(Horario.objects.filter(numero=1002).count(), 1)
        self.assertContains(resposta, f'name="proxima" value="{self.proxima.replace("&", "&amp;")}"')
        self.assertContains(resposta, 'value="16:00"')  # o que foi digitado continua lá

    def test_par_incompleto_nao_salva(self):
        dados = _post_horario(1049, proxima=self.proxima)
        dados['dias-4-saida3'] = ''  # sexta: entrou 15:20 e não tem saída

        resposta = self.client.post(reverse('ponto:cadastrar_horario'), dados)

        self.assertEqual(resposta.status_code, 200)
        self.assertFalse(Horario.objects.filter(numero=1049).exists())
        self.assertContains(resposta, 'O 3º par está incompleto')

    def test_gestor_nao_cadastra_horario(self):
        gestor = self._entrar('gestor', '90000000011')
        self.setor.gestor = gestor
        self.setor.save()

        self.client.post(reverse('ponto:cadastrar_horario'), _post_horario(1049, proxima=self.proxima))

        self.assertFalse(Horario.objects.filter(numero=1049).exists())

    def test_pagina_de_novo_horario_sugere_o_proximo_numero(self):
        resposta = self.client.get(reverse('ponto:cadastrar_horario'))

        self.assertContains(resposta, 'value="1003"')
