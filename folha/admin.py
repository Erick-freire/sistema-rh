from django.contrib import admin

from .models import (
    AlteracaoCelula, AlteracaoGestor, Fechamento, Justificativa, LinhaFechamento, MembroPremioPrograma, MembroPremioSafra,
    PeriodoJustificado, RegraPremio, RegraPremioPrograma, RegraPremioSafra,
)


class SoLeituraAdmin(admin.ModelAdmin):
    """Histórico: um rastro que se edita não é rastro."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AlteracaoCelula)
class AlteracaoCelulaAdmin(SoLeituraAdmin):
    """Histórico da grade da folha."""

    list_display = ('alterado_em', 'linha', 'campo', 'valor_anterior', 'valor_novo', 'alterado_por', 'aprovado_por')
    list_filter = ('linha__fechamento', 'campo')
    search_fields = ('linha__nome', 'linha__matricula')
    list_select_related = ('linha', 'alterado_por', 'aprovado_por')


@admin.register(AlteracaoGestor)
class AlteracaoGestorAdmin(SoLeituraAdmin):
    """Aprovar e rejeitar é na aba "Alterações dos gestores", que aplica a mudança."""

    list_display = ('solicitado_em', 'funcionario', 'descricao', 'valor_anterior', 'valor_novo', 'status', 'solicitado_por')
    list_filter = ('status', 'tipo')
    search_fields = ('funcionario__nome', 'funcionario__matricula')
    list_select_related = ('funcionario', 'solicitado_por')


@admin.register(Fechamento)
class FechamentoAdmin(admin.ModelAdmin):
    list_display = ('competencia', 'status', 'criado_em', 'fechado_em')
    list_filter = ('status',)


@admin.register(LinhaFechamento)
class LinhaFechamentoAdmin(admin.ModelAdmin):
    list_display = ('nome', 'matricula', 'fechamento')
    list_filter = ('fechamento',)
    search_fields = ('nome', 'matricula')


@admin.register(RegraPremio)
class RegraPremioAdmin(admin.ModelAdmin):
    list_display = ('tipo', 'setor', 'cargo', 'funcionario', 'valor', 'vigente_de', 'vigente_ate')
    list_filter = ('tipo', 'setor')
    search_fields = ('cargo', 'funcionario__nome')


class MembroPremioProgramaInline(admin.TabularInline):
    model = MembroPremioPrograma
    raw_id_fields = ('funcionario',)
    readonly_fields = ('incluido_em', 'incluido_por')
    extra = 0


@admin.register(RegraPremioPrograma)
class RegraPremioProgramaAdmin(admin.ModelAdmin):
    list_display = ('cargo', 'valor', 'atualizado_em')
    search_fields = ('cargo', 'membros__funcionario__nome')
    inlines = [MembroPremioProgramaInline]


class MembroPremioSafraInline(admin.TabularInline):
    model = MembroPremioSafra
    raw_id_fields = ('funcionario',)
    readonly_fields = ('incluido_em', 'incluido_por')
    extra = 0


@admin.register(RegraPremioSafra)
class RegraPremioSafraAdmin(admin.ModelAdmin):
    list_display = ('nome', 'percentual', 'vigente_de', 'vigente_ate', 'atualizado_em')
    search_fields = ('nome', 'membros__funcionario__nome')
    inlines = [MembroPremioSafraInline]


class PeriodoJustificadoInline(admin.TabularInline):
    model = PeriodoJustificado
    extra = 0
    raw_id_fields = ('funcionario',)
    readonly_fields = ('lancado_por', 'alterado_em')


@admin.register(Justificativa)
class JustificativaAdmin(admin.ModelAdmin):
    """A tela do dia a dia é a aba Justificativas do fechamento: lá ela bloqueia mês com a folha fechada."""

    list_display = ('nome', 'atualizado_em')
    search_fields = ('nome', 'periodos__funcionario__nome')
    inlines = [PeriodoJustificadoInline]
