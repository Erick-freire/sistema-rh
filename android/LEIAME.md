# App Android (TWA) — RH Sotrigo

O app é o próprio site (PWA) dentro de um "Trusted Web Activity". Nada do
sistema é reescrito: o app abre https://rh.sotrigo.com.br sem barra de endereço.

## Ordem

1. **Subir o sistema com estas alterações** em produção (privacidade, exclusão,
   assetlinks, manifest) e conferir no navegador:
   - https://rh.sotrigo.com.br/privacidade/
   - https://rh.sotrigo.com.br/exclusao-de-dados/
   - https://rh.sotrigo.com.br/.well-known/assetlinks.json (vazio `[]` por ora)
   - https://rh.sotrigo.com.br/static/pwa/manifest.json
2. No `.env` do servidor: `CONTATO_PRIVACIDADE=<e-mail do RH/DPO>`.
3. **Cloudflare**: o `/.well-known/assetlinks.json` não pode ficar atrás de login,
   desafio de bot nem "Under Attack". Criar regra para liberar esse caminho.
4. Gerar o app (neste PC, dentro da pasta `android/`):
   ```
   npm i -g @bubblewrap/cli
   bubblewrap init --manifest=https://rh.sotrigo.com.br/static/pwa/manifest.json
   bubblewrap build
   ```
   (aceitar baixar JDK/Android SDK; criar a keystore e **guardar a senha e o
   arquivo `.keystore` num cofre — perder = não atualiza mais o app**).
   O `twa-manifest.json` desta pasta já traz as respostas.
   Resultado: `app-release-bundle.aab` (enviar à Play) e `app-release-signed.apk` (teste).
5. Na Play Console, ligar o **Play App Signing**, pegar o SHA-256 em
   *Integridade do app > Assinatura de apps* e pôr no `.env`:
   `ANDROID_SHA256_FINGERPRINTS=<SHA-256 da chave do Play>,<SHA-256 da upload key>`
   (a upload key: `keytool -list -v -keystore sotrigo-rh-upload.keystore`).
   Sem isso o app abre com barra de endereço do Chrome.
6. Conta pessoal => **teste fechado obrigatório**: 12 testadores com Gmail,
   14 dias seguidos, antes de pedir a produção.

## Textos para a ficha da loja
- Nome: Sistema RH Sotrigo
- Descrição curta (80): Portal do colaborador Sotrigo: ponto, documentos e EPI no celular.
- Categoria: Negócios
- Política de privacidade: https://rh.sotrigo.com.br/privacidade/
- Exclusão de conta/dados: https://rh.sotrigo.com.br/exclusao-de-dados/
- Segurança dos dados: coleta dados pessoais (nome, CPF, e-mail, fotos, documentos),
  criptografados em trânsito, não compartilhados para publicidade, exclusão por pedido.
- Acesso de revisão: criar um usuário de teste e informá-lo em *Conteúdo do app >
  Acesso ao app* (o login exige CPF + senha + reCAPTCHA).
- Imagens: ícone 512×512, imagem de destaque 1024×500, mínimo 2 screenshots de celular.
