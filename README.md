# Live Archive

Português · [English](README.en.md)

Grave lives do Instagram no seu servidor e acompanhe as gravações pelo painel web.

## Instalação rápida

No servidor Linux, você precisa de Git e Docker com Compose.

### 1. Baixe e configure

```bash
git clone https://github.com/iguinhozinho/live-archive.git
cd live-archive
cp .env.example .env
nano .env
```

Defina no `.env` uma senha exclusiva para o painel; o Compose não inicia se ela estiver vazia:

```dotenv
DASHBOARD_ADMIN_PASSWORD=
TARGETS=perfil_que_vai_transmitir
```

`TARGETS` recebe os perfis que você quer monitorar, sem `@` e separados por vírgula.

### 2. Inicie os serviços

```bash
mkdir -p data/{config,cookies,downloads,logs,sessions}
sudo chown -R 1000:1000 data
docker compose up -d --build
docker compose ps
```

### 3. Abra o painel e adicione uma conta

- **Na mesma máquina:** abra [127.0.0.1:8080](http://127.0.0.1:8080).
- **Em um servidor remoto:** no seu computador, rode `ssh -N -L 8080:127.0.0.1:8080 usuario@servidor`. Com o túnel aberto, acesse o mesmo endereço no navegador. Não abra a porta 8080 para a internet.

Entre com `DASHBOARD_ADMIN_PASSWORD`. Em **Contas → Adicionar conta**, selecione **Monitoramento e captura** e informe o `sessionid` da sua conta do Instagram. No navegador onde você está logado, procure o cookie em **Ferramentas do desenvolvedor → Armazenamento (Application no Chrome) → Cookies**. Não coloque o cookie no Git.

### Acesso remoto com Cloudflare (opcional)

O túnel pode publicar o painel sem abrir uma porta de entrada na VPS, mas o
hostname precisa estar protegido por uma aplicação e uma política do Cloudflare
Access antes de ser publicado. Restrinja a política à sua identidade e teste que
uma sessão não autenticada recebe bloqueio. Se `cloudflared` roda diretamente
na VPS, use `http://127.0.0.1:8080` como serviço de origem; mantenha
`DASHBOARD_HOST_BIND=127.0.0.1`. Não publique o terminal `ttyd`.

Sem um domínio configurado no Cloudflare, continue usando o túnel SSH acima.
Cloudflare Tunnel protege o acesso de entrada ao painel; não troca o IP de
saída do poller nem melhora a autenticação ou a saúde das contas do Instagram.
Se já houver um `cloudflared` ativo na VPS, confira as rotas atuais antes de
alterar a configuração; não substitua o túnel de outro serviço.

## Primeira gravação

1. Inicie uma transmissão de teste em um dos perfis configurados em `TARGETS`.
2. Acompanhe o painel. Sem push, o intervalo padrão entre consultas é de 5 minutos.
3. Encerre a transmissão e aguarde a finalização. Baixe o arquivo pelo painel ou abra-o em `data/downloads/`.

O detector usa uma integração não oficial. A gravação depende dos segmentos e resoluções que o Instagram disponibilizar quando a captura começar.

## Integrações

| Recurso | Configuração |
| --- | --- |
| Telegram | Preencha `TELEGRAM_BOT_TOKEN` e `TELEGRAM_CHAT_ID` no `.env`. |
| Google Drive | Configure um remote do rclone, coloque a configuração em `data/rclone.conf` e ajuste `RCLONE_REMOTE` e `RCLONE_FOLDER`. |
| Cookies do yt-dlp | Se o fallback precisar deles, use um arquivo Netscape em `data/cookies/instagram.txt`. |
| Notificações FBNS | Consulte o bloco FBNS de `.env.example`. O polling funciona sem push. |

Após editar o `.env`, aplique as mudanças com `docker compose up -d`.

O piloto `compose.fbns-pilot.yml` roda sem consultas periódicas por padrão. Use um diretório de dados
separado. Configure uma conta `notification_only` para receber eventos e uma
`capture` para resolver a transmissão após um aviso. Não compartilhe sessões.
O listener passivo requer estado FBNS provisionado. No piloto, o estado fica em
`/data/config/instagrapi_fbns_state.json`; no Compose principal, em
`/data/instagrapi_fbns_state.json` no volume separado `fbns_state`.
Somente o perfil Compose `protected` ativa consultas periódicas. Ele não é necessário para usar o Direct.

**Seu perfil alvo compartilha lives em um canal?** Veja o [piloto Direct](docs/realtime.md).
Ele não exige registro FBNS. Comece em observação e confirme o canal antes de liberar
a captura. Se o perfil não compartilhar a live, esse método sozinho não a detectará.

O dashboard do piloto fica restrito a `127.0.0.1:18080`. Defina
`PILOT_DASHBOARD_PASSWORD` no `.env` ou no ambiente do shell e acesse por um
túnel SSH local; nenhuma porta do dashboard precisa ser aberta na internet.

```bash
export PILOT_TARGET=perfil_de_teste
export PILOT_DASHBOARD_PASSWORD='use-uma-senha-unica'
mkdir -p data-fbns-pilot/{config,sessions,downloads,logs}
sudo chown -R 1000:1000 data-fbns-pilot
docker compose -f compose.fbns-pilot.yml up -d --build
docker compose -f compose.fbns-pilot.yml logs -f fbns-listener ipc-server worker
```

Confirme a chegada de um aviso real e o início da captura antes de trocar
o detector atual. Para encerrar o piloto, use `docker compose -f compose.fbns-pilot.yml down`.

## Quando algo não funcionar

| Sintoma | Onde olhar primeiro |
| --- | --- |
| Painel não abre | Confira `docker compose ps` e, se for remoto, o túnel SSH. |
| Monitoramento inconclusivo | A consulta não confirmou se o perfil está ao vivo. Confira o motivo no painel e os logs do poller. |
| Conta rejeitada | Resolva o desafio no Instagram e renove a sessão no painel. Não force tentativas durante o cooldown. |
| Live detectada, mas sem arquivo | Confira os logs do worker (`celery-worker`). |
| Arquivo local sem cópia no Drive | Confira o remote do rclone e use a prévia de recuperação. |

```bash
docker compose logs --tail=80 dashboard poller celery-worker
docker compose exec poller python -m live_archive.main --check
docker compose exec poller python -m live_archive.doctor
docker compose exec celery-worker python -m live_archive.recovery --dry-run
```

Para parar os serviços, use `docker compose stop`. Preserve `data/` e não use `docker compose down -v` durante atualizações: ele remove o volume da fila.

## Desenvolvimento

O backend fica em `src/live_archive/`, a interface em `frontend/` e os testes em `tests/`. Use Python 3.11 e Node.js 24 para alinhar com as imagens. Instale FFmpeg e ffprobe para rodar o teste de captura local.

```bash
python -m pip install --require-hashes -r requirements.txt
python -m pip install --no-deps -e .
python -m unittest discover -q
python -m live_archive.capture_drill --duration 6
npm --prefix frontend ci
npm --prefix frontend test
npm --prefix frontend run build
```

O teste sintético não usa contas reais nem valida Instagram, push ou Drive. Veja [as referências técnicas](docs/upstreams.md).

## Licença

[MIT](LICENSE).
