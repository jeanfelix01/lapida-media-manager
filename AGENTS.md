# Lapida — notas técnicas

Notas técnicas para quem mantém o código (pessoas e agentes). Caminhos em `private/` são notas privadas do mantenedor e **não** estão no repositório público. Regra: nada de domínio, IP, usuário, caminho pessoal ou credencial neste arquivo; isso vai para `private/`.

## Repositório, segredos e SMA (2026-12-12)

- **Plataforma `auto` e perfis (2026-12-12):** `modes.detect_platform()` codifica um quadro de teste com cada encoder (`encoder_works`; estar em `ffmpeg -encoders` não basta: o build do servidor lista NVENC sem ter NVIDIA) na ordem VideoToolbox (só macOS) → `h264_qsv` (`qsv-fast`) → `h264_nvenc` (`nvidia`) → `cpu`, com cache por processo; `resolve_platform` (auto/vazio → detecta, desconhecido → `qsv-fast`) é usado pelo runner (`_full_profile`), pela análise (`_load_target_profile`, só perfil full da plataforma via `modes.PLATFORM_PROFILES`) e pelo app (`_auto_platform`, `build_runner_cmd`). Antes a automação trocava `auto` por `qsv-fast` em qualquer máquina e o runner decidia NVIDIA lendo o codec do `autoProcess.ini`. Removidos: `autoProcess.ini` (reserva agora é `qsv.fast`), os perfis por modo `autoProcess.{audio,video,legendas}[.anime].ini` (sem uso desde o `compose_profile`; `--config-audio/video/legendas` continuam aceitando um arquivo explícito), a leitura do Sonarr nos perfis (`_sonarr_config` = `config.ini` + padrões) e as chaves da aba AUTOMATICO (`auto_root_path`, `auto_platform_target`, `auto_delete_original`, `auto_approve`).
- **Tag dos convertidos configurável (2026-12-12):** `[Behavior] skip_tag` (vazio = sem tag; `Tag` ou `-Tag`, normalizado por `release_tag` no runner e no `app.py`) vai no nome gerado (`_release_tail`, `build_release_name`/`build_movie_release_name(tag=)`, `run_one(tag=)`), no "já convertido" (`already_converted`), no desmonitorar (`arr_unmonitor._final(path, tag)`: com tag exige a tag + DUAL; sem tag basta DUAL) e nos grupos ignorados (`_auto_skip_groups` sempre acrescenta a própria tag). `DEFAULT_SKIP_GROUPS` ficou vazio. Antes era `-FeliX` fixo no nome e "FeliX, FLiX" padrão: a instância do mantenedor precisa de `skip_tag = -FeliX` e `skip_groups = FeliX, FLiX` no `config.ini`. Nas notas abaixo, "-FeliX" = a tag configurada.
- **Credenciais só no `secrets.ini` da raiz** (ignorado pelo git; modelo `secrets.example.ini`). `web/settings_store.py`: `configure_secrets(CONFIG_INI, SECRETS_INI)` (feito no `app.py`); `read_ini(config.ini)` sobrepõe os segredos (`SECRET_MAP`: `[Behavior] sonarr_apikey`→`[Sonarr] apikey`, `[Automation] plex_token`→`[Plex] token`, `[Automation] webhook_token`, `[Radarr] apikey`, `[qBittorrent] username/password`, `[Telegram] bot_token`) e `write_ini_updates(config.ini)` grava essas chaves no `secrets.ini` (chmod 600) e apaga a cópia antiga do `config.ini`. Quem chama continua usando as chaves do `config.ini`. Arquivo não registrado (testes com `config.ini` temporário) é gravado sem desvio.
- **Migração no start** (`migrate_secrets`, `app.py` `__main__`): move as credenciais do `config.ini` e dos `autoProcess*.ini` para o `secrets.ini` (valor já existente no `secrets.ini` vence) e esvazia as cópias (o `.bak` diário guarda o antigo). Nos perfis apaga também `username`/`pass`/`[Subtitle.Subliminal.Auth]`.
- **Perfis `autoProcess*.ini` são versionados e não têm credenciais.** A integração não copia mais nada para eles: o `manual.py` do SMA (o único que o runner usa) só lê `[Plex]` com `refresh = True`, e nenhum perfil liga isso; `[Sonarr]`/`[Radarr]`/`[qBittorrent]` só servem aos pós-processadores do próprio SMA, que não usamos. `ffmpeg = ffmpeg`/`ffprobe = ffprobe` (PATH; o patch 02 acha o `.exe` no Windows).
- **`sickbeard/config.ini`** = configuração desta máquina (ignorado; modelo `sickbeard/config.example.ini`).
- **SMA não fica no repositório:** `sickbeard/sma_manager.py` clona o oficial no commit de `sickbeard/sma.lock`, aplica `sickbeard/sma-patches/*.patch` (01 NVENC `-cq`, 02 ffmpeg.exe/caminho Windows, 03 legenda externa de texto em `copy`), copia `sickbeard/sma-overlay/` (o `custom.py`), cria a `.venv` com `setup/requirements.txt` + `web/requirements.txt` e roda um teste (importa o SMA e planeja com `manual.py -oo` uma amostra gerada, exigindo `-c:s:0 copy` do patch 03). `update` faz o mesmo numa versão nova e, se qualquer passo falhar, volta exatamente para a árvore anterior (guarda o `git diff` antes). **Mudou código do SMA? Rode `python sickbeard/sma_manager.py save-patches`**, senão a mudança some na próxima atualização.
- **Painel:** `web/sma_updates.py` verifica o oficial 60 s após o start e a cada 6 h; faixa "SMA" no topo com as mudanças e "Atualizar agora" (`/api/sma/status|check|update`). A atualização recusa com job rodando (409) e, enquanto roda, `_start_job` não inicia conversão (`sma_updates.busy()`). O botão não mexe no `sma.lock` (o servidor não fica com arquivo modificado); fixar a versão para novas instalações = `update --pin` numa máquina de desenvolvimento + commit.
- **Instalação:** `install.ps1` (Windows; instala Git/Python/ffmpeg com winget se faltarem) e `install.sh` (macOS/Linux) chamam `sma_manager.py install` e criam `config.ini`/`secrets.ini` a partir dos modelos se não existirem (nunca sobrescrevem).
- **Checkup de perfis (#8, 2026-12-13):** `sickbeard/sma-h264/padrao.ini` (fora de `config/`, então o deploy atualiza) lista as chaves que todo perfil deve ter (seções Converter sem as da máquina, Metadata, Audio sem `channel-bitrate`/`filter`, Audio.*, Universal Audio, Subtitle sem `codec`, Subtitle.Sorting; `languages` só precisa conter). `profile_check.py`: `check_profile`/`check_dir`/`fix_profile` (troca só as linhas divergentes, mantém CRLF e comentários, backup em `config/_backup_padrao`) e CLI. O runner confere o perfil **completo** (`resolve_profiles` → (usado, completo); o composto zera chaves de propósito) logo após achar o config e sai com 1 se divergir. Painel: `/api/profiles/check|fix` + faixa "Perfis". Motivo: o `autoProcess.cpu.ini` antigo de uma instalação (`embed-image-subs = False`) fez o Dogville (legenda pt dvd_subtitle) converter ~2 h e ser reprovado. **Depois de cada deploy rode `profile_check.py`.**
- **Público × privado:** `private/` é ignorado pelo repositório público e é um repositório git próprio (privado). `scripts/push-all.sh` envia os dois. Antes de cada commit o hook do gitleaks (`.pre-commit-config.yaml`) procura segredos.

## Project structure

- `web/app.py` — Flask frontend that edits `sickbeard/config.ini` and runs `sickbeard/run_sma_series.py` as a subprocess with SSE log streaming.
- `sickbeard/run_sma_series.py` — Cross-platform runner around `sickbeard_mp4_automator/manual.py`. Handles cloud workflow (copy from `origin_path` to `work_dir`, convert, move back) and local workflow.
- `sickbeard/sma-h264/config/*.ini` — SMA `autoProcess` configuration profiles per platform/mode.

## Subtitle behavior

For external subtitle files (e.g. `.srt` next to the video) to be embedded in the converted output, two things must be true:

1. **Runner must copy side-car files to the work/staging directory.**
   `run_sma_series.py` now copies files matching `RELATED_FILE_EXTENSIONS` whose name starts with the video file name into the work/staging directory before SMA runs, and cleans them up afterwards.
   **Encoding (2026-12-11):** the copy of a text subtitle (`TEXT_SUBTITLE_EXTENSIONS`: srt/ass/ssa/vtt/smi; never `.sub`/`.idx`) is rewritten as UTF-8 (`subtitle_as_utf8`: UTF-16 with BOM, else UTF-8 kept, else Windows-1252, else Latin-1); the source file is untouched. ffmpeg reads text subs only as UTF-8: a Windows-1252 `.srt` (Queer as Folk, War of the Worlds) failed SMA's `isImageBasedSubtitle()` test, so SMA mapped it to `dvdsub` ("Subtitle encoding currently only possible from text to text", exit 2), or ffmpeg aborted mid-encode ("Decode error rate exceeds maximum", and QSV "Invalid FrameType"/"device failed" in the same files).

2. **SMA must be allowed to scan external subtitles.**
   In every `autoProcess*.ini` profile, `embed-only-internal-subs` must be `False`.
   If it is `True`, SMA skips `scanForExternalSubs()` and only embeds subtitles already present inside the source container.

   Relevant settings checked:
   - `[Subtitle] embed-subs = True`
   - `[Subtitle] embed-only-internal-subs = False`
   - `[Subtitle] languages` whitelist must include the language detected from the subtitle file name (e.g. `por` for `*.pt.srt` / `*.pt-br.srt`).

## Portuguese track selection (custom hook)

SMA loads custom hooks only from `sickbeard/sickbeard_mp4_automator/config/custom.py` (`from config.custom import ...`). The versioned source is `sickbeard/sma-overlay/config/custom.py`; `sickbeard/sma_manager.py` copies it into SMA on install/update (edit the overlay, then run `python sickbeard/sma_manager.py install` or copy it). `app.py` (`_CUSTOM_HOOK`) and the tests read the overlay directly. The old `sickbeard/sma-h264/config/custom.py` was never loaded and was removed.

`sickbeard_mp4_automator/config/custom.py` `skipStream` keeps at most one full + one forced pt-BR embedded subtitle per file: drops SDH/CC (by `hearing_impaired` disposition or title), titles marked Portugal/European/pt-PT, and duplicates. Any subtitle whose codec ffprobe reports as `unknown`/`none` (e.g. the "[CC]" tracks of BiOMA WEB-DLs) is dropped in every language: SMA treated it as image-based, converted it to dvdsub and ffmpeg failed the whole file ("no decoder found for: none"); the analysis (`_subs_removed`) counts it as a track to remove. Language codes are `por` for both pt-BR and pt-PT, so a plain "Portuguese" track counts as Brazilian; explicit "Brazil/Brasil/pt-BR" titles win. Portuguese audio marked Portugal/audio-description/commentary is dropped only if another regular Portuguese audio exists. Other languages follow the `.ini` `languages` lists.

## External subtitle file name rules

SMA's `scanForExternalSubs()` only detects files whose name starts with the video file name (without extension). Examples for `Show.S01E01.mkv`:

- Detected: `Show.S01E01.srt`, `Show.S01E01.pt.srt`, `Show.S01E01.pt-br.srt`, `Show.S01E01.forced.srt`
- Not detected: `pt.srt`, `Show.S01E01-pt.srt`

## AMD / BC-250 profiles

- `sickbeard/sma-h264/config/autoProcess.amd.ini` — AMD VAAPI (`h264vaapi` → `h264_vaapi`). Mirrors `qsv-fast` for generic AMD APUs/GPUs with working VA-API.
- `sickbeard/sma-h264/config/autoProcess.bc250.ini` — CPU-only profile for the AMD BC-250 board (`h264, x264`), because the BC-250 VCN block has no usable firmware on Linux.
- Runner targets: `--platform-target amd` / `--platform-target bc250`.

### Important: BC-250 has no hardware video encode/decode

The Cyan Skillfish APU on the BC-250 contains VCN hardware, but the required firmware is not released/usable on Linux (reportedly blocked by Sony). `vainfo` will fail with `va_openDriver() returns 2 (resource allocation failed)` and `ffmpeg -c:v h264_vaapi` will not work. Use `autoProcess.bc250.ini` (CPU x264) on this board.

### VAAPI sanity check for non-BC250 AMD hardware

```bash
export LIBVA_DRIVER_NAME=radeonsi
export LIBVA_DRIVERS_PATH=/usr/lib64/dri
vainfo --display drm --device /dev/dri/renderD128
ffmpeg -hide_banner -f lavfi -i testsrc=duration=5:size=1280x720:rate=30 \
  -c:v h264_vaapi -b:v 2500k -maxrate 2500k -bufsize 5000k \
  -vaapi_device /dev/dri/renderD128 -f null -
```

## NVIDIA / RTX 3070 profile

- `sickbeard/sma-h264/config/autoProcess.nvidia.ini` — generic NVIDIA profile (`h264_nvenc, h264, x264`).
- `sickbeard/sma-h264/config/autoProcess.rtx3070.ini` — RTX 3070 8GB optimized profile.
  - Mirrors `qsv-fast` settings for quality/speed balance: `max-bitrate = 2500`, `crf = 24`, `channel-bitrate = 128`.
  - On NVENC, SMA's `crf` is mapped to NVENC Constant Quality (`-rc vbr -cq <value>`), so bitrate varies per scene like CRF/QSV instead of using fixed QP.
  - Uses `h264_nvenc` with Ampere-tuned NVENC presets: `preset = p4` / `tune = hq`.
  - `max-level = 4.1`, `profile = high`, `pix-fmt = yuv420p`.
  - Fallback chain: `h264_nvenc, h264, x264`.
- Runner targets: `--platform-target nvidia` / `--platform-target rtx3070`.

### NVIDIA sanity check

```bash
ffmpeg -hide_banner -encoders | grep h264_nvenc
ffmpeg -hide_banner -f lavfi -i testsrc=duration=5:size=1280x720:rate=30 \
  -c:v h264_nvenc -preset p4 -tune hq -b:v 2500k -maxrate 2500k -bufsize 5000k \
  -f null -
```

## Verification commands

```bash
python3 -m py_compile sickbeard/run_sma_series.py
python3 -m py_compile web/app.py
python3 sickbeard/sma_manager.py test      # SMA + patches + custom.py
python -m unittest discover -s web/tests   # com o Python da .venv do SMA
```

## Modo automático antigo (removido na fase 3)

A aba "Media Manager AUTOMATICO" e as rotas `/api/library/*`, `/api/run-auto`, `/api/analyze` e `/api/sonarr/series*` foram removidas em 2026-12-02. O **Acervo** (abaixo, fase 3) substitui esse fluxo: busca no Sonarr/Radarr, análise com o QSV e envio para a fila da automação. O mapeamento `sonarr_path_root` → `local_path_root` (`[Behavior]`) continua valendo para tudo.

## Automação (Sonarr + Radarr: novidades → Plex na hora → fila de conversão)

Design: `private/docs/superpowers/specs/2026-12-01-auto-convert-sonarr-design.md`; plano: `private/docs/superpowers/plans/2026-12-01-auto-convert-sonarr.md`.

- `web/automation.py` (fila persistente `web/auto_queue.json`, regras puras: grupos ignorados `-FeliX`/`-FLiX`, janela, match de reprodução), `web/automation_worker.py` (worker + clientes Plex/Sonarr), rotas `/api/auto/*` no `app.py`, aba "Automação Sonarr" (`#sonarr`).
- Gatilho: webhook do Sonarr `POST /api/auto/sonarr?token=<webhook_token>` (On Import/On Upgrade) + varredura do histórico do Sonarr a cada 15 min (primeira varredura só grava a linha de base).
- Fluxo: espera `settle_minutes` → análise (`_analyze_file_cached`) → job com `--no-delete-original` → `converted` → checa `/status/sessions` do Plex (em reprodução ou Plex fora → adia 5 min) → apaga original, `RescanSeries` no Sonarr, refresh só da pasta no Plex → `done`.
- Config em `[Automation]` do `sickbeard/config.ini` (enabled, paused, webhook_token, window_start/end, settle_minutes, skip_groups, plex_url, plex_token, platform_target, last_history_id). Mapeamento de caminho usa `sonarr_path_root`/`local_path_root` de `[Behavior]`. Desligada por padrão.
- **Fallback rclone (RaiDrive desatualizado):** o RaiDrive 2020.6 do Windows mantém em cache a listagem de pastas já abertas e não vê arquivos novos que o rclone da Ultra envia para o Shared Drive (ficou 80+ min sem mostrar). Se o arquivo não está no `Y:`, o worker confere no Drive com `rclone lsjson --stat` (`[Automation] rclone_remote` = `netfelix:`, `rclone_local_root` = `Y:\NetFelix`; vazio desliga). Achou → job em modo `full` (sem ffprobe, o arquivo não é legível localmente) com `--file-list` `[{"path": "Y:\...", "rclone": "netfelix:..."}]`; o runner baixa com `rclone copyto` para o work_dir, converte e grava o resultado na pasta do `Y:`; na troca o original é apagado com `rclone deletefile` se o `Y:` ainda não o mostra. rclone: exit 3/4 = não encontrado.
- **Envio via rclone:** se o original veio via rclone e nem a pasta dele aparece no `Y:` (série nova, listagem velha do RaiDrive), o runner envia o convertido com `rclone moveto` para o lado do original no Drive (`remote_upload_target`, `_rclone_upload`); antes falhava com "No such file or directory" ao mover para a pasta.
- **Caminho longo no Y: (2026-12-08):** o servidor tem `LongPathsEnabled = 0` (limite de 260 do Windows) e o envio grava `<nome>.partial`/`.partial.src` ao lado do original; com títulos longos (Masters of the Universe S01E03/E05, caminho UNC de 256 + sufixo) dava "No such file or directory". O app agora manda no `--file-list` o caminho rclone de **todo** item (mapeamento `rclone_local_root`→`rclone_remote`), e o runner envia com `rclone moveto` quando o caminho no Y: passaria de 259 (`mount_path_too_long`, `remote_upload_target`) ou quando o envio pelo Y: falha (`remote_sibling`). Conversões manuais (sem `--file-list`) não têm esse caminho.
- **Sem nova tentativa:** `MAX_ATTEMPTS = 1` (`automation_worker.py`): conversão que falhou fica `failed` para análise manual (a nova tentativa tomava o lugar de outra mídia). Episódio de um lote que terminou antes de chegar nele (sem evento próprio, outro item do job com evento) volta a `pending` sem contar tentativa.
- **Sobra de envio que falhou:** no fluxo cloud a renomeação em `convertidos/` substitui um convertido antigo com o mesmo nome (`place_output(replace_existing=True)`); antes a nova tentativa virava `-FeliX.v2.mkv`. Fora do cloud continua `.vN` (não apaga arquivo de biblioteca).
- **Lotes (season pack):** ao iniciar, o worker junta no mesmo job os outros itens prontos da mesma série com o mesmo modo (até `BATCH_MAX` = 12, `automation_worker.py`), para o runner pré-baixar o próximo episódio enquanto converte o atual (o pré-download também funciona para itens via rclone). Cada episódio vira `converted` assim que o runner emite o `MM_SERIES_EVENT` dele (casado pelo nome do arquivo, pois o runner reporta o caminho UNC), então a troca acontece episódio a episódio sem esperar o lote inteiro; falhas também são por item.
- **Análise de itens via rclone:** em vez de `full` às cegas, o worker baixa os primeiros 32 MB (`rclone cat --count`) e roda o ffprobe nessa amostra, com tamanho/bitrate calculados pelo tamanho real no Drive (`_auto_analyze_remote`, `_analyze_file(size_override=)`); se falhar, usa `full`. Leva ~50 s por arquivo (início do rclone).
- **Acentos:** o `app.py` lê a saída do runner como UTF-8 (`PYTHONIOENCODING=utf-8` + `encoding="utf-8"` no Popen). Antes lia como cp1252, o `source` dos eventos vinha "LÃ¡" e o worker não casava o episódio (lote convertido com sucesso marcado como falha). O casamento por nome também desfaz esse mojibake e normaliza NFC.
- **ffmpeg nos perfis:** o `which()` do SMA (`converter/ffmpeg.py`) usa `shutil.which` (PATHEXT), então `ffmpeg = ffmpeg` nos `.ini` acha o `ffmpeg.exe` no Windows. Antes só o perfil com caminho absoluto (qsv.fast) funcionava; audio/legendas/video falhavam com "ffmpeg binary not found".
- **Perfis no Windows (2026-12-02; histórico — os perfis por modo foram removidos em 2026-12-12):** `autoProcess.video.ini` usa `h264qsv, h264, x264` / `max-bitrate = 2500` / `crf = 26` (antes tinha `h264_videotoolbox` do Mac → "Encoder not found"; backup `autoProcess.video.ini.20261202.antes-qsv.bak`). Criados `autoProcess.anime.ini` (base `qsv.fast`) e `autoProcess.{audio,video,legendas}.anime.ini` com as diferenças de anime do Mac (legendas `ass, srt`, `por, eng, jpn`; em audio/video também `default-language = por`, `force-default = True`, `include-original-language = False`, `filename-dispositions = forced`).
- A varredura do histórico do Sonarr pagina (50 por página, até 20 páginas) até alcançar `last_history_id`, para pacotes grandes não perderem episódios.
- Nomes gerados usam rótulos de resolução padrão (`standard_resolution` no runner: 1920×800/872/960 → `1080p`, 1280×718 → `720p`); rótulos como `960p` faziam o Sonarr ler a qualidade como 480p/720p e aceitar "upgrade" por cima do arquivo convertido.
- **Filmes (Radarr)** — design `private/docs/superpowers/specs/2026-12-02-auto-convert-radarr-design.md`, plano `private/docs/superpowers/plans/2026-12-02-auto-convert-radarr.md`:
  - Itens da fila têm `kind` (`episode` | `movie`); item sem `kind` = episódio (fila antiga continua válida). Filme guarda `movie_id`, `tmdb_id`, `title`, `year`; o caminho do servidor fica em `sonarr_path` (campo compartilhado). Upgrade só substitui pendente do mesmo tipo (episódio: série/temporada/episódio; filme: `movie_id`).
  - Gatilhos: histórico do Radarr (`eventType=3`, `includeMovie`, mesma paginação; linha de base em `[Automation] radarr_last_history_id`) e webhook `POST /api/auto/radarr` (mesmo token/Basic auth do Sonarr). Só com `[Automation] radarr_enabled = true` (padrão desligado) e Radarr preenchido em Configurações. Falha no Radarr não interrompe o Sonarr (`AutoWorker.scan_all`).
  - Filme vai sempre sozinho num job (lote só de episódios). Troca: checagem de reprodução por arquivo ou `type=movie` + título + ano, `RescanMovie` (`movieIds`), refresh da pasta no Plex.
  - Runner: `--media movie --tmdbid N --movie-title T --movie-year A` → SMA com `-tmdb`, nome `Titulo.(Ano).1080p.WEB-DL.AAC2.0.H.264[.DUAL]-FeliX.mkv` (`build_movie_release_name`, mesmo `_release_tail` das séries); sem título/ano, usa a pasta `Titulo (Ano)`. `already_converted` reconhece o filme convertido pelo prefixo `Titulo.(Ano).` + `-FeliX`. O evento ganha `kind: "movie"`; o painel de séries ignora filmes.
  - **Pré-requisito no Radarr:** custom format `-FeliX` (Release Title `\b(-FeliX)\b`) com +10 no perfil "Any" (cutoff de score 25). Sem ele o convertido dublado soma 15 e o Radarr aceita upgrade por cima.
- `jobs.json` agora guarda `series_events` por job (o worker usa para saber o arquivo gerado mesmo após restart).
- Testes: `python -m unittest discover -s web/tests` (precisa de Flask para `test_app_automation`).
- Testes que usam o app importam por `web/tests/apptest.py` (`from apptest import webapp`), que manda `automation.log` e `logs/jobs` para uma pasta temporária: a suíte roda no servidor de produção a cada deploy e antes gravava itens falsos no log real. `test_no_production_writes` barra `import app as webapp` direto.

## Aba Configurações (fonte única das configs)

Design/plano: `private/docs/superpowers/specs/2026-12-01-settings-tab-design.md`, `private/docs/superpowers/plans/2026-12-01-settings-tab.md`.

- `web/settings_store.py`: edição linha a linha dos `.ini` (preserva comentários), escrita atômica com lock único (`INI_LOCK`), `.bak` diário (`<arquivo>.<AAAAMMDD>.bak`), máscara de segredos (`****` + últimos 4; valor mascarado de volta = manter).
- Integrações (Sonarr, Radarr, Plex, qBittorrent): URL no `config.ini`, credencial no `secrets.ini` (`write_integration`). Até 2026-12-12 eram copiadas para todos os `autoProcess*.ini`; não são mais (ver "Repositório, segredos e SMA").
- Editor de perfis só altera chaves existentes; seções de integração/downloaders e `Subtitle.Subliminal.Auth` ficam ocultas.
- `write_config` atualiza só as chaves recebidas (antes, o Salvar da aba MANUAL zerava Sonarr/caminhos).
- Webhook do Sonarr aceita `?token=` ou Basic auth (Username `sonarr`, Password = token).
- Rotas: `/api/settings`, `/api/settings/group/<grupo>`, `/api/settings/integration/<nome>[/test]`, `/api/settings/profiles[/<perfil>]`, `/api/settings/webhook-token`.

## Windows service (production host)

- `web/install-service.ps1` registers the scheduled task `MediaManager` (at user logon, interactive session — required because `Y:`/RaiDrive only exists there). It runs `web/run-service.ps1`, a supervisor loop that restarts `app.py` if it exits. Server log: `web/logs/server.log`.
- `web/restart.ps1` kills `app.py` (whole tree) so the supervisor starts it again; refuses while a conversion is running unless `-Force`.
- `web/start.ps1` is still the manual/foreground way to run it (do not run both at once: same port).
- **Boot sem depender de login (2026-12-12):** depois de uma queda de luz o app só subia quando alguém entrava pelo RDP (`AutoAdminLogon = 0`; o Newt `pangolin-site` já é serviço e sobe sozinho). Solução: login automático com o Sysinternals Autologon (feito pelo usuário, guarda a senha criptografada) + tarefa `MediaManager-Lock` (`web/install-lock-task.ps1` → `web/lock-console.ps1`), que no login de console espera o app responder em `/api/instance` (até 2 min) e bloqueia a tela; em login por RDP não faz nada. Bloquear não encerra a sessão (app e `Y:` seguem rodando). Opcional: BIOS "Restore on AC Power Loss" para o PC ligar sozinho. Os instaladores usam `WindowsIdentity.GetCurrent().Name` (via SSH `USERDOMAIN` é `WORKGROUP` e o registro da tarefa falhava).

## Runner option precedence

CLI arguments always win over `sickbeard/config.ini`; config only fills options that were omitted (`--mode`, `--platform-target`, `--recursive/--no-recursive`, `--delete-original/--no-delete-original`). `app.py` always passes delete/recursive explicitly. In `--file-list` (automatic) mode the config.ini `tvdbid` is never used as a fallback. Only one job may run at a time (`/api/run*` returns 409).

## Build/run notes

- The runner is started by `web/app.py` via `subprocess.Popen` with `cwd` set to `sickbeard/`.
- Manual TVDB/name overrides: `series_name` typed by the user takes priority over the folder-inferred name (`manualNomeEditado` flag in `dashboard.html`, `_resolve_tvdb_for_config` in `app.py`), and `tvdbid` accepts a manually typed ID — `GET /api/tvdb/lookup?id=<tvdb_id>` resolves it via TVmaze `lookup/shows?thetvdb=`.
- The runner picks the SMA profile based on `--mode` and `--platform-target` (for `full` mode).
- Cloud workflow (`origin_path` set): converts one video at a time to `work_dir`, runs SMA in-place, moves the converted file back, and optionally deletes the original.
  - I/O is overlapped with encoding: the next `prefetch` episodes (default 2; `--prefetch N` or `[Behavior] prefetch` in config.ini, 0 disables) download into `work_dir` in background threads, and the converted file is moved back + original deleted in a background thread (one upload at a time; joined before the job ends). Pre-downloads are skipped if `work_dir` would drop below 10 GB free.
  - Why: Google Drive throttles ~23 MB/s **per file**; multiple connections on the same file do not help (rclone/RaiDrive tests), but different files download in parallel (~56 MB/s for 4).
  - Background threads print without `%` (the UI treats any `NN%` line as progress) and all `print` calls go through a locked wrapper so `MM_*` lines never interleave.
- Modo automático usa `--file-list <json>` para processar apenas os episódios selecionados, sem precisar de `origin_path`.

## Unificação com o APP-CONVERTER — fase 1 (2026-12-02)

Design: `private/docs/superpowers/specs/2026-12-02-unificacao-app-converter-design.md`; plano: `private/docs/superpowers/plans/2026-12-02-unificacao-fase1-validacao-desmonitorar-telegram.md`. Próximas fases (SQLite, front novo + Acervo, Android, Pangolin) terão planos próprios.

- **Validação da saída** (`sickbeard/validate_output.py`, `validate_conversion`/`validation_source` no runner): depois do SMA e antes de mover/apagar. Duração ±max(5 s, 0,5%), vídeo h264 em `full`/`video`, áudio `por` se a origem tinha, legenda pt se a origem tinha pt-BR (mesmas regras de pt-PT do `custom.py`), 3 trechos de 20 s decodificados sem erro (ignora o aviso "non monotonically increasing dts" do muxer `null` do próprio teste e o "Last message repeated" dele: vem de marcas de tempo estranhas nos primeiros pacotes de vídeo de algumas saídas QSV, e a decodificação completa desses arquivos não tem erro), tamanho: `full`/`video` menor que a origem (origem não-h264 pode crescer até 1,5×), `audio`/`legendas` até +2%. Reprovou → saída apagada, original intacto, evento `failed` com `error: "Validação: ..."`. A cópia de trabalho vira `<nome>.original` no SMA; a validação usa ela. `[Behavior] validate_output = false` desliga.
- **Downmix 5.1 → estéreo (2026-12-11):** `[Audio.ChannelFilters] 6-2` em todos os `autoProcess*.ini` usa posição de canal: `pan=stereo|FL=0.707*c0+0.5*c2+0.5*c4+0.5*c3|FR=0.707*c1+0.5*c2+0.5*c5+0.5*c3`. A fórmula antiga usava nomes `BL`/`BR`, que não existem no `5.1(side)` (E-AC3 de WEB-DL): o ffmpeg zerava os surrounds sem avisar (música/efeitos sumiam; reclamação no Tulsa King S04E08). A ordem `FL FR FC LFE (BL|SL) (BR|SR)` é a mesma nos dois layouts. Conversões anteriores com origem 5.1 ficaram sem surround. Trocado também no servidor (`.bak` de 2026-12-11).
- **Validação da duração de cada áudio (2026-12-11):** cada faixa de áudio da saída precisa durar o mesmo que o maior áudio da origem (`duration` do stream ou tag `DURATION` do MKV, mesma tolerância), porque a duração do contêiner vem do vídeo. No Clayface o ffmpeg 9.0.1 gravou as duas faixas AAC só até 29:57 de um filme de 1:48:54, e a validação aprovou.
  - **Por idioma (2026-12-17):** a faixa da saída é comparada com a(s) faixa(s) do mesmo idioma na origem (variantes de português contam como uma; sem par ou sem duração → maior áudio da origem). No Daryl Dixon S01E03/E04 o `eng` da origem termina com o vídeo (47:26) e só o `por` vai até 47:44; a saída correta era reprovada.
- **Pré-checagem antes de converter (2026-12-17, `sickbeard/precheck.py`, passo 1.1b do `run_cloud_workflow`):** roda na cópia local, depois de copiar as legendas externas. (1) Legenda externa de texto (`.srt/.vtt/.ass/.ssa`) cuja última fala termina depois do vídeo (mesma tolerância da duração) → `failed` com `error: "Pré-checagem: legenda externa ... termina em ..., o vídeo tem ..."`, sem converter (FlashForward S01E02: `.pt-br.srt` de outra versão, 46:19 × 44:29, a saída saía 110 s maior). (2) Legendas internas que o ffmpeg não lê (sem `codec_name` no ffprobe) nos idiomas de `[Subtitle] languages` do perfil: as `S_TEXT/WEBVTT` (ID novo do mkvmerge; o ffmpeg 9.1 e o `master` de 2026-12-17 só conhecem `D_WEBVTT/*`) são extraídas com `mkvextract` como `<nome>.<idioma>.<id>[.default][.forced][.cc].vtt` (a marca `default` da origem vai junto; sem ela a CC virou a legenda padrão no City of God) e o SMA embute como legenda externa (pt-PT pulada); sem MKVToolNix ou outro formato → `failed` na hora. MKVToolNix: `PATH`, `MM_MKVTOOLNIX` ou `C:\Program Files\MKVToolNix` (servidor: `choco install mkvtoolnix`). Erro na própria pré-checagem só gera aviso e a conversão segue.
- **Áudio cortado: bug do ffmpeg 9.0.1 com legenda que termina cedo (2026-12-12):** o ffmpeg 9.0.1 para de mandar áudio ao encoder quando uma faixa de legenda do mesmo arquivo termina antes do fim (típico da legenda "forçada", com poucas falas). No Gilded Age S04E04 a forçada terminava em 1:32 e as duas faixas de áudio pararam exatamente em 1:32; no Clayface o áudio parava em 22–35 min de 1h49. Reprodução: corta com o comando exato do SMA, sem `-async`, com legenda reconvertida para SRT e com `-max_interleave_delta 0`; **não** corta sem a legenda forçada, sem legendas, com áudio em `copy` ou abrindo o arquivo duas vezes (legendas pela segunda entrada). O ffmpeg **9.1** e o **8.1.4** (builds BtbN) gravam o áudio inteiro com o mesmo comando, QSV incluso. **Correção: usar ffmpeg 9.1+ (ou 8.x); evitar 9.0.x** — os instaladores avisam. No Windows com Chocolatey: trocar os binários do pacote e `choco pin add -n=ffmpeg` (o upgrade do choco voltaria ao 9.0.1; o `choco list` continua mostrando a versão do pacote, não do binário). Ajustes da primeira investigação, válidos mas que **não eram a causa**: `[Subtitle] codec = srt, subrip` (anime: `ass, srt, subrip`; o ffprobe chama SRT de `subrip`, então antes nunca copiava), legenda externa de texto copiada quando o codec está na lista (patch `03-copy-external-text-subtitle`), `fix-sub-duration = False`. Afetou arquivos de 5 a 12/12 (Clayface, Street Fighter, How to Rob a Bank, Guarding Stars, War of the Worlds S01E03/05/06/07, The Gilded Age S01E07 e S04E04), todos reconvertidos. A validação reprova áudio mais curto que a origem, então o bug não passa mais despercebido.
- **Legenda `.pt-br.srt` sem idioma nos modos que copiam legendas (2026-12-12, issue #5):** o SMA (`resources/lang.py`) só reconhecia códigos de 2/3 letras; `pt-br` virava `und` e ele caía no `[Subtitle] default-language`. O perfil composto de modos sem `legendas` (`modes.COPY_OVERRIDES`) zera `default-language`, então a legenda externa saía `und` e a validação reprovava ("legenda em português não foi embutida"; Mare of Easttown S01E01–03, modo `video+audio`). Patch `04-ietf-subtitle-language` lê `pt-br`/`pt_BR`/`en-us` pela parte do idioma. O teste rápido do `sma_manager` usa uma amostra `.pt-br.srt` no perfil completo **e** no composto `video+audio` e exige `language=por`. `sma.lock` passou para `78eb99f`.
- **QSV intermitente com closed captions (2026-12-14, issue #10):** em origens h264 com CC A53 no vídeo (o SMA põe `-bsf:v filter_units=remove_types=6`), o `h264_qsv` falhava ao acaso ("device failed (-17)", "Invalid FrameType:0"; Queer as Folk, Dogville): o mesmo arquivo falhava em pontos diferentes ou passava, e reproduzia fora do runner com o comando do SMA (1 em 6 rodadas). Patch 01 (`avcodecs.py`, `H264QSVCodec`) passa `-a53cc 0` quando o CC já vai ser removido (0 em 6 rodadas, amostra pequena). O runner repete o SMA uma vez no mesmo arquivo quando a saída tem esse erro do QSV (`is_transient_encoder_failure`, `QSV_RETRIES`; o SMA devolve a entrada após erro do ffmpeg).
- **Reconversão (2026-12-11):** `POST /api/auto/queue/<id>/reconvert` volta o item a `pending` com `reconvert=True` (limpo ao converter). O app manda `{"reconvert": true}` no `--file-list` (`_auto_file_entry`) e o runner não pula o arquivo por um `-FeliX` ao lado (`reconvert_paths`; a listagem velha do `Y:` ainda mostra o convertido com defeito apagado); o worker também não pula original de grupo ignorado (`-FLiX`). Legendas externas de vídeo lido via rclone (o `Y:` não mostra a pasta) também vêm pelo rclone (`remote_related_files`: `rclone lsf` da pasta + `copyto`, mesma regra de nome; antes a conversão saía sem a `.pt-br.srt` e a validação não cobrava). Originais na lixeira do Drive voltam com cópia server-side: `rclone copyto --drive-server-side-across-configs "netfelix,trashed_only=true:<caminho>" "netfelix:<caminho>"`.
- **Desmonitorar só DUAL (2026-12-03):** episódio/filme só é desmonitorado se o arquivo novo é `-FeliX` **e** DUAL (`\bdual\b` no nome, que o runner põe quando há áudio pt + outro); senão o worker marca `unmonitor=not_dual` (nota "mantido monitorado"), sem novas tentativas, para o Sonarr/Radarr ainda pegarem a versão dublada. Temporada só sai do monitoramento se todos os episódios são DUAL -FeliX.
- **Desmonitorar** (`web/arr_unmonitor.py`, `AutoWorker._unmonitor_one`): após a troca, só quando o Sonarr/Radarr já aponta para o arquivo novo (senão novo rescan e espera 2 min, desiste após 10 com aviso). Temporada só é desmonitorada se todos os episódios já foram ao ar, têm arquivo e todos são `-FeliX`. Conversões manuais em modo cloud com apagar original também (busca por tvdb/tmdb id, pois o runner reporta caminho UNC). `[Automation] unmonitor_after` (padrão ligado).
- **Telegram** (`web/notify.py`): `[Telegram] enabled, bot_token, chat_id, topic_id, failure_chat_id`; uma mensagem por episódio/filme assim que o runner o reporta (`_notify_event`, chamado no `series_event`; com capa, modo e tempo total com download/conversão/validação/envio vindos de `mode`/`timings` do evento), uma por falha; no fim do job só avisa se ele morreu sem nenhum evento (antes era uma mensagem por job, e um lote de 12 levava horas para avisar); nunca derruba conversão. Configurações → "Notificações e instância" → Testar. **TLS:** o Windows do servidor baixa certificados raiz sob demanda e o Python só lê os já instalados; faltava a raiz GoDaddy G2 do `api.telegram.org` (`CERTIFICATE_VERIFY_FAILED`, o Testar só dizia "Falhou"). O `notify.py` usa as raízes do sistema + `certifi` (`_ssl_context`, também no download da capa) e grava o motivo de falha no log (`[telegram] envio falhou: ...`).
- **Instância**: `[Instance] name` (vazio = hostname), em `/api/instance`, título da página e prefixo do Telegram.

## Unificação — fase 2: SQLite (2026-12-02)

Plano: `private/docs/superpowers/plans/2026-12-02-unificacao-fase2-sqlite.md`.

- Estado em `web/data/media-manager.db` (`web/store.py`): `queue_items` (fila, item inteiro em `data`), `jobs` (até 200; memória mantém 20), `job_files` (um por evento do runner, episódios **e** filmes, com `mode`, `timings` e `validation`), `series_meta`, `acervo_searches`, `settings_kv` (`last_history_id`, `radarr_last_history_id`; fallback para o config.ini). Uma conexão compartilhada sob lock (conexão por thread vazava uma por request do Werkzeug).
- `DbAutoQueue` (`web/queue_db.py`) tem a mesma interface de `AutoQueue`; `init_store()` no start: abre/migra (erro → exit 3), devolve `converting` para `pending`, restaura jobs. Backup diário em `web/data/backups/` (7 cópias).
- Migração: só se o `.db` não existe; montada em `media-manager.db.tmp` e trocada no fim; depois renomeia `auto_queue.json`, `jobs.json`, `series.json` para `*.json.migrado-AAAAMMDD` (falha ao renomear só gera aviso). JSON ilegível aborta (não perde dados em silêncio).
- `/api/dashboard` (séries por episódio; API sem uso no painel novo) é calculado de `job_files`: por episódio vale o último sucesso; falha conta só sem sucesso.
- Eventos do runner levam `timings` (`download`, `convert`, `validate`, `upload`, em s) e `mode`.
- Rollback: parar o app, apagar `web/data/media-manager.db*`, renomear os `.migrado-*` de volta e restaurar o código do `_backup_*`.

## Unificação — fase 3: painel novo + Acervo (2026-12-02)

Plano: `private/docs/superpowers/plans/2026-12-02-unificacao-fase3-front-acervo.md`.

- **Painel único** `web/templates/dashboard.html` (servido em `/`; o `index.html` e `/antigo` foram apagados). Topo: instância, estado da automação, KPIs de `/api/overview` (economia, convertidos, falhas 30 dias, fila), acompanhamento do job com as etapas Download → Conversão → Validação → Envio → Troca (linhas `MM_STAGE` do runner, `emit_stage`) e log via SSE. Abas: Automação (config + fila com filtros e ações), Acervo, Manual, Histórico, Configurações.
- **Acervo** (`web/acervo.py` filtros/resultados puros, `web/acervo_jobs.py` análises em segundo plano, rotas `/api/acervo/*`): busca no Sonarr (`series` + `episodefile` por série, 4 em paralelo) ou Radarr (`movie`) por pasta raiz, faixa de GB, esconder `-FeliX`/grupos ignorados, custom format e idioma de legenda; escolhe títulos e temporadas; a análise usa o mesmo ffprobe da automação (local, ou amostra via rclone quando o `Y:` não mostra o arquivo); o modo sugerido pode ser trocado; "Enviar para fila" cria itens com `source="acervo"`, `forced_mode` e `ignore_window` (padrão desmarcado = respeita a janela). Buscas salvas na tabela `acervo_searches`.
- **Worker:** item com `forced_mode` pula a análise, mas só se o arquivo ainda tem o tamanho analisado (`forced_size`; local ou `rclone_size`): mudou (upgrade com o mesmo nome) → o modo é descartado e o item é analisado de novo. Fora da janela o worker só inicia itens com `ignore_window`.
- **Fila:** item do Acervo nunca substitui um pendente do mesmo episódio/filme (vai para `skipped_existing`); um import do Sonarr/Radarr continua substituindo o pendente do Acervo. Uma análise do Acervo por vez: iniciar outra cancela a anterior.
- **Histórico:** `/api/history` (paginado, filtros tipo/status/texto) e `/api/history/stats` (tempo médio por modo, 30 dias) sobre `job_files`.
- **Configurações:** mesmo conteúdo do painel antigo (grupos, integrações com Testar, perfis, webhooks, Telegram/instância) + `[Behavior] validate_output`.
- `Store.read()` (lock nas leituras da conexão compartilhada): sem ele o Python do Mac (sqlite `threadsafety` 1) derrubava o app com segfault quando o painel consultava a fila durante um job.
- Testes do painel: `web/tests/test_dashboard_template.py` confere que toda rota `/api/...` citada no template existe e que o JS passa no `node --check` (pulado sem Node).


## Painel — pendências da fase 3 e pedidos de 2026-12-03

Plano: `private/docs/superpowers/plans/2026-12-02-unificacao-fase6-android-e-pendencias.md` (parte A).

- **Enviar para fila (Acervo):** o servidor recalcula `local_path` pelo mapeamento de `[Behavior]`, aceita `ignore_window` como texto ("false"), guarda `forced_size`; episódio sem série/temporada/episódio resolvidos volta em `unresolved` e não entra na fila.
- **KPIs:** a economia conta cada arquivo de entrada uma vez (conversões encadeadas não somam duas vezes); `by_tool` em `/api/overview` separa Sonarr (episódios) de Radarr (filmes), mostrado em linha própria nos cards Economizado/Convertidos.
- **Histórico:** a busca ignora acento e maiúsculas (`mm_fold` registrado na conexão SQLite). A coluna Tempos mostra o total (soma das etapas, `temposHistorico`) seguido de cada etapa. O "há Xs" das etapas do job conta a cada segundo no relógio do servidor (`server_time` em `/api/overview`).
- **Origem na fila:** selo Sonarr/Radarr pelo tipo do item (`kind`), com "via Acervo" quando veio do Acervo; filtro Sonarr/Radarr/Acervo.
- **Busca do Acervo em segundo plano** (`SearchRuns` em `acervo_jobs.py`, `POST /api/acervo/search/start` + `GET /api/acervo/search/run/<id>`): no celular, trocar de app matava a requisição aberta e a busca dava erro. A página consulta o andamento, retoma ao voltar (`visibilitychange`) e guarda filtros, resultados, seleção e análise em `localStorage` (`mm-acervo`, vale 6 h), então sobrevive à página descartada. `POST /api/acervo/search` (síncrono) continua existindo.
- **Logs por item:** cada job grava `web/logs/jobs/<job_id>.log` (mensagens do runner, sem linhas de progresso); o registro da automação também vai para `web/logs/automation.log` (rotação em 5 MB). Rotas `GET /api/logs/job/<job_id>` (serve até os últimos 512 KB) e `GET /api/auto/queue/<id>/log` (erro + linhas da automação que citam o item + log do job). Botão "Log" na fila e no histórico; log apagado → "Log não encontrado". Ao limpar `job_id` (falha, nova tentativa, job perdido, restart) o item guarda `last_job_id`, que a rota usa. Pode apagar `web/logs/jobs/*` à vontade para liberar espaço.
- **Lote na fila:** itens `converting` vêm com `batch_stage` (`_batch_stage`: o episódio em que o runner está — download/convert/validate —, `upload` para o que sobe em segundo plano, `waiting` para os outros); o painel mostra "aguardando no lote", "convertendo", "enviando"... (`seloStatus`). Iniciar um item limpa o `error` da tentativa anterior.
- **Ordem na fila:** coluna `#` = ordem em que a automação vai processar (`position` em `/api/auto/queue`, calculada por `queue_positions` em `automation.py`: lote em andamento primeiro, depois pendentes na ordem do worker, com os episódios da mesma série logo após o primeiro, até `BATCH_MAX`; é estimativa, porque o worker só junta no lote episódios com o mesmo modo). Itens concluídos/falhos/pulados ficam sem número. Todas as colunas ordenam ao clicar no cabeçalho (`CHAVES_FILA`, `compararFila`); padrão = `#` crescente, itens sem valor sempre no fim.
- **Prioridade Automação × Acervo (2026-12-06):** todo item tem categoria (`item_category` em `automation.py`: `source == "acervo"` → `acervo`; o resto, inclusive itens antigos sem `source`, → `auto`; `new_item` grava `source="auto"`). Item do Acervo só inicia quando **não há nenhum item da automação pendente** (pronto, esperando `settle_minutes` ou esperando o arquivo aparecer) — `acervo_blocked`; o worker escolhe por `by_priority` e o lote só junta episódios da mesma categoria. Fora da janela os itens da automação não podem iniciar, então não seguram itens do Acervo com `ignore_window`. Lote do Acervo em andamento **é interrompido** quando entra item da automação: o worker cria o arquivo de parada do job (`--stop-file`, `<file-list>.stop`, `_auto_request_stop` no app, `_yield_acervo_batch` no worker, marca `stop_requested` nos itens); o runner termina o episódio atual (com envio), não inicia o próximo, apaga os pré-downloads (`_Prefetcher.discard`) e sai; os episódios não iniciados voltam a `pending` sem contar tentativa (nota "lote interrompido: a automação tem prioridade"). Lote da automação nunca é interrompido; após restart do app o pedido de parada não existe mais. A `#` da fila segue a mesma ordem; `/api/auto/queue` devolve `category` e `held` (Acervo segurado pela automação); painel tem coluna/filtro "Categoria" (o filtro Origem ficou só Sonarr/Radarr).
- **Prioridade manual (2026-12-11):** botão "⬆ Prioridade" na fila (itens `pending`; `POST /api/auto/queue/<id>/prioritize`, desfaz com `unprioritize`) grava `priority_at` e torna o item pronto na hora (`available_at` = agora se estava esperando). Itens com prioridade vão antes de todos (o último clicado fica no topo; `_priority_key`/`by_priority` e `queue_positions` em `automation.py`), item do Acervo com prioridade não é segurado pela automação (nem os episódios do lote dele), mas a janela de horário continua valendo. Se há um lote rodando sem item com prioridade, ele **pausa** depois do episódio atual (mesmo mecanismo de parada do Acervo, inclusive lote da automação); conversão de um item só não é interrompida. `stop_requested` guarda o texto da nota. "Repetir" limpa a prioridade.
- **Pausar a automação para o lote (2026-12-12, issue #1):** com `paused`, o worker pede a parada (arquivo de parada) de todo lote em andamento com 2+ itens (`_pause_batches`); o episódio atual termina e os não iniciados voltam a `pending` com `resume_after = []`, então retomam primeiro quando o pause sai. Conversão de um item só não é interrompida. Antes o pause só impedia um lote novo e o atual ia até o fim.
- **Pré-download travado ao parar o lote (2026-12-12, issue #7):** ao parar, `_Prefetcher.keep` só espera um pré-download enquanto o `.partial` cresce; parado por `PREFETCH_STALL_SECONDS` (180 s) ele é abandonado (thread daemon, `.partial` fica) e o runner sai. Antes era `join()` sem limite: uma leitura travada no RaiDrive deixou um job "rodando" 35+ min sem fazer nada. O `wait()` do fluxo normal ainda espera sem limite (o arquivo é necessário e a cópia em primeiro plano usaria o mesmo `.partial`).
- **Lote pausado continua depois (2026-12-11):** ao pausar um lote (por prioridade ou por item da automação), os episódios não iniciados voltam a `pending` com `resume_after` = ids dos itens que passaram na frente (`yield_to` durante a parada). Assim que esses itens não estão mais pendentes/convertendo, o lote volta antes do resto da fila (`is_resuming`, ordem: prioridade → lote retomando → automação → Acervo; `jumps_queue` libera do bloqueio do Acervo; seta ↻ na coluna `#`). Itens que estavam convertendo quando o app reiniciou voltam com `resume_after = []` (retomam primeiro). Os pré-downloads prontos **não são apagados**: ficam no work_dir com `<nome>.mmprefetch` (tamanho) e o job que retoma o lote usa sem baixar de novo (`_kept_prefetch`; ignorado se o original mudou de tamanho); não usados por 3 dias são apagados no início de um job (`_remove_stale_prefetch`).
- **Análise do Acervo por parte:** cada arquivo analisado traz `summary` (`analysis_summary` em `acervo.py`, montado em `acervo_jobs._analyze_one`): vídeo (codec, resolução padrão, Mbps + ação: copiar / converter para H.264 em CRF N / reconverter em CRF N (passou de X kbps) / reduzir resolução). **`max-bitrate` não é teto:** no SMA ele só decide que o vídeo não pode ser copiado; com `crf` o QSV codifica por qualidade (`-global_quality`, o bitrate alvo é descartado) e `-maxrate` só entra com `crf-profiles` (vazio nos perfis). O alvo da análise traz `crf` do perfil (`video.crf` no resultado), áudio (faixas `língua CODEC canais`, até 3 + "+N", + copiar / converter para AAC) e legendas só com a ação (nada a fazer / remover N de M faixas / sem legenda pt-BR / embutir legenda externa). A contagem vem de `_subs_removed` (mesmas regras do `custom.py`), gravada em `subtitle.removed` e `subtitle.internal_pt` por `_decide_mode`. Colunas Vídeo/Áudio/Legendas na tabela da análise (amarelo = vai processar).
- **Busca por nome no Acervo:** campo "Série ou filme" (`title` nos filtros, `_title_ok` em `acervo.py`): procura no título, título original, `sortTitle` e títulos alternativos, sem diferenciar acento/maiúsculas; com nome preenchido a faixa de GB é ignorada (os outros filtros continuam valendo). Filtra antes de buscar os episódios, então a busca de uma série só consulta os arquivos dela. Enter no campo busca.
- **Celular (≤800 px):** etapas numa linha compacta, tabelas com rolagem lateral (min 640 px).

## Modos de processamento (2026-12-03)

Plano: `private/docs/superpowers/plans/2026-12-03-modos-combinados.md`.

- Modos = partes processadas; o resto é copiado: `video`, `audio`, `legendas`, `video+legendas`, `audio+legendas`, `video+audio`, `full` (as três), cada um com `-anime`. Nome canônico em `sickbeard/modes.py` (`parse_mode`: ordem livre, as três partes → `full`); o runner, o Acervo e o painel usam o mesmo nome.
- **Um perfil só:** o runner usa o perfil full da plataforma (`--platform-target`; `autoProcess.anime.ini` para `-anime`) e, para os outros modos, grava uma cópia em `<temp>/mm-profiles/` com as partes não processadas em copy (`compose_profile`, overrides iguais aos antigos perfis copy). Os `autoProcess.{video,audio,legendas}[.anime].ini` não são mais usados (só com `--config-video/--config-audio/--config-legendas` explícito). Consequência: o modo `audio` passou a usar o áudio do full (sem o `dynaudnorm` e 192k do antigo `audio.ini`).
- **Análise:** legenda precisa de trabalho se falta pt-BR compatível **ou** se a limpeza tiraria alguma faixa (língua fora de `[Subtitle] languages`, ou pt SDH/pt-PT/segunda completa/segunda forçada pelas regras do `custom.py`, carregado pelo caminho em `_subtitle_rules`). Faixa sem língua (`und`) não conta. Anime aceita `por, eng, jpn` e ASS. Muitas legendas travam players do Plex em algumas TVs; arquivo h264 com áudio ok e legendas sobrando vira `legendas` (remux).
- Áudio ok = faixa AAC (≤ max-channels) em `por`/`eng` **ou** todas as faixas já AAC ≤ max-channels, em qualquer língua (anime só com japonês AAC estéreo era reconvertido AAC→AAC por ~1,5%).
- Validação: h264 e "menor que a origem" valem para todo modo com `video` (`processes_video`).
- Painel: o job ativo mostra "modo: …" (`mode` em `/api/active-job` e no `active_job` do overview, lido do `--mode` do comando); seletores do Manual e do Acervo têm os 7 modos (`MODOS`).

## Celular

- O app Android (fase 6) foi removido em 2026-12-12; no celular use o navegador.
- O painel guarda a busca do Acervo em `localStorage` (6 h), então ela sobrevive ao navegador do celular descartar a aba.
- O painel funciona sob um caminho (`https://host/mm/` atrás de proxy): `urlPainel()` prefixa as chamadas `/api/...` com o caminho da página.

## Acesso externo (proxy reverso)

O painel funciona atrás de um proxy reverso com autenticação (por exemplo Pangolin, Cloudflare Tunnel ou Tailscale): publicar o recurso HTTPS apontando para `http://127.0.0.1:5000`. O SSE do log (`/api/stream/<job_id>`) já responde com `Cache-Control: no-cache` e `X-Accel-Buffering: no`. Se os webhooks do Sonarr/Radarr passarem pelo proxy, liberar `/api/auto/sonarr` e `/api/auto/radarr` da autenticação do proxy (eles já exigem o token próprio). A configuração da instância do mantenedor está nas notas privadas (`private/docs/pangolin.md`).
