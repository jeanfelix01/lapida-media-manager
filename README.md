# *Lapida*

**L**ê · **A**nalisa · **P**rocessa · **I**nspeciona · **D**evolve · **A**visa

> Sua biblioteca de streaming menor e sem perder qualidade.

Lapidar é tirar o excesso e deixar a pedra mais valiosa. O *Lapida* faz isso com cada arquivo da sua biblioteca: **lê** as novidades do Sonarr/Radarr, **analisa** cada arquivo, **processa** só o que precisa, **inspeciona** o resultado antes de substituir o original, **devolve** o arquivo menor para a biblioteca e **avisa** no Telegram.

É um painel web que **otimiza a biblioteca de séries e filmes do Plex**. Ele recebe novidades do Sonarr e do Radarr, converte cada arquivo para H.264 + AAC estéreo com aceleração de hardware, mantém só as faixas que interessam (áudio e legendas em português) e devolve o arquivo menor para a biblioteca. Antes de apagar qualquer original, o arquivo novo passa por uma validação.

Os arquivos convertidos ganham um nome padronizado (ex.: `Serie.S01E01.Titulo.1080p.WEB-DL.AAC2.0.H.264.DUAL.mkv`) e, se você quiser, uma tag sua no final (`...DUAL-MinhaTag.mkv`). Veja [A tag dos arquivos convertidos](#a-tag-dos-arquivos-convertidos).

> A conversão em si é feita pelo [SMA — sickbeard_mp4_automator](https://github.com/mdhiggins/sickbeard_mp4_automator) (licença MIT), que o instalador baixa e ajusta. Veja [SMA: patches e atualizações](#sma-patches-e-atualizações).

---

## Sumário

- [O que ele faz](#o-que-ele-faz)
- [Como funciona](#como-funciona)
- [Requisitos](#requisitos)
- [Instalação](#instalação)
- [Configuração](#configuração)
- [Integrações](#integrações)
- [Usando o painel](#usando-o-painel)
- [Modos de processamento e perfis](#modos-de-processamento-e-perfis)
- [Validação: por que é seguro apagar o original](#validação-por-que-é-seguro-apagar-o-original)
- [SMA: patches e atualizações](#sma-patches-e-atualizações)
- [Rodar como serviço no Windows](#rodar-como-serviço-no-windows)
- [Trabalhando em mais de um computador](#trabalhando-em-mais-de-um-computador)
- [Segurança](#segurança)
- [Desenvolvimento](#desenvolvimento)
- [Licença](#licença)

---

## O que ele faz

- **Automação Sonarr + Radarr:** cada episódio/filme importado entra numa fila (webhook ou leitura periódica do histórico). O app espera o arquivo aparecer, analisa com o `ffprobe`, decide o que precisa ser feito e converte dentro de uma janela de horário.
- **Plex na hora:** não troca o arquivo enquanto alguém assiste (consulta as sessões do Plex). Depois da troca, pede ao Sonarr/Radarr para reler a pasta e ao Plex para atualizar só aquela pasta.
- **Só converte o necessário:** vídeo, áudio e legendas são avaliados separadamente. Um arquivo que já é H.264 com áudio AAC pode passar só por uma limpeza de legendas (remux, segundos em vez de minutos).
- **Faixas em português:** mantém no máximo uma legenda pt-BR completa e uma forçada, descarta SDH/CC, pt-PT e duplicadas; embute legendas externas (`.pt-br.srt`), convertendo a codificação para UTF-8 quando preciso. Áudio 5.1 vira estéreo com um downmix que preserva os canais surround.
- **Acervo:** busca na biblioteca do Sonarr/Radarr por tamanho, pasta, grupo, idioma de legenda ou nome; analisa os arquivos e mostra, por parte, o que seria feito; manda os escolhidos para a fila (com prioridade menor que a automação).
- **Nuvem (Google Drive):** trabalha com a biblioteca num drive montado (RaiDrive, rclone mount). Baixa o próximo episódio enquanto converte o atual e envia o resultado em segundo plano. Se o mount está desatualizado, usa o `rclone` direto.
- **Desmonitorar:** depois de converter uma versão dublada (DUAL), desmonitora o episódio/filme no Sonarr/Radarr para ele não baixar "upgrade" por cima.
- **Notificações no Telegram:** uma mensagem por episódio/filme convertido (com capa, tempos e economia) e por falha.
- **Histórico e economia:** quanto espaço foi economizado, tempos médios por modo, log de cada conversão.
- **Atualização do SMA pelo painel:** aviso quando o SMA oficial tem novidades e botão "Atualizar agora", que reaplica nossas mudanças e volta sozinho se algo falhar.

## Como funciona

```
Sonarr/Radarr ──webhook/histórico──▶ fila (SQLite) ──▶ análise (ffprobe)
                                                        │ modo: video / audio / legendas / combinações
                                                        ▼
                           runner (sickbeard/run_sma_series.py)
                           download ▶ SMA + ffmpeg ▶ validação ▶ envio
                                                        │
                    Plex ocioso? ──sim──▶ troca: apaga o original, rescan no Sonarr/Radarr,
                                          refresh da pasta no Plex, desmonitora, Telegram
```

| Pasta / arquivo | Papel |
|---|---|
| `web/app.py` | Servidor Flask: painel, API, fila, worker da automação |
| `web/templates/dashboard.html` | O painel (uma página só, sem build) |
| `web/automation*.py`, `web/queue_db.py`, `web/store.py` | Regras da fila, worker e banco SQLite (`web/data/`) |
| `web/settings_store.py` | Leitura/escrita dos `.ini` e do `secrets.ini` |
| `sickbeard/run_sma_series.py` | Runner: prepara arquivos, chama o SMA, valida, devolve |
| `sickbeard/validate_output.py` | Validação da saída |
| `sickbeard/sma-h264/config/autoProcess*.ini` | Perfis de conversão por plataforma |
| `sickbeard/sma_manager.py`, `sma.lock`, `sma-patches/`, `sma-overlay/` | Instalação e atualização do SMA |

## Requisitos

- **Python 3.9+** e **Git**.
- **ffmpeg + ffprobe** no PATH, versão **9.1+ ou 8.x**. Evite o **9.0.x**: ele corta o áudio quando uma legenda (por exemplo a forçada) termina antes do fim do vídeo. Para aceleração de hardware, um build com o encoder da sua placa:
  Intel Quick Sync (`h264_qsv`), NVIDIA (`h264_nvenc`), AMD VA-API (`h264_vaapi`) ou Apple (`h264_videotoolbox`). Sem GPU, `libx264` (CPU).
- Opcional: **rclone** (fallback do Google Drive), Sonarr v3+/Radarr v3+, Plex, um bot do Telegram.
- Sistema: Windows 10/11 (o ambiente de produção usado no desenvolvimento), macOS ou Linux.

## Instalação

```bash
git clone https://github.com/jeanfelix01/lapida-media-manager.git
cd lapida-media-manager
```

**Windows** (PowerShell):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
.\web\start.ps1
```

O `install.ps1` oferece instalar Git, Python e ffmpeg com o `winget` se faltarem.

**macOS / Linux:**

```bash
./install.sh
sickbeard/sickbeard_mp4_automator/.venv/bin/python web/app.py
```

Abra **http://localhost:5000** (ou `http://<ip-da-máquina>:5000` de outro aparelho da rede).

O instalador:

1. baixa o SMA na versão fixada em `sickbeard/sma.lock` e aplica as mudanças deste projeto;
2. cria o ambiente virtual em `sickbeard/sickbeard_mp4_automator/.venv` com as dependências do SMA e do painel;
3. roda um teste rápido (o SMA planeja a conversão de um vídeo de 2 s gerado na hora);
4. cria `sickbeard/config.ini` e `secrets.ini` a partir dos modelos, **se ainda não existirem**.

Pode rodar de novo a qualquer momento: ele repara a instalação sem mexer nas suas configurações.

## Configuração

Há três tipos de arquivo, e só um deles é secreto:

| Arquivo | O que guarda | No git? |
|---|---|---|
| `secrets.ini` (raiz) | **Todas** as credenciais: API keys do Sonarr/Radarr, token do Plex, usuário/senha do qBittorrent, token do bot do Telegram, token dos webhooks | **Não** (modelo: `secrets.example.ini`) |
| `sickbeard/config.ini` | Configuração desta máquina: pastas, plataforma, automação, janela, mapeamento de caminhos | **Não** (modelo: `sickbeard/config.example.ini`) |
| `sickbeard/sma-h264/config/autoProcess*.ini` | Perfis de conversão (codec, bitrate, idiomas, filtros) | Sim (sem credenciais) |

Quase tudo pode ser editado no painel, na aba **Configurações**: grupos gerais do *Lapida*, automação, Telegram, instância, mapeamento de caminhos, integrações (com botão **Testar**), perfis de conversão e webhooks. O painel mostra segredos mascarados (`****1234`); deixar o valor mascarado mantém o atual.

Campos principais do `config.ini`:

- `[Paths] work_dir`: pasta local de trabalho (precisa de espaço: o original + o convertido).
- `[Behavior] platform_target`: `auto` (detecta a placa desta máquina), `qsv-fast`, `qsv`, `qsv-quality`, `nvidia`, `rtx3070`, `amd`, `bc250`, `cpu`, `macos`. Veja [Modos de processamento e perfis](#modos-de-processamento-e-perfis).
- `[Behavior] sonarr_path_root` / `local_path_root`: como o Sonarr/Radarr/Plex enxergam a biblioteca e como esta máquina enxerga a mesma pasta (ex.: `/home/usuario/midias` → `Y:\Midias`).
- `[Automation]`: liga/desliga, janela de horário (`window_start`/`window_end`), grupos ignorados (arquivos que já vêm otimizados), plataforma da automação, rclone.

### A tag dos arquivos convertidos

`[Behavior] skip_tag` no `config.ini` (ou **Configurações → Lapida → Tag dos arquivos convertidos**). É opcional:

| | Nome do arquivo convertido |
|---|---|
| Sem tag (padrão) | `Serie.S01E01.Titulo.1080p.WEB-DL.AAC2.0.H.264.DUAL.mkv` |
| `skip_tag = -MinhaTag` | `Serie.S01E01.Titulo.1080p.WEB-DL.AAC2.0.H.264.DUAL-MinhaTag.mkv` |

**Por que vale a pena usar uma tag:**

- **Custom Format no Sonarr/Radarr (recomendado).** Para o Sonarr/Radarr, um arquivo convertido parece um WEB-DL comum, e eles podem baixar outra release como "upgrade" e substituir o seu arquivo otimizado. Com a tag, crie em **Settings → Custom Formats** um formato com a condição *Release Title* = `\bMinhaTag\b` e dê a ele uma **pontuação positiva** no seu perfil de qualidade (e um *cutoff* de pontuação que ele alcance). Assim o arquivo convertido passa a ser o melhor possível e a busca por upgrade para.
- **Não converter de novo:** arquivos com a tag são reconhecidos como já otimizados (na automação, no Acervo e na aba Manual).
- **Desmonitorar com precisão:** com tag, só arquivos DUAL **com a sua tag** são considerados finais. Sem tag, qualquer arquivo DUAL conta.

Prefere manter os nomes como estão? Deixe `skip_tag` vazio. Tudo funciona, só sem esses três benefícios.

`[Automation] skip_groups` é outra coisa: grupos de release que **já chegam otimizados** e que a automação não deve converter (separados por vírgula). A sua tag entra nessa lista automaticamente.

## Integrações

### Sonarr

1. Em **Configurações → Integrações → Sonarr**, informe a URL (ex.: `http://192.168.0.10:8989`) e a API key (Sonarr → Settings → General). Clique em **Testar**.
2. Em **Configurações → Webhooks**, copie a URL do webhook.
3. No Sonarr: **Settings → Connect → + → Webhook**, eventos **On Import** e **On Upgrade**, método POST, cole a URL. Alternativa ao `?token=`: autenticação básica com usuário `sonarr` e o token como senha.
4. Mesmo sem webhook, o app lê o histórico do Sonarr periodicamente (a primeira leitura só marca o ponto de partida).

### Radarr

Igual ao Sonarr (webhook em `/api/auto/radarr`). Ligue também **Converter filmes do Radarr** na automação.

> **Importante:** configure uma tag e crie o *Custom Format* dela no Radarr (e no Sonarr), como explicado em [A tag dos arquivos convertidos](#a-tag-dos-arquivos-convertidos). Sem isso, o Radarr pode considerar outra release um "upgrade" e baixar por cima do arquivo convertido.

### Plex

URL (ex.: `http://192.168.0.10:32400`) e o `X-Plex-Token` ([como achar](https://support.plex.tv/articles/204059436)). O token é usado para não trocar arquivos em reprodução e para atualizar só a pasta alterada. Plex fora do ar adia a troca em vez de arriscar.

### Telegram

1. Crie um bot com o [@BotFather](https://t.me/BotFather) e copie o token.
2. Adicione o bot ao grupo/chat e descubra o `chat_id` (ex.: com o [@userinfobot](https://t.me/userinfobot) ou `https://api.telegram.org/bot<TOKEN>/getUpdates`).
3. Em **Configurações → Notificações e instância**: token, chat das conclusões, tópico (só grupos com tópicos), chat das falhas (opcional). **Testar** envia uma mensagem.

### Google Drive (RaiDrive / rclone)

Para biblioteca na nuvem montada como unidade:

- `origin_path`/`local_path_root` apontam para o mount (ex.: `Y:\...`).
- Se o mount demora a mostrar arquivos novos (o RaiDrive guarda a listagem em cache), configure `[Automation] rclone_remote` (ex.: `gdrive:`) e `rclone_local_root` (a pasta do mount que corresponde ao remote). O app então baixa, confere e envia pelo `rclone` quando o mount não mostra o arquivo.
- O Drive limita ~23 MB/s **por arquivo**; o pré-download do próximo episódio (`prefetch`) aproveita isso baixando arquivos diferentes em paralelo.

### qBittorrent

URL, usuário e senha ficam guardados e testáveis em Integrações (reservado para uso futuro; a automação não depende dele).

### Acesso de fora de casa

O painel não tem login próprio: **não exponha a porta 5000 na internet**. Para acessar de fora, use um proxy reverso com autenticação (Pangolin, Cloudflare Tunnel/Access, Tailscale...). O painel funciona sob um caminho (`https://host/mm/`) e o log ao vivo (SSE) já vem com os cabeçalhos para proxy. Os webhooks exigem o token próprio.

## Usando o painel

- **Topo:** nome da instância, estado da automação, indicadores (economia, convertidos, falhas em 30 dias, fila) e o acompanhamento do job atual, com as etapas Download → Conversão → Validação → Envio → Troca e o log ao vivo.
- **Automação:** liga/pausa, janela de horário, e a fila com filtros e ações por item: prioridade, repetir, reconverter, ver log.
- **Acervo:** busca na biblioteca do Sonarr/Radarr, análise em segundo plano e envio para a fila (respeita ou ignora a janela, conforme você escolher).
- **Manual:** converter uma pasta ou arquivo escolhendo tipo (série, com TVDB; ou filme, com título e ano da pasta `Título (Ano)`), modo e plataforma. Útil para refazer na CPU um arquivo que o encoder de GPU recusa.
- **Histórico:** cada arquivo convertido, com tamanhos, tempos por etapa e log.
- **Configurações:** tudo o que foi descrito acima.

Ordem da fila: itens com prioridade manual → lote pausado retomando → automação → Acervo. Um lote do Acervo pausa entre episódios quando chega item da automação. Pausar a automação faz o mesmo com qualquer lote em andamento: o episódio atual termina (com envio) e o resto continua quando você retomar.

## Modos de processamento e perfis

| Modo | O que é processado (o resto é copiado) |
|---|---|
| `full` | vídeo + áudio + legendas |
| `video`, `audio`, `legendas` | só aquela parte |
| `video+legendas`, `audio+legendas`, `video+audio` | as duas partes |
| sufixo `-anime` | regras de anime (legendas ASS, `por, eng, jpn`, áudio pt como padrão) |

A análise escolhe o modo sozinha. Os perfis por plataforma (`autoProcess.<plataforma>.ini`) definem codec e qualidade:

| Plataforma | Encoder | Observação |
|---|---|---|
| `auto` | o que esta máquina tiver | testa um quadro com cada encoder: VideoToolbox (macOS) → Intel QSV (`qsv-fast`) → NVIDIA (`nvidia`) → `cpu` |
| `qsv-fast` | Intel Quick Sync | CRF 26, equilíbrio entre tamanho e velocidade |
| `qsv` / `qsv-quality` | Intel Quick Sync | mais bitrate / CRF 19 |
| `nvidia` / `rtx3070` | NVENC | `rtx3070`: preset p4, qualidade constante |
| `amd` | VA-API | GPUs AMD com VA-API funcionando |
| `bc250` | CPU (x264) | placa AMD BC-250 (o VCN não tem firmware no Linux) |
| `cpu` | x264 | sem aceleração |
| `macos` | VideoToolbox | Macs |

Anime usa `autoProcess.anime.ini`. Os modos parciais (`video`, `legendas`...) não têm perfil próprio: o runner copia o perfil da plataforma e põe em `copy` as partes que não vai processar.

Os perfis podem ser editados em **Configurações → Perfis do conversor**. Lembre que eles são versionados: mudança local aparece no `git status`.

**Padrão dos perfis.** Todo perfil segue `sickbeard/sma-h264/padrao.ini`: idiomas, legendas (inclusive as de imagem, `dvd_subtitle`/`hdmv_pgs_subtitle`), áudio, metadados e saída. Só ficam livres o que é da plataforma (codec, crf, bitrate, preset) e da máquina (caminho do ffmpeg, hwaccel). As atualizações não sobrescrevem os perfis de uma instalação, então um perfil antigo pode ficar fora do padrão; por isso:

- `python sickbeard/profile_check.py` confere todos (`--fix` corrige só as chaves divergentes, com backup em `sma-h264/config/_backup_padrao`);
- o runner confere o perfil antes de baixar o arquivo e para com a lista de diferenças (`--skip-profile-check` desliga);
- o painel mostra a faixa **Perfis** com as diferenças e o botão **Corrigir**.

Mudou o padrão de propósito? Edite o `padrao.ini` e os perfis juntos: um teste exige que os perfis do repositório sigam o padrão.

## Validação: por que é seguro apagar o original

Antes de substituir o original, o arquivo convertido precisa passar em todos estes testes:

- duração igual (± max(5 s, 0,5%)), inclusive **de cada faixa de áudio**;
- vídeo H.264 quando o vídeo foi processado;
- áudio em português se a origem tinha, e nunca só ele se a origem tinha outro idioma; legenda pt-BR se a origem tinha;
- três trechos de 20 s decodificados sem erro;
- tamanho menor que a origem quando o vídeo foi reconvertido (até 1% maior se o vídeo H.264 só foi copiado).

Reprovou: o convertido é apagado, o original fica intacto e o item vai para `failed` com o motivo. Uma falha não é repetida sozinha (fica para análise). `[Behavior] validate_output = false` desliga a validação, mas não é recomendado.

## SMA: patches e atualizações

O SMA não fica neste repositório. O `sickbeard/sma_manager.py` cuida dele:

- **`sickbeard/sma.lock`**: o commit do SMA oficial testado com este código.
- **`sickbeard/sma-patches/`**: as mudanças que fazemos no código do SMA, reaplicadas a cada instalação/atualização:
  1. `01-nvenc-constant-quality`: NVENC em qualidade constante (`-rc vbr -cq`) em vez de QP fixo;
  2. `02-ffmpeg-path-windows`: `ffmpeg = ffmpeg` encontra o `ffmpeg.exe` pelo PATH no Windows e aceita caminhos com `\`;
  3. `03-copy-external-text-subtitle`: legenda externa `.srt` é copiada em vez de reconvertida;
  4. `04-ietf-subtitle-language`: legenda externa com sufixo `pt-br`/`pt_BR`/`en-us` é reconhecida pelo idioma (o SMA só entendia `pt`/`por`).
- **`sickbeard/sma-overlay/config/custom.py`**: o hook que o SMA carrega (seleção de legendas/áudio em português).

**Pelo painel:** a cada 6 h o app consulta o SMA oficial. Havendo novidades, aparece uma faixa no topo com a lista de mudanças e o botão **Atualizar agora**. A atualização só começa sem conversão em andamento e bloqueia novas conversões até terminar. Ela baixa a versão nova, reaplica os patches e o `custom.py`, instala dependências novas e roda o teste (importação, plano de uma amostra com legenda `.pt-br.srt` no perfil completo e num perfil que copia legendas). **Se qualquer passo falhar, volta sozinha para a versão anterior** e mostra o motivo (ex.: "o patch 03 não encaixa nesta versão").

**Pela linha de comando:**

```bash
python sickbeard/sma_manager.py status          # instalado x oficial, com a lista de mudanças
python sickbeard/sma_manager.py update          # atualiza (com volta automática se falhar)
python sickbeard/sma_manager.py update --pin    # atualiza e grava o commit no sma.lock (faça commit dele)
python sickbeard/sma_manager.py install         # instala/repara na versão do sma.lock
python sickbeard/sma_manager.py test            # só o teste rápido
```

**Mudou algo no código do SMA?** Rode `python sickbeard/sma_manager.py save-patches` e faça commit de `sickbeard/sma-patches/`. Sem isso a mudança se perde na próxima atualização.

## Rodar como serviço no Windows

- `web\install-service.ps1` registra a tarefa agendada `MediaManager`, que sobe no login do usuário (precisa da sessão interativa quando a biblioteca está num drive montado como o RaiDrive). Ela roda `web\run-service.ps1`, que reinicia o app se ele cair. Log em `web\logs\server.log`.
- `web\restart.ps1` reinicia o app (recusa se houver conversão, a menos que use `-Force`).
- Para o app voltar sozinho depois de uma queda de energia sem ninguém fazer login: login automático (Sysinternals Autologon) + `web\install-lock-task.ps1`, que bloqueia a tela assim que o app responde. Opcional: na BIOS, "Restore on AC Power Loss".

## Trabalhando em mais de um computador

1. Clone o repositório e rode o instalador.
2. **Credenciais:** copie o seu `secrets.ini` de um lugar seguro (gerenciador de senhas) ou preencha pela aba Configurações. Nunca mande por e-mail/chat nem coloque no git.
3. `sickbeard/config.ini` é criado a partir do modelo; ajuste os caminhos desta máquina.
4. Banco (`web/data/`) e logs são de cada máquina e começam vazios.
5. **Só uma máquina com a automação ligada** por Sonarr/Radarr. Duas ligadas converteriam os mesmos episódios. Em máquinas de desenvolvimento, deixe a automação desligada (padrão) e, de preferência, sem as chaves de produção.

## Segurança

- **Nenhuma credencial no código ou no git.** Tudo fica no `secrets.ini` (permissão só do seu usuário). O `.gitignore` também cobre `config.ini`, banco, logs e backups `.bak` (que podem conter cópias antigas de configuração).
- **Antes de cada commit**, o [gitleaks](https://github.com/gitleaks/gitleaks) procura segredos (`.pre-commit-config.yaml`). Instale uma vez: `pipx install pre-commit && pre-commit install`.
- **O painel não tem autenticação própria.** Use só na rede local ou atrás de um proxy com login. Os webhooks exigem token.
- Encontrou uma falha de segurança? Veja [SECURITY.md](SECURITY.md).

## Desenvolvimento

```bash
# testes (Python da .venv criada pelo instalador)
sickbeard/sickbeard_mp4_automator/.venv/bin/python -m unittest discover -s web/tests
python3 sickbeard/sma_manager.py test
python3 -m py_compile sickbeard/run_sma_series.py web/app.py
```

- Os testes do painel conferem que toda rota `/api/...` usada no HTML existe e que o JavaScript compila (`node --check`, pulado sem Node).
- Os testes nunca escrevem nos arquivos reais (`config.ini`, `secrets.ini`, logs): usam pastas temporárias.
- [`AGENTS.md`](AGENTS.md) tem as notas técnicas detalhadas: decisões, armadilhas do ffmpeg/SMA, regras da fila. Leia antes de mexer na automação ou no runner.
- [`docs/runner-parametros.md`](docs/runner-parametros.md) lista os parâmetros do runner.

## Licença

[MIT](LICENSE). O SMA ([mdhiggins/sickbeard_mp4_automator](https://github.com/mdhiggins/sickbeard_mp4_automator)) também é MIT; os patches em `sickbeard/sma-patches/` são derivados dele.
