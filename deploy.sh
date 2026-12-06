#!/usr/bin/env bash
set -euo pipefail

REPO_URL="${REPO_URL:-}"
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${PROJECT_DIR}/venv"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Erro: execute como root (sudo bash deploy.sh)."
  exit 1
fi

configure_docker_repository() {
  install -m 0755 -d /etc/apt/keyrings
  if [[ ! -f /etc/apt/keyrings/docker.asc ]]; then
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
  fi

  . /etc/os-release
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
    > /etc/apt/sources.list.d/docker.list
}

install_docker() {
  if command -v docker >/dev/null 2>&1; then
    if docker compose version >/dev/null 2>&1; then
      echo "Docker e Docker Compose ja instalados."
      systemctl enable --now docker
      return
    fi

    echo "Instalando apenas o plugin Docker Compose; o Engine existente nao sera atualizado."
    configure_docker_repository
    apt-get update
    apt-get install -y --no-upgrade docker-compose-plugin
    systemctl enable --now docker
    return
  fi

  echo "Instalando Docker Engine e Compose plugin..."
  configure_docker_repository
  apt-get update
  apt-get install -y --no-upgrade docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  systemctl enable --now docker
}

base_dependencies_ready() {
  command -v python3 >/dev/null 2>&1 \
    && python3 -c 'import venv, ensurepip' >/dev/null 2>&1 \
    && command -v git >/dev/null 2>&1 \
    && command -v ffmpeg >/dev/null 2>&1 \
    && command -v curl >/dev/null 2>&1 \
    && [[ -r /etc/ssl/certs/ca-certificates.crt ]]
}

echo "[1/7] Verificando dependencias do sistema..."
if base_dependencies_ready; then
  echo "Dependencias base ja instaladas; sem alteracoes no APT."
else
  echo "Instalando dependencias ausentes sem atualizar pacotes existentes..."
  apt-get update
  apt-get install -y --no-upgrade python3 python3-pip python3-venv git ffmpeg curl ca-certificates gnupg lsb-release
fi

install_docker

echo "[3/7] Preparando diretorios persistentes em /data..."
mkdir -p /data/config /data/cookies /data/downloads /data/logs /data/sessions
chown 1000:1000 /data /data/{config,cookies,downloads,logs,sessions}

echo "[4/7] Clonando ou atualizando repositorio em ${PROJECT_DIR}..."
if [[ -d "${PROJECT_DIR}/.git" ]]; then
  git -C "${PROJECT_DIR}" pull --ff-only
else
  : "${REPO_URL:?Informe REPO_URL para clonar o projeto}"
  git clone "${REPO_URL}" "${PROJECT_DIR}"
fi

echo "[5/7] Criando venv para scripts de manutencao..."
python3 -m venv "${VENV_DIR}"
"${VENV_DIR}/bin/pip" install --require-hashes -r "${PROJECT_DIR}/requirements.txt"
"${VENV_DIR}/bin/pip" install --no-deps -e "${PROJECT_DIR}"

echo "[6/7] Preparando arquivos de configuracao..."
if [[ ! -f "${PROJECT_DIR}/.env" ]]; then
  cp "${PROJECT_DIR}/.env.example" "${PROJECT_DIR}/.env"
  sed -i 's|^HOST_DATA_DIR=./data$|HOST_DATA_DIR=/data|' "${PROJECT_DIR}/.env"
  if [[ ! -f "/data/config/instagram_accounts.json" && -f "${PROJECT_DIR}/instagram_accounts.json.example" ]]; then
    cp "${PROJECT_DIR}/instagram_accounts.json.example" "/data/config/instagram_accounts.json"
  fi

  echo
  echo "Arquivo .env criado em ${PROJECT_DIR}/.env"
  echo "Arquivo instagram_accounts.json em /data/config/instagram_accounts.json"
  echo
  echo "Antes de rodar o script novamente, complete estas tres etapas:"
  echo
  echo "1. Preencha o arquivo .env e as contas do Instagram:"
  echo "   nano ${PROJECT_DIR}/.env"
  echo "   nano /data/config/instagram_accounts.json"
  echo
  echo "2. Copie o arquivo de cookies do Instagram do seu computador local para o servidor:"
  echo "   (rodar no seu computador, nao no servidor)"
  echo "   scp /caminho/local/instagram.txt root@<IP_DO_SERVIDOR>:/data/cookies/instagram.txt"
  echo
  echo "3. Configure o rclone para conectar ao Google Drive:"
  echo "   cd ${PROJECT_DIR} && docker compose run --rm --build --no-deps poller rclone config --config /data/rclone.conf"
  echo "   (novo remote > Google Drive > nome: gdrive > autenticar via URL no seu computador)"
  echo "   Depois teste com: docker compose run --rm --no-deps poller rclone lsd --config /data/rclone.conf gdrive:"
  echo
  echo "Depois dessas tres etapas, rode: cd ${PROJECT_DIR} && bash deploy.sh"
  exit 0
fi

echo "[7/7] Subindo stack Docker Compose e timer do resumo semanal..."
cd "${PROJECT_DIR}"
chmod +x ops_check.sh

bash "${PROJECT_DIR}/safe-deploy.sh"

echo "Validando configuracao dentro do container poller..."
docker compose exec -T poller python -m live_archive.main --check
docker compose exec -T poller python -m live_archive.selftest
docker compose exec -T poller python -m live_archive.doctor

cp "${PROJECT_DIR}/deploy/systemd/weekly-report.service" /etc/systemd/system/weekly-report.service
cp "${PROJECT_DIR}/deploy/systemd/weekly-report.timer" /etc/systemd/system/weekly-report.timer
systemctl daemon-reload
systemctl enable --now weekly-report.timer

if [[ -x "${PROJECT_DIR}/install-ttyd.sh" ]]; then
  echo "Instalando ttyd (terminal web opcional)..."
  bash "${PROJECT_DIR}/install-ttyd.sh"
fi

echo
echo "Deploy Docker concluido."
echo "Ver containers:       docker compose ps"
echo "Logs do poller:       docker compose logs -f poller"
echo "Logs do worker:       docker compose logs -f celery-worker"
echo "Dashboard (loopback): http://127.0.0.1:${DASHBOARD_PORT:-8080}"
echo "Acesso remoto:        use um tunel privado; veja a secao de acesso no README"
echo "Testar Drive:         docker compose exec poller rclone lsd --config /data/rclone.conf gdrive:"
echo "Selftest:             docker compose exec poller python -m live_archive.selftest"
echo "Diagnostico completo: docker compose exec poller python -m live_archive.doctor --network"
echo "Reenviar pendentes:   docker compose exec poller python -m live_archive.recovery"
