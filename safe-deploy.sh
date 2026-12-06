#!/usr/bin/env bash
# Deploy only between broadcasts. Restarting celery-worker stops ffmpeg/yt-dlp.
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"

check_recorders() {
  local ids id processes
  ids="$(docker compose ps -q celery-worker poller)" || exit 75
  for id in $ids; do
    if ! processes="$(docker top "$id" -eo pid,cmd)"; then
      echo "RECUSA: nao foi possivel confirmar que nao ha gravacao ativa." >&2
      exit 75
    fi
    if grep -Eq '[f]fmpeg|[y]t-dlp' <<< "$processes"; then
      echo "RECUSA: existe uma gravacao ativa. Nenhum container foi reiniciado."
      exit 75
    fi
  done
}

check_recorders

# Atualize o checkout antes de chamar este script. Ele nao faz git pull porque
# alguns servidores usam deploy autenticado por bundle/SSH, nao por HTTPS.
docker compose build poller celery-worker dashboard fbns-listener ipc-server
check_recorders
docker compose up -d --force-recreate poller celery-worker dashboard fbns-listener ipc-server
docker compose exec -T poller python -m live_archive.main --check

echo "Deploy concluido sem gravacao ativa."
