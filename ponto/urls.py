from django.urls import path

from . import compensar_extras, views

app_name = 'ponto'

urlpatterns = [
    path('equipamentos/', views.listar_equipamentos_view, name='listar_equipamentos'),
    path('equipamentos/novo/', views.cadastrar_equipamento_view, name='cadastrar_equipamento'),
    path('equipamentos/<int:equipamento_id>/editar/', views.editar_equipamento_view, name='editar_equipamento'),
    path('equipamentos/<int:equipamento_id>/testar-conexao/', views.testar_conexao_equipamento_view, name='testar_conexao_equipamento'),
    path('equipamentos/<int:equipamento_id>/alternar-status/', views.alternar_status_equipamento_view, name='alternar_status_equipamento'),
    path('equipamentos/<int:equipamento_id>/excluir/', views.excluir_equipamento_view, name='excluir_equipamento'),
    path('equipamentos/enviar-todos/', views.enviar_todos_view, name='enviar_todos'),
    path('equipamentos/receber-todos/', views.receber_todos_view, name='receber_todos'),
    path('equipamentos/<int:equipamento_id>/enviar/', views.enviar_equipamento_view, name='enviar_equipamento'),
    path('equipamentos/<int:equipamento_id>/receber/', views.receber_equipamento_view, name='receber_equipamento'),

    path('marcacoes/', views.listar_marcacoes_view, name='listar_marcacoes'),

    path('horarios/', views.listar_horarios_view, name='listar_horarios'),
    path('horarios/novo/', views.cadastrar_horario_view, name='cadastrar_horario'),
    path('horarios/<int:horario_id>/editar/', views.editar_horario_view, name='editar_horario'),
    path('horarios/<int:horario_id>/excluir/', views.excluir_horario_view, name='excluir_horario'),

    path('calculo/', views.listar_calculo_view, name='listar_calculo'),
    path('espelho-pdf/', views.exportar_espelho_view, name='exportar_espelho'),
    path('calculo/<int:funcionario_id>/atribuir-jornada/', views.atribuir_jornada_view, name='atribuir_jornada'),
    path('calculo/<int:funcionario_id>/<str:data>/ajustar/', views.ajustar_marcacao_view, name='ajustar_marcacao'),
    path('calculo/<int:funcionario_id>/salvar/', views.salvar_espelho_view, name='salvar_espelho'),
    path('calculo/setor/<int:setor_id>/salvar/', views.salvar_espelho_setor_view, name='salvar_espelho_setor'),
    path('calculo/ajuste/<int:ajuste_id>/excluir/', views.excluir_ajuste_view, name='excluir_ajuste'),
    path('calculo/batida/<int:marcacao_id>/<str:data>/excluir/', views.excluir_batida_view, name='excluir_batida'),
    path('calculo/batida-excluida/<int:exclusao_id>/restaurar/', views.restaurar_batida_view, name='restaurar_batida'),
    path('calculo/<int:funcionario_id>/troca-de-dia/', views.lancar_troca_de_dia_view, name='lancar_troca_de_dia'),
    path('trocas-de-dia/<int:troca_id>/excluir/', views.excluir_troca_de_dia_view, name='excluir_troca_de_dia'),
    # TEMPORÁRIO (30/12/2026), ver compensar_extras.py
    path('calculo/<int:funcionario_id>/compensar-com-extras/', compensar_extras.lancar_compensacao_extras_view, name='lancar_compensacao_extras'),
    path('compensar-com-extras/<int:compensacao_id>/excluir/', compensar_extras.excluir_compensacao_extras_view, name='excluir_compensacao_extras'),

    path('feriados/', views.listar_feriados_view, name='listar_feriados'),
    path('feriados/novo/', views.cadastrar_feriado_view, name='cadastrar_feriado'),
    path('feriados/<int:feriado_id>/excluir/', views.excluir_feriado_view, name='excluir_feriado'),

    # Colaborador
    path('meu-ponto/', views.meu_ponto_view, name='meu_ponto'),
    path('meu-ponto/solicitar-ajuste/', views.solicitar_ajuste_ponto_view, name='solicitar_ajuste_ponto'),
    path('meus-ajustes/', views.meus_ajustes_view, name='meus_ajustes'),

    # Gestor -- não bate ponto, acompanha o da equipe
    path('equipe/', views.ponto_equipe_view, name='ponto_equipe'),
    path('equipe/salvar/', views.salvar_ponto_equipe_view, name='salvar_ponto_equipe'),
    path('equipe/<int:funcionario_id>/', views.ponto_equipe_funcionario_view, name='ponto_equipe_funcionario'),

    # RH — ajustes do dia e fila de aprovação
    path('ajustes/diarios/', views.ajustes_diarios_view, name='ajustes_diarios'),
    path('ajustes/pendentes/', views.ajustes_pendentes_view, name='ajustes_pendentes'),
    path('ajustes/<int:ajuste_id>/aprovar/', views.aprovar_ajuste_view, name='aprovar_ajuste'),
    path('ajustes/<int:ajuste_id>/rejeitar/', views.rejeitar_ajuste_view, name='rejeitar_ajuste'),
]
