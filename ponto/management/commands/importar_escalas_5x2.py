import re
import unicodedata
from datetime import date, time

import openpyxl
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from funcionarios.models import Funcionario
from ponto.models import FuncionarioJornada, Horario, HorarioDia
from ponto.miniatura_horario import nome_padrao, proximo_numero

# Nome na planilha -> nome no cadastro, quando a planilha traz o nome incompleto.
APELIDOS = {
    'IGOR ROCHA DE SA': 'IGOR ROCHA DE SA SILVA',
    'FLAVIO RENAN MONTEIRO DA SILVA': 'FLAVIO RENAM MONTEIRO DA SILVA',
    'MATHEUS VIEIRA DA SILVA': 'MATEUS VIEIRA DA SILVA',
}

ABA_PRODUCAO = 'Escala 5x2'


class _PorPessoa(dict):
    """Dicionário nome -> escala em que o apelido e o nome completo são a mesma chave,
    para a última planilha lida valer por cima (e não a ordem alfabética)."""

    def __setitem__(self, nome, valor):
        super().__setitem__(APELIDOS.get(nome, nome), valor)


def _normaliza(valor):
    sem_acento = unicodedata.normalize('NFKD', valor or '').encode('ascii', 'ignore').decode('ascii')
    return re.sub(r'\s+', ' ', sem_acento).strip().upper()


def _pares(texto):
    """'07:00-11:00 12:00-16:24' -> ((07:00, 11:00), (12:00, 16:24)); 'DSR' -> ()."""
    pares = []
    for trecho in re.findall(r'(\d{1,2}:\d{2})-(\d{1,2}:\d{2})', texto or ''):
        pares.append(tuple(time(*map(int, hora.split(':'))) for hora in trecho))
    return tuple(pares)


def _hora(valor):
    """Célula de hora: pode vir como time ou como texto 'HH:MM'."""
    if isinstance(valor, time):
        return valor.replace(second=0, microsecond=0)
    return time(*map(int, str(valor).strip().split(':')[:2]))


def _grade(textos_dias):
    return tuple(_pares(texto) for texto in textos_dias)


