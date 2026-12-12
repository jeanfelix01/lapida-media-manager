# Parâmetros do runner (`sickbeard/run_sma_series.py`)

O painel chama o runner sozinho (abas Automação, Acervo e Manual). Este guia é para quem quer rodar uma conversão pela linha de comando ou entender o que o painel faz.

Use o Python da `.venv` criada pelo instalador e rode de dentro de `sickbeard/`:

```bash
cd sickbeard
sickbeard_mp4_automator/.venv/bin/python run_sma_series.py --input "/midias/Serie (2024)/Season 01" --mode full
# Windows: sickbeard_mp4_automator\.venv\Scripts\python.exe run_sma_series.py ...
```

**Precedência:** parâmetro da linha de comando > `sickbeard/config.ini` > padrão do runner.

## Entrada e saída

| Parâmetro | O que faz |
|---|---|
| `--input` | Arquivo de vídeo ou pasta. Dispensável quando há `origin_path` (modo nuvem). |
| `--origin-path` | Pasta de origem no **modo nuvem**: cada vídeo é baixado para o `work_dir`, convertido, validado e enviado de volta. |
| `--file-list` | JSON com a lista de arquivos (o que a automação usa); cada item pode trazer o caminho do `rclone`. |
| `--output-dir` | Onde gravar os convertidos fora do modo nuvem (padrão: `<entrada>/convertidos`). |
| `--work-dir` | Pasta de trabalho local (padrão: `[Paths] work_dir`). |
| `--recursive` / `--no-recursive` | Incluir subpastas. |
| `--keep-relative` | Mantém a estrutura de pastas dentro de `--output-dir`. |
| `--in-place` | Processa o arquivo original direto (o SMA pode renomeá-lo para `.original`). |
| `--allow-stage-copy` | Permite copiar quando não dá para criar link na preparação. |
| `--delete-original` / `--no-delete-original` | Apagar o original depois de converter, validar e mover. |
| `--prefetch N` | Modo nuvem: quantos episódios seguintes baixar enquanto converte (0 desliga; padrão 2). |
| `--stop-file` | Se este arquivo passar a existir, termina o episódio atual e para o lote. |

## O que processar

| Parâmetro | O que faz |
|---|---|
| `--mode` | `full`, `video`, `audio`, `legendas`, `video+legendas`, `audio+legendas`, `video+audio`, cada um com sufixo `-anime` opcional. O que não está no modo é copiado. |
| `--platform-target` | `auto`, `qsv-fast`, `qsv`, `qsv-quality`, `nvidia`, `rtx3070`, `amd`, `bc250`, `cpu`, `macos`. `auto` testa os encoders desta máquina (um quadro de teste): VideoToolbox no macOS, senão Intel QSV (`qsv-fast`), senão NVIDIA (`nvidia`), senão `cpu`. |
| `--force-convert` | Converte mesmo o que o SMA copiaria (`-fc` do SMA). |
| `--options-only` | Só mostra o plano do SMA (`-oo`), sem converter. |
| `--skip-tag` | Tag dos convertidos: vai no nome e faz pular o que já tem a tag. Vazio = sem tag. |

## Metadados e nome do arquivo

| Parâmetro | O que faz |
|---|---|
| `--tvdbid` | ID do TVDB da série (título do episódio e metadados). |
| `--media movie` | Trata a entrada como filme: nome `Titulo.(Ano)...mkv` e metadados pelo TMDB. |
| `--tmdbid`, `--movie-title`, `--movie-year` | Dados do filme (sem eles, usa a pasta `Titulo (Ano)`). |

## Perfis

Cada plataforma tem um perfil em `sickbeard/sma-h264/config/autoProcess.<plataforma>.ini` (anime: `autoProcess.anime.ini`). Para os modos parciais, o runner monta uma cópia temporária do perfil da plataforma com as partes não processadas em `copy`.

| Parâmetro | O que faz |
|---|---|
| `--config-<plataforma>` (`--config-qsv-fast`, `--config-nvidia`...) | Usa outro arquivo no lugar do perfil daquela plataforma. |
| `--config-anime` | Outro perfil para os modos `-anime`. |
| `--config-audio`, `--config-video`, `--config-legendas` | Um perfil pronto para aquele modo, em vez da cópia montada a partir da plataforma. |
| `--config` | Perfil reserva (padrão `autoProcess.qsv.fast.ini`); a pasta dele é onde os perfis são procurados. |

## SMA e saída na tela

| Parâmetro | O que faz |
|---|---|
| `--sma-root` | Pasta do SMA (padrão: `sickbeard/sickbeard_mp4_automator`). |
| `--python` | Python usado para o SMA (padrão: a `.venv` do SMA). |
| `--log-dir` | Logs de cada arquivo (padrão: `sickbeard/logs`). |
| `--no-auto` | Não passa `-a` ao SMA. |
| `--allow-delete` | Deixa o próprio SMA apagar o original (sem `-nd`). Normalmente quem cuida disso é o runner. |
| `--extra "..."` | Argumentos extras para o `manual.py` do SMA (pode repetir). |
| `--verbose-screen` | Mostra toda a saída do SMA, não só o progresso. |

## Exemplos

```bash
# Pasta de uma temporada, plataforma detectada
python run_sma_series.py --input "/midias/Serie (2024)/Season 01" --mode full --platform-target auto

# Só limpar/embutir legendas (remux, sem reconverter vídeo e áudio)
python run_sma_series.py --input "/midias/Serie (2024)/Season 01" --mode legendas

# Filme
python run_sma_series.py --input "/midias/Filmes/Avatar (2009)/Avatar.2009.mkv" --media movie --tmdbid 19995

# Ver o plano do SMA sem converter
python run_sma_series.py --input "/midias/video.mkv" --mode full --options-only
```
