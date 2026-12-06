from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from live_archive.config import (
    EXTERNAL_LIVE_SIGNALS_ENABLED,
    EXTERNAL_LIVE_SIGNALS_FILE,
    EXTERNAL_LIVE_SIGNALS_TIMEOUT_SECONDS,
)
from live_archive.logger import get_logger

log = get_logger("external_signals")

DEFAULT_LIVE_PATHS = [
    "is_live",
    "live",
    "isLive",
    "user.is_live",
    "user.live",
    "data.is_live",
    "data.live",
    "profile.is_live",
    "profile.live",
    "broadcast_status",
    "data.broadcast_status",
    "user.broadcast_status",
]

DEFAULT_IDENTIFIER_PATHS = [
    "dash_playback_url",
    "dash_abr_playback_url",
    "dash_manifest_url",
    "live_identifier",
    "broadcast_id",
    "live_broadcast_id",
    "story_identifier",
    "data.dash_playback_url",
    "data.dash_abr_playback_url",
    "data.live_identifier",
    "data.broadcast_id",
    "user.live_broadcast_id",
]

DEFAULT_POSITIVE_VALUES = {
    True,
    1,
    "1",
    "true",
    "yes",
    "on",
    "live",
    "active",
    "started",
    "broadcasting",
}


@dataclass(frozen=True)
class ExternalLiveSignal:
    provider: str
    target: str
    is_live: bool
    identifier: str | None = None
    evidence_path: str | None = None
    evidence_value: Any = None


@dataclass(frozen=True)
class ExternalSignalProviderCheck:
    provider: str
    ok: bool
    status: str
    is_live: bool = False
    identifier: str | None = None
    evidence_path: str | None = None
    evidence_value: Any = None
    error: str | None = None


def _expand_value(value: Any, username: str) -> Any:
    if isinstance(value, str):
        return os.path.expandvars(value).replace("{username}", username)
    if isinstance(value, dict):
        return {key: _expand_value(item, username) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_value(item, username) for item in value]
    return value


def _load_signal_config(path: Path | None = None) -> list[dict[str, Any]]:
    config_path = path or EXTERNAL_LIVE_SIGNALS_FILE
    if not config_path.exists():
        return []

    payload = json.loads(config_path.read_text(encoding="utf-8"))
    if isinstance(payload, list):
        providers = payload
    elif isinstance(payload, dict):
        providers = payload.get("providers", [])
    else:
        raise ValueError("arquivo de sinais externos precisa ser objeto ou lista JSON")

    if not isinstance(providers, list):
        raise ValueError("campo providers precisa ser uma lista")

    return [provider for provider in providers if isinstance(provider, dict)]


def load_external_signal_providers(path: Path | None = None) -> list[dict[str, Any]]:
    return _load_signal_config(path)


def _path_values(payload: Any, path: str) -> list[Any]:
    current = [payload]
    for part in path.split("."):
        if not part:
            continue

        next_values: list[Any] = []
        for item in current:
            if part == "*":
                if isinstance(item, list):
                    next_values.extend(item)
                elif isinstance(item, dict):
                    next_values.extend(item.values())
                continue

            if isinstance(item, dict) and part in item:
                next_values.append(item[part])
                continue

            if isinstance(item, list):
                try:
                    index = int(part)
                except ValueError:
                    continue
                if 0 <= index < len(item):
                    next_values.append(item[index])

        current = next_values
        if not current:
            break

    return current


def _is_positive(value: Any, positive_values: set[Any]) -> bool:
    try:
        if value in positive_values:
            return True
    except TypeError:
        return False
    if isinstance(value, str) and value.strip().lower() in positive_values:
        return True
    return False


def _first_text_value(payload: Any, paths: list[str]) -> str | None:
    for path in paths:
        for value in _path_values(payload, path):
            if value is None:
                continue
            text = str(value).strip()
            if text:
                return text
    return None


def _build_headers(provider: dict[str, Any], username: str) -> dict[str, str]:
    headers = {
        "User-Agent": "live-archive/1.0",
        "Accept": "application/json",
    }
    configured = _expand_value(provider.get("headers") or {}, username)
    if isinstance(configured, dict):
        for key, value in configured.items():
            if key and value is not None:
                headers[str(key)] = str(value)
    return headers


def _fetch_provider_payload(provider: dict[str, Any], username: str) -> Any:
    url = str(_expand_value(provider.get("url", ""), username)).strip()
    if not url:
        raise ValueError("provider sem url")

    method = str(provider.get("method", "GET")).strip().upper() or "GET"
    headers = _build_headers(provider, username)
    body = provider.get("body")
    data = None
    if body is not None:
        expanded_body = _expand_value(body, username)
        if isinstance(expanded_body, (dict, list)):
            data = json.dumps(expanded_body).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        else:
            data = str(expanded_body).encode("utf-8")

    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=EXTERNAL_LIVE_SIGNALS_TIMEOUT_SECONDS) as response:
        raw = response.read(2_000_000)

    if not raw:
        return {}
    return json.loads(raw.decode("utf-8"))