class Command(BaseCommand):
    help = (
        'Importa as escalas 5x2 (fim da 6x1) das planilhas "ESCALA - PRODUÇÃO 5X2" e '
        '"planilha_horarios_setores": cria os horários que ainda não existem e abre uma nova '
        'FuncionarioJornada a partir de --data-inicio para cada pessoa. Casa por nome normalizado. '
        'Não mexe em quem está em 12x36 (salvo --incluir-12x36). Quem aparece nas duas abas fica com '
        'o horário da aba de Produção; a planilha de setores vale por cima das duas.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--escala', required=True, help='Planilha com as abas "Escala 5x2" e "Administrativos 5x2".')
        parser.add_argument('--setores', required=True, help='Planilha de exceções por setor (Setor, Dias, Entrada, ..., Colaboradores).')
        parser.add_argument(
            '--qualidade',
            help='Planilha "QUALIDADE - HORARIOS" (Qualidade e P&D). Vale por cima das outras duas.',
        )
        parser.add_argument(
            '--turmas',
            help='Planilha "Escala_Horarios_Carregamento_HoraNoturna" (ADM e Turmas 1 a 6). Vale por cima de todas as outras.',
        )
        parser.add_argument('--data-inicio', required=True, help='AAAA-MM-DD: a partir de quando a escala nova vale.')
        parser.add_argument('--incluir-12x36', action='store_true', help='Também troca quem hoje está em 12x36.')
        parser.add_argument(
            '--incluir-12x36-de', nargs='+', default=[], metavar='NOME',
            help='Nomes (completos) de quem está em 12x36 e deve trocar mesmo assim, sem liberar o resto.',
        )
        parser.add_argument('--dry-run', action='store_true', help='Só mostra o que faria, não grava nada.')

    # ---------------------------------------------------------------- leitura
    def _ler_escala(self, caminho):
        wb = openpyxl.load_workbook(caminho, data_only=True)
        por_aba = {}
        for ws in wb:
            cabecalho = [c.value for c in ws[8]]
            if 'Segunda' not in cabecalho:
                raise CommandError(f'Aba "{ws.title}": não achei a coluna "Segunda" na linha 8.')
            i0 = cabecalho.index('Segunda')
            pessoas = {}
            for linha in ws.iter_rows(min_row=9, values_only=True):
                if linha[0] is None or not linha[1]:
                    continue
                pessoas[_normaliza(linha[1])] = _grade(linha[i0:i0 + 7])
            por_aba[ws.title] = pessoas
        if ABA_PRODUCAO not in por_aba:
            raise CommandError(f'Não achei a aba "{ABA_PRODUCAO}".')
        return por_aba

    def _ler_setores(self, caminho):
        """Devolve [(grade, [nomes parciais em maiúsculo sem acento])]."""
        ws = openpyxl.load_workbook(caminho, data_only=True).active
        regras = []
        for setor, dias, entrada, intervalo, retorno, saida, colaboradores in ws.iter_rows(min_row=2, values_only=True):
            if not setor:
                continue
            if _normaliza(dias) != 'SEGUNDA A SEXTA':
                raise CommandError(f'Setor {setor}: só sei ler "Segunda a sexta", veio "{dias}".')
            dia = ((_hora(entrada), _hora(intervalo)), (_hora(retorno), _hora(saida)))
            grade = (dia,) * 5 + ((), ())
            partes = re.split(r',| e ', colaboradores)
            regras.append((setor, grade, [_normaliza(p) for p in partes if p.strip()]))
        return regras

    def _ler_qualidade(self, caminho):
        """Devolve [(rótulo, grade, [nomes completos normalizados])] da planilha da Qualidade."""
        ws = openpyxl.load_workbook(caminho, data_only=True).active
        regras = []
        for linha in ws.iter_rows(min_row=5, values_only=True):
            dias, entrada, almoco, saida, sab_entrada, sab_saida, _lanche, nomes = linha[:8]
            if not dias or not nomes:
                continue
            ini_almoco, fim_almoco = (_hora(h) for h in re.findall(r'\d{1,2}:\d{2}', almoco or ''))
            dia = ((_hora(entrada), ini_almoco), (fim_almoco, _hora(saida)))
            tipo = _normaliza(dias)
            if tipo == 'SEGUNDA A SEXTA':
                grade = (dia,) * 5 + ((), ())
            elif tipo == 'TERCA A SEXTA + SABADO' and sab_entrada and sab_saida:
                grade = ((),) + (dia,) * 4 + (((_hora(sab_entrada), _hora(sab_saida)),), ())
            else:
                raise CommandError(f'Qualidade: não sei ler os dias "{dias}".')
            lista = [_normaliza(n) for n in nomes.split(',') if n.strip()]
            regras.append((tipo, grade, lista))
        return regras

    def _ler_turmas(self, caminho):
        """
        Quadro de turmas: a lista de colaboradores (colunas A/B, com a turma) e uma
        tabela de horário por turma ("Turma N" ou "ADM" acima de "1ª Entrada ...", seis
        linhas seg..sáb). Domingo não aparece em nenhuma tabela: folga. Dia sem 1ª
        saída/2ª entrada é um turno só (1ª entrada até a 2ª saída).
        Devolve ({rótulo: grade}, [(nome normalizado, rótulo)]).
        """
        ws = openpyxl.load_workbook(caminho, data_only=True).active
        dias = ['SEG', 'TER', 'QUA', 'QUI', 'SEX', 'SAB']
        grades = {}
        for linha in ws.iter_rows():
            for celula in linha:
                valor = celula.value
                if not (isinstance(valor, str) and re.fullmatch(r'(Turma \d+|ADM)', valor.strip())):
                    continue
                vizinha = ws.cell(row=celula.row, column=celula.column + 1).value
                if not (isinstance(vizinha, str) and 'ENTRADA' in _normaliza(vizinha)):
                    continue
                grade = []
                for deslocamento, dia in enumerate(dias, start=1):
                    rotulo = ws.cell(row=celula.row + deslocamento, column=celula.column).value
                    if _normaliza(str(rotulo))[:3] != dia:
                        raise CommandError(f'Turmas: {valor} linha {celula.row + deslocamento}: esperava "{dia}", veio "{rotulo}".')
                    e1, s1, e2, s2 = (ws.cell(row=celula.row + deslocamento, column=celula.column + c).value for c in range(1, 5))
                    if e1 is None or _normaliza(str(e1)) == 'FOLGA':
                        grade.append(())
                    elif s1 is None and e2 is None:
                        grade.append(((_hora(e1), _hora(s2)),))
                    else:
                        grade.append(((_hora(e1), _hora(s1)), (_hora(e2), _hora(s2))))
                grades[valor.strip()] = tuple(grade) + ((),)
        pessoas = []
        for nome, rotulo in ws.iter_rows(min_row=3, max_col=2, values_only=True):
            if nome and isinstance(rotulo, str) and re.fullmatch(r'(Turma \d+|ADM)', rotulo.strip()):
                pessoas.append((_normaliza(nome), rotulo.strip()))
        faltando = {r for _, r in pessoas} - set(grades)
        if faltando:
            raise CommandError(f'Turmas sem tabela de horário na planilha: {sorted(faltando)}')
        return grades, pessoas

    # -------------------------------------------------------------- horários
    def _horario_para(self, grade, cache):
        if grade in cache:
            return cache[grade]
        for horario in Horario.objects.filter(eh_12x36=False).prefetch_related('dias'):
            if self._grade_do_horario(horario) == grade:
                cache[grade] = (horario, False)
                return cache[grade]
        horario = Horario.objects.create(
            numero=proximo_numero(), considerar_feriados=True, separar_normais_noturnas=True,
        )
        for dia_semana, pares in enumerate(grade, start=1):
            campos = {}
            for n, (entrada, saida) in enumerate(pares, start=1):
                campos[f'entrada{n}'] = entrada
                campos[f'saida{n}'] = saida
            HorarioDia.objects.create(horario=horario, dia_semana=dia_semana, **campos)
        horario.nome = nome_padrao(horario)
        horario.save(update_fields=['nome'])
        cache[grade] = (horario, True)
        return cache[grade]

    @staticmethod
    def _grade_do_horario(horario):
        dias = {d.dia_semana: d for d in horario.dias.all()}
        grade = []
        for dia_semana in range(1, 8):
            d = dias.get(dia_semana)
            horas = [getattr(d, c) for c in ('entrada1', 'saida1', 'entrada2', 'saida2', 'entrada3', 'saida3')] if d else []
            horas = [h for h in horas if h]
            grade.append(tuple((horas[i], horas[i + 1]) for i in range(0, len(horas) - 1, 2)))
        return tuple(grade)

    # ----------------------------------------------------------------- corpo
    def handle(self, *args, **opts):
        try:
            data_inicio = date.fromisoformat(opts['data_inicio'])
        except ValueError:
            raise CommandError('--data-inicio precisa estar no formato AAAA-MM-DD.')

        por_aba = self._ler_escala(opts['escala'])
        regras_setor = self._ler_setores(opts['setores'])

        # nome -> (grade, origem). A aba de Produção vence nas duplicadas.
        alvo = _PorPessoa()
        for titulo, pessoas in por_aba.items():
            if titulo == ABA_PRODUCAO:
                continue
            for nome, grade in pessoas.items():
                alvo[nome] = (grade, titulo)
        for nome, grade in por_aba[ABA_PRODUCAO].items():
            alvo[nome] = (grade, ABA_PRODUCAO)

        cadastro = {}
        for f in Funcionario.objects.all():
            cadastro.setdefault(_normaliza(f.nome), []).append(f)

        def achar(nome):
            return cadastro.get(nome, [])

        # A planilha de setores vale por cima: casa por nome completo ou pelo começo do nome.
        for setor, grade, nomes in regras_setor:
            for parcial in nomes:
                candidatos = [n for n in cadastro if n == parcial or n.startswith(parcial + ' ')]
                if len(candidatos) != 1:
                    self.stdout.write(self.style.WARNING(
                        f'Setores/{setor}: "{parcial}" casou com {len(candidatos)} cadastros -- ignorado.'))
                    continue
                alvo[candidatos[0]] = (grade, f'setores/{setor}')

        if opts['qualidade']:
            for tipo, grade, nomes in self._ler_qualidade(opts['qualidade']):
                for nome in nomes:
                    if nome not in cadastro:
                        self.stdout.write(self.style.WARNING(f'Qualidade: "{nome}" não tem cadastro -- ignorado.'))
                        continue
                    alvo[nome] = (grade, 'qualidade')

        if opts['turmas']:
            grades, pessoas = self._ler_turmas(opts['turmas'])
            for nome, rotulo in pessoas:
                alvo[nome] = (grades[rotulo], f'turmas/{rotulo}')

        liberados_12x36 = {_normaliza(n) for n in opts['incluir_12x36_de']}

        cache = {}
        sem_cadastro, ja_estava, em_12x36, mudancas = [], [], [], []
        inativos, com_jornada_futura = [], []
        ambiguos = []
        with transaction.atomic():
            for nome, (grade, origem) in sorted(alvo.items()):
                funcionarios = achar(nome)
                if not funcionarios:
                    sem_cadastro.append(f'{nome} ({origem})')
                    continue
                if len(funcionarios) > 1:
                    ambiguos.append(nome)
                    continue
                funcionario = funcionarios[0]
                if funcionario.status == 'inativo':
                    inativos.append(funcionario.nome)
                    continue
                if funcionario.jornadas.filter(data_inicio__gt=data_inicio).exists():
                    com_jornada_futura.append(funcionario.nome)
                atual = funcionario.jornadas.filter(data_inicio__lte=data_inicio).order_by('-data_inicio').first()
                if atual and atual.horario.eh_12x36 and not opts['incluir_12x36'] and nome not in liberados_12x36:
                    em_12x36.append(funcionario.nome)
                    continue
                horario, criado = self._horario_para(grade, cache)
                if atual and atual.horario_id == horario.id:
                    ja_estava.append(funcionario.nome)
                    continue
                FuncionarioJornada.objects.update_or_create(
                    funcionario=funcionario, data_inicio=data_inicio, defaults={'horario': horario},
                )
                mudancas.append((funcionario, atual.horario if atual else None, horario, origem))

            self.stdout.write(f'\nHorários novos criados: {[h.numero for h, novo in cache.values() if novo]}')
            for funcionario, antes, depois, origem in mudancas:
                self.stdout.write(f'  {funcionario.matricula} {funcionario.nome[:38]:38} {antes.numero if antes else "-":>5} -> {depois.numero} ({origem})')
            self.stdout.write(self.style.SUCCESS(f'\nJornadas gravadas a partir de {data_inicio}: {len(mudancas)}'))
            if ja_estava:
                self.stdout.write(f'Já estavam nesse horário: {len(ja_estava)}')
            if em_12x36:
                self.stdout.write(self.style.WARNING(f'Mantidos em 12x36 (não alterados): {em_12x36}'))
            if sem_cadastro:
                self.stdout.write(self.style.WARNING(f'Sem cadastro, ficaram de fora: {sem_cadastro}'))
            if inativos:
                self.stdout.write(self.style.WARNING(f'Inativos, ficaram de fora: {inativos}'))
            if com_jornada_futura:
                self.stdout.write(self.style.WARNING(
                    f'Já têm jornada marcada para depois de {data_inicio} (a nova fica por baixo dela, confira): {com_jornada_futura}'))
            if ambiguos:
                self.stdout.write(self.style.WARNING(f'Nome repetido no cadastro, ficaram de fora: {ambiguos}'))

            if opts['dry_run']:
                transaction.set_rollback(True)
                self.stdout.write(self.style.WARNING('--dry-run: nada foi gravado.'))
