import json

from django.test import TestCase, override_settings


class PaginasPublicasDoAppTests(TestCase):
    def test_privacidade_e_exclusao_abrem_sem_login(self):
        for nome in ('/privacidade/', '/exclusao-de-dados/'):
            resp = self.client.get(nome)
            self.assertEqual(resp.status_code, 200, nome)

    @override_settings(CONTATO_PRIVACIDADE='rh@exemplo.com')
    def test_contato_aparece_quando_configurado(self):
        self.assertContains(self.client.get('/privacidade/'), 'rh@exemplo.com')

    @override_settings(ANDROID_SHA256_FINGERPRINTS=[])
    def test_assetlinks_vazio_sem_impressao_digital(self):
        resp = self.client.get('/.well-known/assetlinks.json')
        self.assertEqual(json.loads(resp.content), [])

    @override_settings(ANDROID_PACKAGE='br.com.x.y', ANDROID_SHA256_FINGERPRINTS=['AA:BB'])
    def test_assetlinks_com_impressao_digital(self):
        dados = json.loads(self.client.get('/.well-known/assetlinks.json').content)
        alvo = dados[0]['target']
        self.assertEqual(alvo['package_name'], 'br.com.x.y')
        self.assertEqual(alvo['sha256_cert_fingerprints'], ['AA:BB'])
