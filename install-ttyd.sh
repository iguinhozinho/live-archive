#!/bin/bash
# Instala o ttyd (terminal web) a partir do GitHub releases e configura o systemd.

set -euo pipefail

INSTALL_PATH="/usr/local/bin/ttyd"
TTYD_VERSION="1.7.7"
SERVICE_PATH="/etc/systemd/system/ttyd.service"
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "$(uname -m)" in
  x86_64)
    TTYD_ASSET="ttyd.x86_64"
    TTYD_SHA256="8a217c968aba172e0dbf3f34447218dc015bc4d5e59bf51db2f2cd12b7be4f55"
    ;;
  aarch64|arm64)
    TTYD_ASSET="ttyd.aarch64"
    TTYD_SHA256="b38acadd89d1d396a0f5649aa52c539edbad07f4bc7348b27b4f4b7219dd4165"
    ;;
  *)
    echo "Erro: arquitetura sem binario ttyd verificado: $(uname -m)" >&2
    exit 1
    ;;
esac

DOWNLOAD_URL="https://github.com/tsl0922/ttyd/releases/download/${TTYD_VERSION}/${TTYD_ASSET}"
TEMP_BINARY="$(mktemp)"
trap 'rm -f "$TEMP_BINARY"' EXIT

if [[ "${EUID}" -ne 0 ]]; then
  echo "Erro: este script precisa ser executado como root (sudo bash install-ttyd.sh)."
  exit 1
fi

echo "Instalando ttyd (terminal web)..."

echo "[1/4] Baixando ttyd..."
curl --fail --location --silent --show-error "$DOWNLOAD_URL" -o "$TEMP_BINARY"
echo "${TTYD_SHA256}  ${TEMP_BINARY}" | sha256sum --check --status

echo "[2/4] Aplicando permissao de execucao..."
chmod 0755 "$TEMP_BINARY"

if ! "$TEMP_BINARY" --version >/dev/null 2>&1; then
  echo "Erro: instalacao do ttyd falhou."
  exit 1
fi

install -m 0755 "$TEMP_BINARY" "$INSTALL_PATH"
echo "ttyd instalado em $INSTALL_PATH"

echo "[3/4] Copiando unit systemd para $SERVICE_PATH..."
cp "${PROJECT_DIR}/deploy/systemd/ttyd.service" "$SERVICE_PATH"
sed -i "s|/root/live-archive|${PROJECT_DIR}|g" "$SERVICE_PATH"
sed -i "s|Environment=HOME=/root|Environment=HOME=${HOME}|g" "$SERVICE_PATH"

echo "[4/4] Habilitando e iniciando o servico..."
systemctl daemon-reload
systemctl enable --now ttyd

if systemctl is-active --quiet ttyd; then
  echo ""
  echo "ttyd em execucao somente em 127.0.0.1:7681."
  echo "Use um tunel SSH ou Tailscale Serve; a porta nao fica publica."
  echo "Usuario: admin | Senha: valor de TTYD_PASSWORD no .env"
  echo ""
  echo "Comandos uteis:"
  echo "  systemctl status ttyd"
  echo "  journalctl -u ttyd -f"
  echo "  systemctl restart ttyd"
else
  echo "Erro: o servico ttyd nao iniciou. Verifique: journalctl -u ttyd -n 30"
  exit 1
fi
