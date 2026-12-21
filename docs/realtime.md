# Piloto de eventos

Use o Compose isolado, com PILOT_TARGET e PILOT_DASHBOARD_PASSWORD no .env.
A conta notification_only precisa participar do canal. A conta capture usa outra sessão.
Em data-fbns-pilot, use config/instagram_accounts.json, sessions/, rclone.conf
e cookies/instagram.txt. Telegram: TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID no .env,
repassados ao worker e ao detector periódico quando habilitado. O diagnóstico verifica presença, não autorização.

~~~sh
dc() { sudo docker compose -f compose.fbns-pilot.yml "$@"; }
dc build realtime-observer
dc run --rm --no-deps realtime-observer python -m live_archive.fbns_listener.observer --check
dc run --rm --no-deps worker python -m live_archive.fbns_listener.pilot diagnose
~~~

O comando `--check` valida somente as opções locais. Use um usuário em minúsculas,
sem @, em `PILOT_TARGET`. Deixe `REALTIME_THREAD` vazio e `REALTIME_FORWARD_LIVE=false`
até identificar o canal. Somente após autorizar acesso ao Instagram:

~~~sh
dc up -d realtime-observer
dc logs -f realtime-observer
~~~

Compare thread_tag com publicações conhecidas do canal, não apenas com uma DM.
Ctrl+C encerra os logs, não o serviço. Salve o identificador em `REALTIME_THREAD`
no seu `.env` privado e aplique a configuração:

~~~sh
dc up -d realtime-observer
~~~

Procure authorized=true e target=true no compartilhamento real. MQTT e resposta
Iris não comprovam entrega. Por padrão, o observador não chama o gravador. Cada início faz
uma sincronização; não reinicie repetidamente. Sem evento, não há polling de reserva.

## FBNS independente

O registro pode alterar o canal principal de push. Só com autorização específica,
identidade persistente, listener parado e nenhum registro prévio:

~~~sh
dc run --rm --no-deps fbns-listener python -m live_archive.fbns_listener.pilot provision
~~~

Se falhar, não apague o estado nem repita. Consulte o diagnóstico no worker.
awaiting_delivery ainda exige um push legítimo. delivered não prova captura.
O listener usa o volume IPC para reenvio local; não remova volumes com eventos pendentes.

## Encaminhamento experimental

No painel do piloto, abra **Contas → Direct**. Quando chegar um link de live
do perfil alvo, compare o horário e o código com uma publicação conhecida.
Uma mensagem privada também pode conter esse link. Se não puder confirmar a
origem, mantenha o modo de observação. O aviso fica disponível por até 24 h
enquanto o observador estiver conectado. Confirmar não grava eventos passados.

O painel salva a seleção em `/data/config/direct.json`, com prioridade sobre
o ambiente. O observador consulta esse arquivo local a cada evento, sem novo
login. Para interromper, use **Desativar encaminhamento**. Uma troca de
perfil invalida a seleção. Iniciar o serviço experimental ainda exige Compose.

### Alternativa pelo ambiente (sem seleção salva)

Antes de sair do modo observação, confirme o identificador do canal por um evento
real. Somente depois, defina `REALTIME_FORWARD_LIVE=true` e execute
`dc up -d realtime-observer`. Para voltar à observação, use `false` e reaplique.
Ao trocar de perfil ou canal, desative o encaminhamento primeiro. Apenas itens novos de até
120 segundos com link do perfil alvo e ID explícito da transmissão entram na fila.
O serviço experimental não reinicia automaticamente.

## Importação local de perfil existente

Somente com um JSON de configurações do instagrapi da mesma conta de avisos,
com identidade de dispositivo e autorização salvas. Não use cookies.txt ou HAR.
Pare os listeners e evite editar contas durante a importação. A opção --activate
seleciona um novo arquivo sem sobrescrever o anterior. Não faz login nem registra push.

~~~sh
dc stop fbns-listener realtime-observer
dc run --rm -T --no-deps worker python -m live_archive.fbns_listener.import_session --activate < "$HOME/notification-settings.json"
dc run --rm -T --no-deps worker python -m live_archive.fbns_listener.pilot diagnose
~~~

O arquivo deve ficar fora do repositório, com permissão 0600. Não execute
o provisionamento só porque a importação passou: a sessão não foi testada na rede.

## Verificação protegida (opcional)

Para um único alvo, defina PILOT_TARGET_ID com o ID numérico do perfil,
PILOT_PUSH_ONLY=false e COMPOSE_PROFILES=protected no .env do piloto.
Use docker compose -f compose.fbns-pilot.yml up -d --build.
Apenas uma conta capture habilitada consulta o Story Feed, com intervalo mínimo
de dez minutos e pausa durante a gravação. Não há troca de conta. Falhas inconclusivas pausam por 30 min;
rejeições exigem revisão. O perfil experimental do Direct permanece desligado.
Ao trocar de alvo, atualize também o ID. Para desligar, pare protected-poller
antes de remover o perfil e restaure PILOT_PUSH_ONLY=true.
