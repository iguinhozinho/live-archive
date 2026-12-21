# Live Archive

[Português](README.md) · English

Record Instagram Live streams on your own server and manage recordings from a web dashboard.

## Quick start

On a Linux server with Git and Docker Compose:

```bash
git clone https://github.com/iguinhozinho/live-archive.git
cd live-archive
cp .env.example .env
nano .env
```

Set a unique dashboard password in `.env` (Compose refuses to start if it is
empty), along with the profiles you want to monitor:

```dotenv
DASHBOARD_ADMIN_PASSWORD=
TARGETS=profile_to_monitor
```

For multiple profiles, use a comma-separated list without `@`. Then start the services:

```bash
mkdir -p data/{config,cookies,downloads,logs,sessions}
sudo chown -R 1000:1000 data
docker compose up -d --build
docker compose ps
```

Open [127.0.0.1:8080](http://127.0.0.1:8080). If the server is remote, run `ssh -N -L 8080:127.0.0.1:8080 user@server` on your computer first. Keep the dashboard port private.

Sign in with `DASHBOARD_ADMIN_PASSWORD`. In the dashboard, go to **Contas → Adicionar conta** (Accounts → Add account), choose **Monitoramento e captura** (Monitoring and capture), and enter the `sessionid` cookie from your Instagram session. Find it in your browser's developer tools under **Storage** or **Application → Cookies**. Do not commit the cookie.

### Optional remote access with Cloudflare

A Tunnel can expose the dashboard without opening an inbound VPS port, but
create a Cloudflare Access application and an allow policy restricted to your
identity before publishing its hostname. Verify unauthenticated requests are
denied. If `cloudflared` runs directly on the VPS, set its origin to
`http://127.0.0.1:8080` and keep `DASHBOARD_HOST_BIND=127.0.0.1`. Do not publish
the `ttyd` terminal.

Without a domain configured in Cloudflare, keep using the SSH tunnel above.
Cloudflare Tunnel protects inbound dashboard access; it does not change the
poller's outbound IP or improve Instagram authentication/account health.
If `cloudflared` is already serving another app on the VPS, inspect its current
routes first; do not replace that tunnel's configuration.

## First recording

1. Start a test stream on a profile listed in `TARGETS`.
2. Watch the dashboard for detection. Without push notifications, the default polling interval is five minutes.
3. End the stream and wait for processing. Download the recording from the dashboard or find it in `data/downloads/`.

Detection uses an unofficial integration. Recordings depend on the segments and resolutions Instagram makes available when capture starts.

## Integrations

| Integration | Setup |
| --- | --- |
| Telegram | Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env`. |
| Google Drive | Put your rclone configuration in `data/rclone.conf` and set `RCLONE_REMOTE` and `RCLONE_FOLDER`. |
| yt-dlp cookies | If needed for fallback capture, put a Netscape-format cookie file in `data/cookies/instagram.txt`. |
| FBNS push | See the FBNS section in `.env.example`. Polling does not require push notifications. |

After editing `.env`, run `docker compose up -d`.

## Isolated FBNS pilot

Use `compose.fbns-pilot.yml` as a separate installation. It has its own Redis
queue, session directory, downloads, logs, IPC socket, and dashboard. Do not
reuse the main installation's account session or data. Add exactly one
`capture` account and one `notification_only` account with its already-provisioned FBNS registration to
`data-fbns-pilot/config/instagram_accounts.json` and
`data-fbns-pilot/config/instagrapi_fbns_state.json` before starting it.

By default, the pilot makes no Instagram polling requests. Only the optional
`protected` Compose profile enables periodic checks. After a matching
push, the capture account resolves the manifest on demand. If the event has no
broadcast ID, this may require up to three authenticated calls: resolve the profile
ID, read the story feed, and, if needed, fetch live information. It uses one
account, without rotation, polling, or API retries. If FBNS drops, there is no
polling fallback. Keep the pilot separate until notifications and recording
both work end to end.

**Does your target share live links in a broadcast channel?** The experimental
Direct observer does not need FBNS registration. Set `PILOT_TARGET` to one
lowercase username without @. Start with `REALTIME_FORWARD_LIVE=false`:

```sh
docker compose -f compose.fbns-pilot.yml run --rm --no-deps realtime-observer python -m live_archive.fbns_listener.observer --check
docker compose -f compose.fbns-pilot.yml up -d realtime-observer
docker compose -f compose.fbns-pilot.yml logs -f realtime-observer
```

The check only validates local options. Confirm the `thread_tag` against known
channel posts, then put it in `REALTIME_THREAD` in your private `.env`. Only
after verifying a real match should you enable `REALTIME_FORWARD_LIVE=true`
and repeat the up command. This requires a fresh live link with a broadcast
ID. No shared link means no detection via Direct. Never commit session files.

The pilot dashboard binds to `127.0.0.1:18080`. To access it remotely, open a
local SSH tunnel with `ssh -N -L 18080:127.0.0.1:18080 user@server`; do not
expose the dashboard port to the internet.

```bash
export PILOT_TARGET=profile_to_test
export PILOT_DASHBOARD_PASSWORD='use-a-unique-password'
mkdir -p data-fbns-pilot/{config,sessions,downloads,logs}
sudo chown -R 1000:1000 data-fbns-pilot
docker compose -f compose.fbns-pilot.yml up -d --build
docker compose -f compose.fbns-pilot.yml logs -f fbns-listener ipc-server worker
```

Confirm an actual notification and recording before changing the main detector.
Stop the pilot with `docker compose -f compose.fbns-pilot.yml down`.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Dashboard unavailable | Check `docker compose ps` and the SSH tunnel if you use one. |
| Inconclusive detection | Check the reason in the dashboard and the poller logs. It does not mean the profile is offline. |
| Session rejected | Complete any Instagram challenge before renewing the session in the dashboard. Respect cooldowns. |
| Stream detected but no recording | Check the `celery-worker` logs. |
| Local recording not in Drive | Check the rclone remote and preview pending uploads. |

```bash
docker compose logs --tail=80 dashboard poller celery-worker
docker compose exec poller python -m live_archive.main --check
docker compose exec poller python -m live_archive.doctor
docker compose exec celery-worker python -m live_archive.recovery --dry-run
```

Use `docker compose stop` to stop the services. Keep `data/` and avoid `docker compose down -v` during updates: it removes volumes, including the queue.

## Development

The backend is in `src/live_archive/`, the interface in `frontend/`, and the tests in `tests/`. Match the containers with Python 3.11 and Node.js 24. The local capture drill requires FFmpeg and ffprobe.

```bash
python -m pip install --require-hashes -r requirements.txt
python -m pip install --no-deps -e .
python -m unittest discover -q
python -m live_archive.capture_drill --duration 6
npm --prefix frontend ci
npm --prefix frontend test
npm --prefix frontend run build
```

The synthetic drill does not use real accounts or test Instagram, push notifications, or Drive. See the [technical references](docs/upstreams.md) (Portuguese).

## License

[MIT](LICENSE).
