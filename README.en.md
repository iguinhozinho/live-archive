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

Set a dashboard password and the profiles you want to monitor:

```dotenv
DASHBOARD_ADMIN_PASSWORD=REPLACE_WITH_A_STRONG_PASSWORD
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
