from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from live_archive.config import (
    AUTH_CHALLENGE_EGRESS_COOLDOWN_HOURS,
    AUTH_REJECTION_EGRESS_COOLDOWN_MINUTES,
    INSTAGRAM_ACCOUNTS_FILE,
    LOG_DIR,
    RATE_LIMIT_COOLDOWN_MINUTES,
)
from live_archive.account_identity import account_state_aliases, account_state_key
from live_archive.instagram_accounts import InstagramAccount, load_instagram_accounts
from live_archive.logger import get_logger
from live_archive.operational_state import state_lock

log = get_logger("account_pool")

STATE_FILE = (LOG_DIR / "account_pool_state.json").resolve()


class AccountPool:
    """Rodizio que separa rate limit temporario de autenticacao rejeitada."""

    def __init__(self, accounts: list[InstagramAccount]) -> None:
        capture_accounts = [account for account in accounts if account.is_capture_account()]
        usable = [account for account in capture_accounts if account.is_usable()]
        active_accounts = usable if usable else capture_accounts
        if not active_accounts:
            log.warning("Nenhuma conta Instagram de captura habilitada; polling ficara indisponivel ate reativacao manual.")
        self.accounts = active_accounts
        self._state = self._load_state()

    def _load_state(self) -> dict:
        default = {"cursor": 0, "cooldowns": {}, "egress_cooldowns": {}, "disabled": {}, "last_checks": {}}
        if not STATE_FILE.exists():
            return default

        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return default
            data.setdefault("cursor", 0)
            data.setdefault("cooldowns", {})
            if not isinstance(data.get("egress_cooldowns"), dict):
                data["egress_cooldowns"] = {}
            data.setdefault("disabled", {})
            data.setdefault("last_checks", {})
            changed = False
            for account in self.accounts:
                canonical = account_state_key(account.label, account.username)
                aliases = account_state_aliases(account.label, account.username)
                for section in ("disabled", "cooldowns", "last_checks"):
                    values = data.get(section)
                    if not isinstance(values, dict):
                        data[section] = {}
                        values = data[section]
                    matching = [
                        (key, value)
                        for key, value in values.items()
                        if key == canonical or str(key).casefold() in aliases
                    ]
                    if not matching:
                        continue
                    selected = self._merge_state_entries(section, matching)
                    if section == "disabled" and isinstance(selected, dict):
                        selected = dict(selected)
                        selected.setdefault("username", account.username)
                    if values.get(canonical) != selected or any(key != canonical for key, _ in matching):
                        values[canonical] = selected
                        for key, _ in matching:
                            if key != canonical:
                                values.pop(key, None)
                        changed = True
            changed = self._apply_recent_challenge_hold(data) or changed
            if changed:
                self._state = data
                self._save_state()
            return data
        except Exception:
            return default

    @staticmethod
    def _merge_state_entries(section: str, entries: list[tuple[str, object]]) -> object:
        values = [value for _, value in entries]
        if section == "disabled":
            # A challenge is the strongest state and must survive label edits,
            # case changes, and stale successful checks.
            challenges = [
                value for value in values
                if isinstance(value, dict) and value.get("reason") == "challenge"
            ]
            if challenges:
                return max(challenges, key=lambda value: str(value.get("updated_at", "")))
            return max(
                values,
                key=lambda value: str(value.get("updated_at", "")) if isinstance(value, dict) else "",
            )
        if section == "cooldowns":
            return max((str(value) for value in values), default="")
        return max(
            values,
            key=lambda value: str(value.get("checked_at", "")) if isinstance(value, dict) else "",
        )

    @staticmethod
    def _apply_recent_challenge_hold(data: dict) -> bool:
        """Apply a shared-IP pause after any recent account challenge."""
        until_candidates = []
        hold = max(1, AUTH_CHALLENGE_EGRESS_COOLDOWN_HOURS)
        for entry in (data.get("disabled") or {}).values():
            if not isinstance(entry, dict) or entry.get("reason") != "challenge":
                continue
            try:
                updated = datetime.fromisoformat(str(entry.get("updated_at", "")))
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                until_candidates.append(updated + timedelta(hours=hold))
            except (TypeError, ValueError):
                continue
        now = datetime.now(timezone.utc)
        active_until = [until for until in until_candidates if until > now]
        if not active_until:
            return False
        until = max(active_until)
        egress = data.setdefault("egress_cooldowns", {})
        current_raw = egress.get("instagram")
        try:
            current = datetime.fromisoformat(str(current_raw)) if current_raw else None
            if current and current.tzinfo is None:
                current = current.replace(tzinfo=timezone.utc)
        except ValueError:
            current = None
        if current and current >= until:
            return False
        egress["instagram"] = until.isoformat()
        return True

    @staticmethod
    def _key(account: InstagramAccount) -> str:
        return account_state_key(account.label, account.username)

    def _save_state(self) -> None:
        with state_lock():
            try:
                persisted = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                persisted = {}
            persisted_egress = (persisted.get("egress_cooldowns") or {}).get("instagram")
            current_egress = self._state.setdefault("egress_cooldowns", {}).get("instagram")
            if persisted_egress and (
                not current_egress or str(persisted_egress) > str(current_egress)
            ):
                self._state["egress_cooldowns"]["instagram"] = persisted_egress

            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=".account_pool_state.", dir=STATE_FILE.parent
            )
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump(self._state, handle, ensure_ascii=False, indent=2)
                    handle.write("\n")
                Path(temporary_name).replace(STATE_FILE)
            finally:
                Path(temporary_name).unlink(missing_ok=True)

    @staticmethod
    def _credential_revision(account: InstagramAccount) -> str:
        """Identifica somente a credencial desta conta, sem gravar segredos."""
        try:
            stat = account.session_file.stat()
            session_state = f"{account.session_file}:{stat.st_mtime_ns}:{stat.st_size}"
        except OSError:
            session_state = f"{account.session_file}:missing"

        digest = hashlib.sha256()
        for value in (account.label, account.username, account.password, account.session_id, account.role):
            digest.update(value.encode("utf-8", errors="ignore"))
            digest.update(b"\\0")
        return f"v2:{session_state}:{digest.hexdigest()}"

    @staticmethod
    def _legacy_session_revision(account: InstagramAccount, legacy: str) -> bool:
        """Migra bloqueios antigos sem reativar contas por edicao global do JSON."""
        first_component = legacy.split("|", 1)[0]
        try:
            stat = account.session_file.stat()
            current = f"{account.session_file}:{stat.st_mtime_ns}:{stat.st_size}"
        except OSError:
            current = f"{account.session_file}:missing"
        return first_component != current

    def _is_disabled(self, account: InstagramAccount, scope: str = "private_api") -> bool:
        key = self._key(account)
        disabled = self._state.setdefault("disabled", {})
        entry = disabled.get(key)
        if not entry:
            return False

        if not isinstance(entry, dict):
            entry = {"reason": "auth_failed", "credential_revision": ""}
            disabled[key] = entry

        last = self._state.get("last_checks", {}).get(key, {})
        last_reason = str(last.get("reason", "")) if isinstance(last, dict) else ""
        if entry.get("reason") != "challenge" and any(x in last_reason for x in ("challenge", "checkpoint")):
            entry.update(reason="challenge", scope="all")
            self._save_state()

        if entry.get("reason") == "challenge":
            log.warning("Conta '%s' em quarentena por desafio; nao sera usada automaticamente.", account.label)
            return True

        # A falha do cliente privado nao deve desativar o transporte web,
        # que pode continuar autenticado com o mesmo arquivo de sessao.
        disabled_scope = str(entry.get("scope") or "private_api")
        if scope == "web" and disabled_scope == "private_api":
            return False

        log.info(
            "Conta '%s' bloqueada aguardando atualizacao manual da sessao (%s).",
            account.label,
            entry.get("reason", "auth_failed"),
        )
        return True

    def _is_on_cooldown(self, account: InstagramAccount) -> bool:
        if self._is_egress_on_cooldown():
            log.info("Conta '%s' pulada porque o egress do Instagram esta em pausa global.", account.label)
            return True

        key = self._key(account)
        until_raw = self._state.get("cooldowns", {}).get(key)
        if not until_raw:
            return False

        try:
            until = datetime.fromisoformat(until_raw)
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
        except ValueError:
            return False

        now = datetime.now(timezone.utc)
        if now < until:
            remaining = int((until - now).total_seconds() // 60)
            log.info(
                "Conta '%s' em cooldown (%s min restantes).",
                account.label,
                max(remaining, 1),
            )
            return True

        del self._state["cooldowns"][key]
        self._save_state()
        return False

    def mark_cooldown(self, account: InstagramAccount, minutes: int, reason: str) -> None:
        until = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        self._state.setdefault("cooldowns", {})[self._key(account)] = until.isoformat()
        self._save_state()
        log.warning(
            "Conta '%s' em cooldown por %s min (%s).",
            account.label,
            minutes,
            reason,
        )

    def mark_rate_limited(self, account: InstagramAccount) -> None:
        cooldown_minutes = max(1, RATE_LIMIT_COOLDOWN_MINUTES)
        until = datetime.now(timezone.utc) + timedelta(minutes=cooldown_minutes)
        self._state.setdefault("cooldowns", {})[self._key(account)] = until.isoformat()
        self._extend_egress_cooldown(until)
        self._save_state()
        log.warning(
            "Conta '%s' e egress Instagram em pausa por %s min (429). Nenhuma outra conta sera tentada nesse egress.",
            account.label,
            cooldown_minutes,
        )

    def _extend_egress_cooldown(self, until: datetime) -> None:
        egress = self._state.setdefault("egress_cooldowns", {})
        current_raw = egress.get("instagram")
        try:
            current = datetime.fromisoformat(str(current_raw)) if current_raw else None
            if current and current.tzinfo is None:
                current = current.replace(tzinfo=timezone.utc)
        except ValueError:
            current = None
        if current is None or until > current:
            egress["instagram"] = until.isoformat()

    def _is_egress_on_cooldown(self) -> bool:
        cooldowns = self._state.setdefault("egress_cooldowns", {})
        with state_lock(timeout=2.0):
            try:
                persisted = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                persisted_until = (persisted.get("egress_cooldowns") or {}).get("instagram")
            except (OSError, json.JSONDecodeError, AttributeError):
                persisted_until = None
        local_until = cooldowns.get("instagram")
        if persisted_until and (not local_until or str(persisted_until) > str(local_until)):
            cooldowns["instagram"] = persisted_until
        until_raw = cooldowns.get("instagram")
        if not until_raw:
            return False
        try:
            until = datetime.fromisoformat(str(until_raw))
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
        except ValueError:
            cooldowns.pop("instagram", None)
            self._save_state()
            return False
        if datetime.now(timezone.utc) < until:
            remaining = max(1, int((until - datetime.now(timezone.utc)).total_seconds() // 60))
            log.warning("Egress do Instagram em cooldown global (%s min restantes).", remaining)
            return True
        cooldowns.pop("instagram", None)
        return False

    def mark_auth_failed(self, account: InstagramAccount, scope: str = "all", reason: str = "auth_failed") -> None:
        """Quarantines the account and pauses shared VPS egress for all accounts."""
        key = self._key(account)
        self._state.setdefault("cooldowns", {}).pop(key, None)
        now = datetime.now(timezone.utc)
        if reason == "challenge":
            egress_until = now + timedelta(hours=max(1, AUTH_CHALLENGE_EGRESS_COOLDOWN_HOURS))
            hold_description = f"{max(1, AUTH_CHALLENGE_EGRESS_COOLDOWN_HOURS)}h apos challenge"
        else:
            egress_until = now + timedelta(minutes=max(1, AUTH_REJECTION_EGRESS_COOLDOWN_MINUTES))
            hold_description = f"{max(1, AUTH_REJECTION_EGRESS_COOLDOWN_MINUTES)} min apos rejeicao de autenticacao"
        self._extend_egress_cooldown(egress_until)
        self._state.setdefault("disabled", {})[key] = {
            "reason": reason,
            "scope": scope,
            "username": account.username,
            "credential_revision": self._credential_revision(account),
            "updated_at": now.isoformat(),
        }
        self._save_state()
        log.warning(
            "Conta '%s' em quarentena (%s); egress compartilhado pausado por %s.",
            account.label,
            reason,
            hold_description,
        )

    def record_check(self, account: InstagramAccount, status: str, reason: str = "") -> None:
        """Persiste o ultimo resultado para o painel sem guardar resposta do Instagram."""
        self._state.setdefault("last_checks", {})[self._key(account)] = {
            "status": status,
            "reason": reason[:240],
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
        self._save_state()

    def advance_cursor(self) -> None:
        if not self.accounts:
            return
        self._state["cursor"] = (int(self._state.get("cursor", 0)) + 1) % len(self.accounts)
        self._save_state()

    def iter_accounts_for_check(self) -> Iterator[InstagramAccount]:
        """Gera uma conta disponivel por rodada, pulando bloqueios e cooldowns."""
        if self._is_egress_on_cooldown():
            return
        total = len(self.accounts)
        if not total:
            return
        start = int(self._state.get("cursor", 0)) % total
        tried = 0

        while tried < total:
            index = (start + tried) % total
            account = self.accounts[index]
            tried += 1

            if not account.private_api_enabled:
                continue
            if self._is_disabled(account) or self._is_on_cooldown(account):
                continue

            self._state["cursor"] = (index + 1) % total
            self._save_state()
            log.info(
                "Rodizio: usando conta '%s' (%d/%d).",
                account.label,
                tried,
                total,
            )
            yield account

    def iter_accounts_for_web_fallback(self) -> Iterator[InstagramAccount]:
        """Percorre contas explicitamente autorizadas a usar a API privada."""
        if self._is_egress_on_cooldown():
            return
        total = len(self.accounts)
        if not total:
            return
        start = int(self._state.get("cursor", 0)) % total
        for offset in range(total):
            index = (start + offset) % total
            account = self.accounts[index]
            # The former "web" fallback called i.instagram.com's private
            # mobile API. Never send a web-only account's cookie to that route.
            if not account.private_api_enabled:
                continue
            # Rejeicao do cookie web exige atualizacao manual. Uma falha
            # exclusiva do cliente privado nao bloqueia esta rota.
            if self._is_disabled(account, scope="web"):
                continue
            if self._is_on_cooldown(account):
                continue
            self._state["cursor"] = (index + 1) % total
            self._save_state()
            log.info("Fallback web: usando conta '%s' (%d/%d).", account.label, offset + 1, total)
            yield account

    def next_account_for_web_fallback(self) -> InstagramAccount | None:
        """Compatibilidade com chamadas antigas que solicitam uma unica conta."""
        return next(self.iter_accounts_for_web_fallback(), None)

    def status_summary(self) -> str:
        lines = []
        egress_paused = self._is_egress_on_cooldown()
        if egress_paused:
            lines.append("Instagram: pausa global de seguranca do egress")
        for account in self.accounts:
            if self._is_disabled(account):
                lines.append(f"{account.label}: bloqueada aguardando nova sessao")
            elif egress_paused:
                until = self._state.get("egress_cooldowns", {}).get("instagram", "?")
                lines.append(f"{account.label}: pausa global ate {until}")
            elif not account.private_api_enabled:
                lines.append(f"{account.label}: API privada desativada; sem polling autenticado")
            elif self._is_on_cooldown(account):
                until = self._state["cooldowns"].get(self._key(account), "?")
                lines.append(f"{account.label}: cooldown ate {until}")
            else:
                lines.append(f"{account.label}: ok")
        return ", ".join(lines) if lines else "nenhuma conta habilitada"


_pool: AccountPool | None = None
_pool_config_revision: str | None = None


def _accounts_config_revision() -> str:
    """Detecta alteracoes feitas pelo dashboard sem registrar credenciais."""
    try:
        return hashlib.sha256(INSTAGRAM_ACCOUNTS_FILE.read_bytes()).hexdigest()
    except OSError:
        return "missing"


def get_account_pool() -> AccountPool:
    global _pool, _pool_config_revision
    revision = _accounts_config_revision()
    if _pool is None or _pool_config_revision != revision:
        _pool = AccountPool(load_instagram_accounts())
        _pool_config_revision = revision
        log.info(
            "Pool Instagram: %d conta(s). %s",
            len(_pool.accounts),
            _pool.status_summary(),
        )
    return _pool
