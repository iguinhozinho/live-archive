# Live Archive

Grave lives autorizadas do Instagram em um servidor próprio e acompanhe tudo pelo navegador. Você pode começar só com a gravação local; Telegram e Google Drive são opcionais.

## Instalação rápida

Você precisa de **Git e Docker com Compose no servidor Linux**. Não precisa instalar Python, Node.js ou FFmpeg no host. Os comandos abaixo são para o terminal do servidor.

### 1. Baixe e configure

```bash
git clone https://github.com/iguinhozinho/live-archive.git
cd live-archive
cp .env.example .env
nano .env
```

Edite estas duas linhas no **.env**, mantendo as demais como estão:

```dotenv
DASHBOARD_ADMIN_PASSWORD=SUBSTITUA_POR_UMA_SENHA_FORTE
TARGETS=perfil_que_vai_transmitir
```

Troque os exemplos pelos seus valores. Se houver mais de um perfil, separe por vírgula e não use `@`. O alvo é quem transmite; a conta de captura é a conta que você cadastra no passo 3.

### 2. Inicie os serviços

Na raiz do projeto, prepare as pastas de dados para o usuário não-root do container:

```bash
mkdir -p data/{config,cookies,downloads,logs,sessions}
sudo chown -R 1000:1000 data
docker compose up -d --build
docker compose ps
```

Se o Docker precisar de `sudo` no seu servidor, use-o também nos comandos `docker compose`.

### 3. Abra o painel e adicione uma conta

- **Na mesma máquina:** abra [127.0.0.1:8080](http://127.0.0.1:8080).
- **Em um servidor remoto:** no seu computador, rode `ssh -N -L 8080:127.0.0.1:8080 usuario@servidor`. Com o túnel aberto, acesse o mesmo endereço no navegador. Não abra a porta 8080 para a internet.

Entre com a senha do `.env`. Em **Contas → Adicionar conta**, selecione **Monitoramento e captura** e informe o cookie `sessionid` de uma sessão sua autorizada. No navegador em que você já está logado no Instagram, ele fica em **Ferramentas do desenvolvedor → Armazenamento (ou Application) → Cookies**. Use o valor do cookie, não a senha do Instagram. Nunca envie esse valor por chat ou pelo Git.

Se o Instagram pedir verificação, conclua-a no serviço antes de renovar a sessão no painel.

## Primeira gravação

1. Use um perfil de teste próprio ou autorizado como alvo.
2. Inicie uma live e acompanhe o estado do monitoramento e o registro de atividade no painel. Deixe-a rodar por mais de um ciclo: no fallback, o intervalo padrão é de cerca de 5 minutos.
3. Encerre a live e espere a finalização. Confira a duração, o áudio e o vídeo no arquivo baixado pelo painel ou em `data/downloads/`.

**Inconclusivo** não significa offline. Indica que o detector não conseguiu confirmar o estado. O método de detecção do Instagram não é oficial; a gravação começa quando o serviço detecta a live e obtém a mídia. Não há garantia de recuperar segmentos anteriores ou obter a mesma resolução exibida no aplicativo.

## Extras opcionais

| Recurso | Configuração |
| --- | --- |
| Telegram | Preencha `TELEGRAM_BOT_TOKEN` e `TELEGRAM_CHAT_ID` no `.env`. |
| Google Drive | Configure um remote do rclone, coloque a configuração em `data/rclone.conf` e ajuste `RCLONE_REMOTE` e `RCLONE_FOLDER`. |
| Cookies do yt-dlp | Se o fallback precisar deles, use um arquivo Netscape em `data/cookies/instagram.txt`. |
| Notificações FBNS | Consulte o bloco FBNS de `.env.example`. O polling funciona sem push. |

Após mudar o `.env`, rode `docker compose up -d` para aplicar os novos valores. Preserve `data/`: é onde ficam gravações, sessões e configurações locais.

## Quando algo não funcionar

| Sintoma | Onde olhar primeiro |
| --- | --- |
| Painel não abre | Confira `docker compose ps` e, se for remoto, o túnel SSH. |
| Conta rejeitada | Resolva o desafio no Instagram e renove a sessão no painel. Não force tentativas durante o cooldown. |
| Live detectada, mas sem arquivo | Confira a fila e os logs do worker. O aviso de detecção não confirma que a gravação começou. |
| Arquivo local sem cópia no Drive | Confira o remote do rclone e use a prévia de recuperação. |

```bash
docker compose logs --tail=80 dashboard poller celery-worker
docker compose exec poller python -m live_archive.main --check
docker compose exec poller python -m live_archive.doctor
docker compose exec celery-worker python -m live_archive.recovery --dry-run
```

Para parar a stack sem apagar as gravações, use `docker compose stop`. Não use `docker compose down -v` para atualizar; essa opção remove volumes, inclusive o da fila.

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

O teste sintético não usa contas reais nem valida Instagram, push ou Drive. Veja [as referências técnicas](UPSTREAMS.md) e o [checklist de lançamento](RELEASE_CHECKLIST.md).

## Licença

O código do Live Archive é distribuído sob a [licença MIT](LICENSE). As dependências mantêm suas próprias licenças. Esta licença não se aplica às gravações.
