"""
A justificativa passa a ter só o nome (pedido do usuário em 09/12/2026): o
tipo e a observação saem, e o espelho mostra o nome nos dias. A suspensão (a
única que não abona) passa a ser reconhecida pelo nome; para a que já existe
continuar descontando, o nome ganha "Suspensão" na frente quando não a tem.
E a justificativa nunca se encerra: excluída com dias em mês de folha fechada,
ela some da aba (`excluida_em`) e esses dias ficam.
"""
import unicodedata

from django.db import migrations, models


def _tem_suspensao(nome):
    sem_acento = unicodedata.normalize('NFKD', nome or '').encode('ascii', 'ignore').decode()
    return 'suspens' in sem_acento.casefold()


def nome_diz_o_tipo(apps, schema_editor):
    Justificativa = apps.get_model('folha', 'Justificativa')
    for justificativa in Justificativa.objects.filter(tipo='suspensao'):
        if not _tem_suspensao(justificativa.nome):
            justificativa.nome = f'Suspensão - {justificativa.nome}'[:100]
            justificativa.save(update_fields=['nome'])


class Migration(migrations.Migration):

    dependencies = [
        ('folha', '0007_justificativas'),
    ]

    operations = [
        migrations.RunPython(nome_diz_o_tipo, migrations.RunPython.noop),
        migrations.RemoveField(model_name='justificativa', name='tipo'),
        migrations.RemoveField(model_name='justificativa', name='observacao'),
        migrations.AddField(
            model_name='justificativa', name='excluida_em', field=models.DateTimeField(blank=True, null=True),
        ),
    ]