def _evaluate_provider(provider: dict[str, Any], username: str) -> ExternalLiveSignal | None:
    name = str(provider.get("name") or provider.get("url") or "external").strip()
    if provider.get("enabled", True) is False:
        return None

    payload = _fetch_provider_payload(provider, username)
    live_paths = provider.get("live_paths") or DEFAULT_LIVE_PATHS
    identifier_paths = provider.get("identifier_paths") or DEFAULT_IDENTIFIER_PATHS
    positive_values_raw = provider.get("positive_values") or list(DEFAULT_POSITIVE_VALUES)
    positive_values = {
        value.strip().lower() if isinstance(value, str) else value
        for value in positive_values_raw
    }

    for path in live_paths:
        for value in _path_values(payload, str(path)):
            if _is_positive(value, positive_values):
                identifier = _first_text_value(payload, [str(p) for p in identifier_paths])
                if provider.get("require_identifier") and not identifier:
                    log.warning(
                        "Provider externo '%s' sinalizou live para @%s, mas nao retornou identificador de captura; ignorando.",
                        name,
                        username,
                    )
                    return None
                if provider.get("require_instagram_manifest") and not _is_instagram_manifest_url(identifier):
                    log.warning(
                        "Provider externo '%s' sinalizou live para @%s, mas nao retornou manifesto HTTPS da CDN do Instagram; ignorando.",
                        name,
                        username,
                    )
                    return None
                return ExternalLiveSignal(
                    provider=name,
                    target=username,
                    is_live=True,
                    identifier=identifier,
                    evidence_path=str(path),
                    evidence_value=value,
                )

    return None


def _is_instagram_manifest_url(value: str | None) -> bool:
    """Accept only HTTPS manifests hosted on Instagram's video CDN."""
    if not value:
        return False
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.path.lower().endswith(".mpd")
        and parsed.username is None
        and parsed.password is None
        and port in (None, 443)
        and (host == "cdninstagram.com" or host.endswith(".cdninstagram.com"))
    )


def find_external_live_signal(username: str) -> ExternalLiveSignal | None:
    """Consulta provedores externos opcionais e retorna apenas sinais positivos de live."""
    if not EXTERNAL_LIVE_SIGNALS_ENABLED:
        return None

    try:
        providers = _load_signal_config()
    except Exception as exc:
        log.warning("Sinais externos habilitados, mas configuracao invalida: %s", exc)
        return None

    if not providers:
        log.warning("Sinais externos habilitados, mas nenhum provider configurado em %s", EXTERNAL_LIVE_SIGNALS_FILE)
        return None

    for provider in providers:
        name = str(provider.get("name") or provider.get("url") or "external").strip()
        try:
            signal = _evaluate_provider(provider, username)
        except (urllib.error.URLError, TimeoutError) as exc:
            log.warning("Provider externo '%s' falhou/timeout para @%s: %s", name, username, exc)
            continue
        except Exception as exc:
            log.warning("Provider externo '%s' retornou resposta inutil para @%s: %s", name, username, exc)
            continue

        if signal and signal.is_live:
            log.warning(
                "Provider externo '%s' indicou LIVE ON para @%s (evidencia: %s=%s)",
                signal.provider,
                username,
                signal.evidence_path,
                signal.evidence_value,
            )
            return signal

    return None


def check_external_signal_providers(username: str) -> list[ExternalSignalProviderCheck]:
    """Testa providers externos para diagnostico; offline nao e falha."""
    providers = _load_signal_config()
    checks: list[ExternalSignalProviderCheck] = []

    for provider in providers:
        name = str(provider.get("name") or provider.get("url") or "external").strip()
        if provider.get("enabled", True) is False:
            checks.append(ExternalSignalProviderCheck(provider=name, ok=True, status="disabled"))
            continue

        try:
            signal = _evaluate_provider(provider, username)
        except (urllib.error.URLError, TimeoutError) as exc:
            checks.append(
                ExternalSignalProviderCheck(
                    provider=name,
                    ok=False,
                    status="network_error",
                    error=str(exc),
                )
            )
            continue
        except Exception as exc:
            checks.append(
                ExternalSignalProviderCheck(
                    provider=name,
                    ok=False,
                    status="invalid_response",
                    error=str(exc),
                )
            )
            continue

        if signal and signal.is_live:
            checks.append(
                ExternalSignalProviderCheck(
                    provider=name,
                    ok=True,
                    status="live",
                    is_live=True,
                    identifier=signal.identifier,
                    evidence_path=signal.evidence_path,
                    evidence_value=signal.evidence_value,
                )
            )
        else:
            checks.append(ExternalSignalProviderCheck(provider=name, ok=True, status="reachable_no_live"))

    return checks
