#!/bin/bash
# Deploy script para o dashboard do live-archive

set -e

PROJECT_DIR="/root/live-archive"
SERVICE_FILE="/etc/systemd/system/dashboard.service"

echo "📊 Fazendo deploy do Dashboard Live Archive..."

# 1. Verificar se o projeto existe
if [ ! -d "$PROJECT_DIR" ]; then
    echo "❌ Erro: Projeto nao encontrado em $PROJECT_DIR"
    exit 1
fi

# 2. Copiar o arquivo service
echo "📋 Copiando dashboard.service..."
sudo cp "$PROJECT_DIR/deploy/systemd/dashboard.service" "$SERVICE_FILE"

# 3. Recarregar systemd
echo "🔄 Recarregando systemd..."
sudo systemctl daemon-reload

# 4. Habilitar dashboard para iniciar automaticamente
echo "✅ Habilitando dashboard..."
sudo systemctl enable dashboard

# 5. Iniciar dashboard
echo "🚀 Iniciando dashboard..."
sudo systemctl start dashboard

# 6. Verificar status
echo "📍 Verificando status..."
sleep 2

if sudo systemctl is-active --quiet dashboard; then
    echo ""
    echo "✅ Dashboard iniciado com sucesso!"
    echo ""
    echo "📊 Acesse em: http://localhost:8080"
    echo ""
    echo "Comandos uteis:"
    echo "  Ver status:   sudo systemctl status dashboard"
    echo "  Ver logs:     journalctl -u dashboard -f"
    echo "  Parar:        sudo systemctl stop dashboard"
    echo "  Reiniciar:    sudo systemctl restart dashboard"
    echo ""
else
    echo "❌ Erro ao iniciar dashboard. Verificando logs..."
    journalctl -u dashboard -n 20
    exit 1
fi
