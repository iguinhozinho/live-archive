from __future__ import annotations

import argparse
import time
from datetime import datetime

from live_archive.monitor import is_user_live


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Testa se o monitor consegue enxergar uma live especifica sem iniciar download."
    )
    parser.add_argument("username", help="Usuario do Instagram que esta fazendo a live, sem @")
    parser.add_argument("--interval", type=int, default=15, help="Intervalo entre tentativas em segundos")
    parser.add_argument("--duration", type=int, default=300, help="Duracao total do teste em segundos")
    args = parser.parse_args()

    username = args.username.strip().lstrip("@")
    interval = max(5, args.interval)
    deadline = time.time() + max(interval, args.duration)
    attempt = 1

    print(f"Probe iniciado para @{username}. interval={interval}s duration={args.duration}s")
    while time.time() <= deadline:
        started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            is_live, identifier = is_user_live(username)
        except Exception as exc:
            print(f"[{started_at}] tentativa {attempt}: ERRO {exc}")
        else:
            print(f"[{started_at}] tentativa {attempt}: is_live={is_live} identifier={identifier}")
            if is_live:
                print("LIVE DETECTADA PELO POLLING.")
                return 0

        attempt += 1
        if time.time() < deadline:
            time.sleep(interval)

    print("LIVE NAO DETECTADA dentro da janela do probe.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
