# Segurança

Encontrou uma vulnerabilidade? **Não abra uma issue pública.** Use a aba
**Security → Report a vulnerability** deste repositório no GitHub (relato privado).

Inclua o que for possível: versão/commit, passos para reproduzir e o impacto.

Lembretes para quem usa o projeto:

- O painel não tem autenticação própria. Não exponha a porta 5000 na internet; use rede local
  ou um proxy reverso com login.
- Credenciais ficam só no `secrets.ini` (fora do git). Se uma chave vazar, gere outra no
  serviço (Sonarr/Radarr: Settings → General → API Key; Plex: sair de todos os dispositivos;
  Telegram: /revoke no @BotFather; webhook: Configurações → Webhooks → gerar novo token).
