import re

from django.conf import settings
from django.db import migrations


def _trocar_login(apps, campo):
    """
    Grava como login de cada responsável o `campo` indicado ('cnpj' da empresa
    ou 'cpf' do responsável). Pula quem já está certo e quem colidiria com o
    login de outra conta -- nesse caso a conta fica como estava.
    """
    ResponsavelTerceiro = apps.get_model('terceiros', 'ResponsavelTerceiro')
    User = apps.get_model(*settings.AUTH_USER_MODEL.split('.'))

    for responsavel in ResponsavelTerceiro.objects.select_related('user', 'empresa'):
        origem = responsavel.empresa.cnpj if campo == 'cnpj' else responsavel.cpf
        novo_login = re.sub(r'\D', '', origem or '')
        if not novo_login or responsavel.user.username == novo_login:
            continue
        if User.objects.filter(username=novo_login).exclude(pk=responsavel.user_id).exists():
            continue
        responsavel.user.username = novo_login
        responsavel.user.save(update_fields=['username'])


def login_pelo_cnpj(apps, schema_editor):
    _trocar_login(apps, 'cnpj')


def login_pelo_cpf(apps, schema_editor):
    _trocar_login(apps, 'cpf')


class Migration(migrations.Migration):
    """O login da empresa terceira deixa de ser o CPF do responsável e passa a ser o CNPJ."""

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('terceiros', '0003_documentos_por_recorrencia'),
    ]

    operations = [
        migrations.RunPython(login_pelo_cnpj, login_pelo_cpf),
    ]
