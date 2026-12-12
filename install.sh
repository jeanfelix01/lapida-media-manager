#!/usr/bin/env bash
# Lapida: instalação no macOS/Linux (também serve para reparar/reinstalar).
#  - confere Python 3.9+, git e ffmpeg/ffprobe
#  - baixa o SMA na versão do sickbeard/sma.lock, aplica nossos patches, cria a .venv
#  - cria sickbeard/config.ini e secrets.ini a partir dos modelos (nunca sobrescreve)
set -euo pipefail
cd "$(dirname "$0")"

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mAVISO:\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mERRO:\033[0m %s\n' "$*" >&2; exit 1; }

PYTHON="${PYTHON:-python3}"
command -v "$PYTHON" >/dev/null || die "Python 3 não encontrado (macOS: brew install python; Debian/Ubuntu: sudo apt install python3 python3-venv)"
"$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
  || die "Python 3.9 ou mais novo é necessário ($("$PYTHON" --version))"
"$PYTHON" -c 'import venv' 2>/dev/null || die "módulo venv ausente (Debian/Ubuntu: sudo apt install python3-venv)"
command -v git >/dev/null || die "git não encontrado (macOS: xcode-select --install; Debian/Ubuntu: sudo apt install git)"
if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null; then
  warn "ffmpeg/ffprobe fora do PATH (macOS: brew install ffmpeg; Debian/Ubuntu: sudo apt install ffmpeg). A conversão precisa deles."
elif ffmpeg -hide_banner -version 2>/dev/null | head -n1 | grep -Eq 'version n?9\.0([.-]|$| )'; then
  warn "ffmpeg 9.0.x detectado: ele corta o áudio quando uma legenda termina antes do fim. Use 9.1+ ou 8.x."
fi
command -v rclone >/dev/null || warn "rclone não encontrado (opcional: só para o fallback do Google Drive)."

say "SMA (sickbeard_mp4_automator) + patches + ambiente virtual"
"$PYTHON" sickbeard/sma_manager.py install --python "$PYTHON"

if [ ! -f sickbeard/config.ini ]; then
  cp sickbeard/config.example.ini sickbeard/config.ini
  say "criado sickbeard/config.ini (ajuste caminhos/plataforma ou use a aba Configurações)"
fi
if [ ! -f secrets.ini ]; then
  cp secrets.example.ini secrets.ini
  say "criado secrets.ini (credenciais; preencha pela aba Configurações)"
fi
chmod 600 secrets.ini

cat <<EOF

Pronto. Para abrir o painel:
  sickbeard/sickbeard_mp4_automator/.venv/bin/python web/app.py
e acesse http://localhost:5000

Testes:
  sickbeard/sickbeard_mp4_automator/.venv/bin/python -m unittest discover -s web/tests
EOF
