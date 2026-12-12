#!/usr/bin/env bash
# Envia o repositório público e o privado (private/) de uma vez.
#   scripts/push-all.sh                 só push (você já fez os commits)
#   scripts/push-all.sh "mensagem"      commit de tudo nos dois (se houver mudança) e push
set -euo pipefail
cd "$(dirname "$0")/.."
msg="${1:-}"

push_repo() {
  local dir="$1" name="$2"
  if [ ! -d "$dir/.git" ]; then
    echo "-- $name: não é um repositório git ($dir); pulando"
    return
  fi
  echo "== $name"
  if [ -n "$msg" ] && [ -n "$(git -C "$dir" status --porcelain)" ]; then
    git -C "$dir" add -A
    git -C "$dir" commit -m "$msg"
  fi
  git -C "$dir" push
}

push_repo . "público"
push_repo private "privado"
