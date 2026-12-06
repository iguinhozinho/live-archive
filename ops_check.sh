#!/usr/bin/env bash
set -uo pipefail

PROJECT_DIR="${PROJECT_DIR:-/root/live-archive}"

section() {
  echo
  echo "============================================================"
  echo "$1"
  echo "============================================================"
}

run() {
  echo
  echo "+ $*"
  "$@" 2>&1 || true
}

cd "$PROJECT_DIR" || {
  echo "ERRO: PROJECT_DIR nao encontrado: $PROJECT_DIR"
  exit 1
}

section "Sistema"
run date -Is
run hostname -I
run df -h / /data
run free -h

section "Docker Compose"
run docker compose ps
run docker compose config --services

section "Logs recentes dos containers"
run docker compose logs --tail=120 poller
run docker compose logs --tail=120 celery-worker
run docker compose logs --tail=120 fbns-listener
run docker compose logs --tail=120 ipc-server
run docker compose logs --tail=80 dashboard

section "Diagnostico dentro do container poller"
run docker compose exec -T poller python -m live_archive.selftest
run docker compose exec -T poller python -m live_archive.main --check
run docker compose exec -T poller python -m live_archive.doctor
run docker compose exec -T poller python -m live_archive.doctor --network
run docker compose exec -T poller python -c "from live_archive.config import DOWNLOAD_DIR, LOG_FILE, RECORDING_CONTAINER; print('DOWNLOAD_DIR=', DOWNLOAD_DIR); print('LOG_FILE=', LOG_FILE); print('RECORDING_CONTAINER=', RECORDING_CONTAINER)"
run docker compose exec -T poller python -c "from live_archive.main import is_fbns_active; print('FBNS_SOCKET_ACTIVE=', is_fbns_active())"

section "Teste manual de deteccao por polling"
run docker compose exec -T poller python -c 'from live_archive.monitor import is_user_live; print(is_user_live())'

section "Arquivos locais e Drive"
run docker compose exec -T poller find /data/downloads /app/downloads -maxdepth 1 -type f -printf '%p\t%k KB\t%TY-%Tm-%Td %TH:%TM\n'
run docker compose exec -T poller rclone --config /data/rclone.conf lsd gdrive:
run docker compose exec -T poller rclone --config /data/rclone.conf ls gdrive:Live-Archive

section "IPC/FBNS"
run docker compose exec -T ipc-server ls -lah /tmp/ipc
run docker compose exec -T poller ls -lah /tmp/ipc
run docker compose exec -T fbns-listener ls -lah /tmp/ipc /app

section "ttyd / Terminal Operacional"
run systemctl status ttyd --no-pager
run journalctl -u ttyd -n 80 --no-pager
run ss -ltnp
run curl -I --max-time 5 http://127.0.0.1:7681

section "Firewall local"
run ufw status verbose
run iptables -S

section "Fim"
echo "Se o telefone recebeu push mas fbns-listener nao mostrou push/live nos logs, a conta IG usada pelo FBNS provavelmente nao recebeu a notificacao."
echo "Ela precisa seguir o alvo e ter notificacoes de live ativadas no Instagram."
