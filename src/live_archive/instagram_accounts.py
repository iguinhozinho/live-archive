from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from live_archive.config import (
    BASE_DIR,
    INSTAGRAM_ACCOUNTS_FILE,
    SESSION_FILE,
    YTDLP_COOKIES_FILE,
    is_placeholder_value,
    resolve_runtime_path,
)


@dataclass(frozen=True)
class InstagramAccount:
    """Conta Instagram usada no rodizio de verificacao de live."""

    label: str
    username: str = ""
    password: str = ""
    session_id: str = ""
    session_file: Path = Path()
    cookies_file: Path | None = None
    proxy: str = ""
    enabled: bool = True
    private_api_enabled: bool = True
    role: str = "capture"

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> InstagramAccount:
        label = str(raw.get("label", "")).strip()
        if not label:
            raise ValueError("Cada conta precisa de um 'label' unico.")

        session_file = raw.get("session_file")
        if session_file:
            path = resolve_runtime_path(str(session_file))
            if not path.is_absolute():
                path = (BASE_DIR / path).resolve()
        else:
            path = resolve_runtime_path(f"/data/sessions/{label}.json")

        cookies_raw = raw.get("cookies_file")
        cookies_path: Path | None
        if cookies_raw:
            cookies_path = resolve_runtime_path(str(cookies_raw))
            if not cookies_path.is_absolute():
                cookies_path = (BASE_DIR / cookies_path).resolve()
        else:
            cookies_path = None

        username = str(raw.get("username", "")).strip()
        if is_placeholder_value(username):
            username = ""

        password = str(raw.get("password", "")).strip()
        if is_placeholder_value(password):
            password = ""

        session_id = str(raw.get("session_id", "")).strip()
        if is_placeholder_value(session_id):
            session_id = ""

        proxy = str(raw.get("proxy", "")).strip()
        if is_placeholder_value(proxy):
            proxy = ""

        role = str(raw.get("role", "capture")).strip().lower()
        if role not in {"capture", "notification_only"}:
            role = "capture"

        return cls(
            label=label,
            username=username,
            password=password,
            session_id=session_id,
            session_file=path,
            cookies_file=cookies_path,
            proxy=proxy,
            enabled=bool(raw.get("enabled", True)),
            private_api_enabled=bool(raw.get("private_api_enabled", False)),
            role=role,
        )

    def has_session_auth(self) -> bool:
        return bool(self.session_id and not is_placeholder_value(self.session_id))

    def has_password_auth(self) -> bool:
        return bool(
            self.username
            and self.password
            and not is_placeholder_value(self.username)
            and not is_placeholder_value(self.password)
        )

    def is_usable(self) -> bool:
        """Verifica se a conta possui ao menos um metodo viavel de autenticacao."""
        if not self.enabled:
            return False
        if self.session_file and self.session_file.exists() and self.session_file.stat().st_size > 0:
            return True
        if self.has_session_auth():
            return True
        if self.has_password_auth():
            return True
        return False

    def is_capture_account(self) -> bool:
        """Indica se a conta pode ser usada no rodizio de captura."""
        return self.enabled and self.role != "notification_only"


def load_instagram_accounts() -> list[InstagramAccount]:
    """Carrega JSON autoritativo; usa .env legado somente se JSON nao existir."""
    accounts: list[InstagramAccount] = []

    if INSTAGRAM_ACCOUNTS_FILE.exists():
        try:
            payload = json.loads(INSTAGRAM_ACCOUNTS_FILE.read_text(encoding="utf-8"))
            rows = payload.get("accounts", payload) if isinstance(payload, dict) else payload
            if not isinstance(rows, list):
                raise ValueError("Formato invalido: esperado lista 'accounts'.")

            for row in rows:
                if not isinstance(row, dict):
                    continue
                account = InstagramAccount.from_dict(row)
                if account.enabled:
                    accounts.append(account)
        except Exception as exc:
            raise RuntimeError(
                f"Falha ao ler {INSTAGRAM_ACCOUNTS_FILE}: {exc}"
            ) from exc

    if INSTAGRAM_ACCOUNTS_FILE.exists():
        # An existing JSON file is authoritative. Do not revive legacy .env
        # credentials when every configured account has been disabled.
        return accounts

    username = (
        os.getenv("INSTAGRAM_USERNAME", "").strip()
        or os.getenv("IG_USERNAME", "").strip()
    )
    if is_placeholder_value(username):
        username = ""

    password = (
        os.getenv("INSTAGRAM_PASSWORD", "").strip()
        or os.getenv("IG_PASSWORD", "").strip()
    )
    if is_placeholder_value(password):
        password = ""

    session_id = (
        os.getenv("INSTAGRAM_SESSION_ID", "").strip()
        or os.getenv("IG_SESSION_ID", "").strip()
    )
    if is_placeholder_value(session_id):
        session_id = ""

    proxy = (
        os.getenv("INSTAGRAM_PROXY", "").strip()
        or os.getenv("IG_PROXY", "").strip()
    )
    if is_placeholder_value(proxy):
        proxy = ""

    if username or password or session_id or SESSION_FILE.exists():
        env_account = InstagramAccount(
            label="env",
            username=username or ("env_session" if (session_id or SESSION_FILE.exists()) else ""),
            password=password,
            session_id=session_id,
            session_file=SESSION_FILE,
            cookies_file=YTDLP_COOKIES_FILE,
            proxy=proxy,
            enabled=True,
            private_api_enabled=False,
        )
        if env_account.is_usable():
            accounts.append(env_account)

    return accounts
