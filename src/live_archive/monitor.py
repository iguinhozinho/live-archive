from __future__ import annotations

import json
import re
import time
from http.cookiejar import MozillaCookieJar
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Optional, Tuple

import requests
from instagrapi import Client
from instagrapi.exceptions import (
    ChallengeRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
    TwoFactorRequired,
    UserNotFound,
)

from live_archive.account_pool import get_account_pool
from live_archive.account_identity import account_state_key
from live_archive.config import (
    ACCOUNT_CHECK_TIMEOUT_SECONDS,
    ACCOUNT_TIMEOUT_COOLDOWN_MINUTES,
    OFFLINE_CONFIRMATION_ACCOUNTS,
    TARGETS,
)
from live_archive.device_fingerprint import generate_deterministic_fingerprint
from live_archive.instagram_accounts import InstagramAccount, load_instagram_accounts
from live_archive.logger import get_logger
log = get_logger("monitor")

_clients: dict[str, Client] = {}
_client_session_signatures: dict[str, tuple[str, int, int] | None] = {}
# Cache de user_id para evitar chamadas repetidas a API do Instagram.
# O user_id de um perfil NUNCA muda, entao cache em memoria e seguro.
_user_id_cache: dict[str, str] = {}
_known_target_user_ids: dict[str, str] = {}


def _notify_authentication_failed_once(account: InstagramAccount, message: str) -> None:
    """Persistently deduplicate account-auth alerts across rounds and restarts."""
    from live_archive.notifier import notify_authentication_failed_once

    notify_authentication_failed_once(
        account_state_key(account.label, getattr(account, "username", "")),
        message,
    )


def _clear_account_auth_alert(account: InstagramAccount) -> None:
    """Re-arm the auth alert only after a successful, trustworthy account check."""
    from live_archive.notifier import clear_authentication_alert

    clear_authentication_alert(account_state_key(account.label, getattr(account, "username", "")))


class AccountCheckTimeout(TimeoutError):
    pass


class LiveCheckInconclusive(RuntimeError):
    """A API nao confirmou offline; a rodada deve permanecer inconclusiva."""


class WebCheckFailed(RuntimeError):
    """Motivo sanitizado da falha web, sem corpo, cookies ou URLs."""


def _is_web_auth_failure(reason: str) -> bool:
    """Identifica rejeicoes persistentes que exigem renovar a sessao."""
    return any(
        marker in reason
        for marker in (
            "login_required",
            "challenge_required",
            "checkpoint_required",
            "feedback_required",
            "web_http_401",
            "web_http_403",
            "web_too_many_redirects",
        )
    )


def _http_status_code(exc: Exception) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _is_rate_limit_error(exc: Exception) -> bool:
    """Detect HTTP 429 even when Instagram's error body is generic."""
    if isinstance(exc, PleaseWaitFewMinutes) or _http_status_code(exc) == 429:
        return True
    message = str(exc).lower()
    return bool(re.search(r"(?<!\d)429(?!\d)", message)) or any(marker in message for marker in (
        "rate_limit", "rate limit", "please_wait", "too many requests",
    ))


def _is_auth_rejection_error(exc: Exception) -> bool:
    """Detect rejected credentials/challenges without conflating HTTP 429."""
    if isinstance(exc, (LoginRequired, ChallengeRequired, TwoFactorRequired)):
        return True
    if _http_status_code(exc) in {401, 403}:
        return True
    message = str(exc).lower()
    if any(marker in message for marker in (
        "unauthorized", "not authorized", "login_required",
        "login required", "challenge", "checkpoint", "two_factor",
        "authentication failed", "manual verification", "account suspended",
    )):
        return True
    return _is_persistent_auth_error(message)


@dataclass(frozen=True)
class LiveCheckResult:
    # Mantem compatibilidade com chamadas antigas que desempacotam dois valores.
    is_live: bool
    broadcast_id: str | None
    status: str
    reason: str | None = None

    def __iter__(self):
        yield self.is_live
        yield self.broadcast_id


@contextmanager
def _account_check_timeout(seconds: int):
    try:
        import signal
    except ImportError:
        yield
        return

    if not hasattr(signal, "SIGALRM") or seconds <= 0:
        yield
        return

    def _raise_timeout(signum, frame):
        raise AccountCheckTimeout(f"tempo limite de {seconds}s excedido")

    previous_handler = signal.signal(signal.SIGALRM, _raise_timeout)
    previous_alarm = signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_alarm:
            signal.alarm(previous_alarm)


def _new_client() -> Client:
    """Cria um novo cliente instagrapi com configuracoes padrao."""
    # Keep the pre-3.x private transport while migrating the SDK safely.
    client = Client(private_transport="requests")
    _disable_request_retries(client)
    client.request_timeout = 15.0
    return client


def _disable_request_retries(client: Client) -> None:
    """Nao repetir chamadas de autenticacao/API apos limite ou rejeicao."""
    client.set_retry_config(
        public_request_retries_count=1,
        public_request_retries_timeout=0,
        session_retry_total=0,
        session_retry_backoff_factor=0,
        session_retry_statuses=[],
    )


def _apply_fingerprint(client: Client, account: InstagramAccount) -> None:
    fp = generate_deterministic_fingerprint(account.username)
    client.set_device(fp["device_settings"])
    client.set_uuids(fp["uuids"])
    client.user_agent = fp["user_agent"]
    client.delay_range = [8, 15]
    client.set_country("US")
    client.set_country_code(1)
    client.set_locale("en_US")
    client.set_timezone_offset(-14400)

    if account.proxy:
        client.set_proxy(account.proxy)
        log.info("Proxy configurado para a conta '%s'.", account.label)


def _save_authenticated_client(client: Client, account: InstagramAccount, method: str) -> Client:
    account.session_file.parent.mkdir(parents=True, exist_ok=True)
    client.dump_settings(str(account.session_file))
    log.info(
        "Conta '%s' autenticada via %s (sessao: %s)",
        account.label,
        method,
        account.session_file,
    )
    return client


def _describe_auth_error(method: str, exc: Exception) -> str:
    return f"{method}: {exc.__class__.__name__}: {exc}"


def _requires_manual_auth_action(exc: Exception) -> bool:
    """Nao repetir login apos desafio, bloqueio ou limitacao do Instagram."""
    if isinstance(exc, (LoginRequired, ChallengeRequired, TwoFactorRequired)) or _is_rate_limit_error(exc):
        return True
    detail = f"{type(exc).__name__} {exc}".lower()
    return any(marker in detail for marker in (
        "login_required", "challenge_required", "checkpoint_required", "accountsuspended",
        "two_factor_required", "please_wait", "rate_limit",
    ))


def _is_challenge_response(exc: Exception) -> bool:
    if isinstance(exc, (ChallengeRequired, TwoFactorRequired)):
        return True
    detail = f"{type(exc).__name__} {exc}".lower()
    return any(marker in detail for marker in (
        "challenge_required", "checkpoint_required", "accountsuspended",
        "account suspended", "two_factor_required",
    ))


def _login_with_session_file(account: InstagramAccount) -> Client:
    client = _new_client()
    client.load_settings(str(account.session_file))
    # Settings antigos podem restaurar retries padrao, inclusive para 429.
    # Reaplica a politica de seguranca antes da primeira chamada.
    _disable_request_retries(client)
    saved = client.get_settings()
    # A restored cookie must keep its matching device settings and UUIDs.
    # Replacing only half the fingerprint can make Instagram treat the same
    # session as a new device and trigger a verification challenge.
    if not (saved.get("device_settings") and saved.get("uuids")):
        _apply_fingerprint(client, account)
    else:
        if account.proxy:
            client.set_proxy(account.proxy)

    # Do not make a second authenticated request merely to validate a saved
    # session. The single story-feed request in the polling round is the
    # validation and live check; its result is classified below.
    log.info("Conta '%s': sessao local carregada para a proxima verificacao.", account.label)
    return client


def _session_signature(account: InstagramAccount) -> tuple[str, int, int] | None:
    """Detect dashboard session updates without logging any credential."""
    try:
        stat = account.session_file.stat()
        return (str(account.session_file), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None


def get_client(account: InstagramAccount, force_reauth: bool = False) -> Client:
    """Restaura uma sessao salva; o monitor nunca inicia login interativo."""
    signature = _session_signature(account)
    if (
        not force_reauth
        and account.label in _clients
        and _client_session_signatures.get(account.label) == signature
    ):
        return _clients[account.label]

    if account.session_file.exists():
        try:
            client = _login_with_session_file(account)
            _clients[account.label] = client
            _client_session_signatures[account.label] = signature
            return client
        except Exception as exc:
            message = _describe_auth_error("session.json", exc)
            log.warning("Conta '%s': falha ao restaurar sessao: %s", account.label, message)
            if _requires_manual_auth_action(exc):
                raise
            raise LiveCheckInconclusive("restauracao_de_sessao_inconclusiva") from exc

    raise LoginRequired(f"Conta '{account.label}': nenhuma sessao previamente validada disponivel")


def _invalidate_client(account: InstagramAccount) -> None:
    _clients.pop(account.label, None)
    _client_session_signatures.pop(account.label, None)


def _is_persistent_auth_error(message: str) -> bool:
    if re.search(r"(?<!\d)40[13](?!\d)", message):
        return True
    patterns = (
        "invalid sessionid",
        "blacklist",
        "unauthorized",
        "not authorized",
        "login required",
        "login_required",
        "checkpoint",
        "challenge_required",
        "two_factor",
        "account suspended",
        "account_suspended",
        "manual verification required",
        "exceeded 30 redirects",
        "too many redirects",
    )
    return any(pattern in message for pattern in patterns)


def _resolve_user_id(client: Client, username: str) -> str:
    """Resolve username para user_id com cache em memoria."""
    if username in _user_id_cache:
        return _user_id_cache[username]
    known_id = _known_target_user_ids.get(username.casefold())
    if known_id:
        _user_id_cache[username] = known_id
        log.info("user_id conhecido: %s -> %s (sem consulta de resolucao)", username, known_id)
        return known_id

    user_id = str(client.user_id_from_username(username))
    _user_id_cache[username] = user_id
    log.info("user_id resolvido: %s -> %s (cacheado)", username, user_id)
    return user_id


def _extract_live_identifier(payload) -> str | None:
    if isinstance(payload, dict):
        for key in (
            "dash_abr_playback_url",
            "dash_playback_url",
            "dash_live_predictive_playback_url",
            "playback_url",
            "hls_url",
            "hls_playlist_url",
            "stream_url",
            "url",
        ):
            value = payload.get(key)
            if value and str(value).startswith(("http://", "https://")):
                return str(value)

        if payload.get("id") and (
            "broadcast_status" in payload
            or "broadcast_owner" in payload
            or "dash_playback_url" in payload
            or "dash_manifest" in payload
            or "viewer_count" in payload
        ):
            return str(payload["id"])

        for key in ("broadcast_id", "live_broadcast_id"):
            value = payload.get(key)
            if value:
                return str(value)

        for key in ("broadcast", "broadcasts", "post_live_item"):
            value = payload.get(key)
            if value:
                found = _extract_live_identifier(value)
                if found:
                    return found

        for key, value in payload.items():
            key_text = str(key).lower()
            if "live" in key_text or "broadcast" in key_text:
                found = _extract_live_identifier(value)
                if found:
                    return found

    if isinstance(payload, list):
        for item in payload:
            found = _extract_live_identifier(item)
            if found:
                return found

    return None


def _dict_matches_user(payload: dict, username: str, user_id: str) -> bool:
    username = username.lower()
    user_id = str(user_id)

    for key in ("pk", "id", "user_id", "reel_id", "owner_id"):
        value = payload.get(key)
        if value is not None and str(value) == user_id:
            return True

    value = payload.get("username")
    if value is not None and str(value).lower() == username:
        return True

    nested_user = payload.get("user") or payload.get("owner") or payload.get("broadcast_owner")
    if isinstance(nested_user, dict):
        return _dict_matches_user(nested_user, username, user_id)

    return False


def _extract_target_live_identifier(payload, username: str, user_id: str) -> str | None:
    if isinstance(payload, dict):
        if _dict_matches_user(payload, username, user_id):
            found = _extract_live_identifier(payload)
            if found:
                return found

        for value in payload.values():
            found = _extract_target_live_identifier(value, username, user_id)
            if found:
                return found

    if isinstance(payload, list):
        for item in payload:
            found = _extract_target_live_identifier(item, username, user_id)
            if found:
                return found

    return None


def _web_cookies_for_account(account: InstagramAccount) -> dict[str, str]:
    """Reconstroi o cookie jar persistente sem registrar valores sensiveis."""
    cookies: dict[str, str] = {}
    try:
        payload = json.loads(account.session_file.read_text(encoding="utf-8"))
        raw_cookies = payload.get("cookies") if isinstance(payload, dict) else None
        if isinstance(raw_cookies, dict):
            for name, raw_value in raw_cookies.items():
                value = raw_value.get("value") if isinstance(raw_value, dict) else raw_value
                if value is not None and str(value).strip():
                    cookies[str(name)] = str(value).strip()
        # instagrapi persists authentication cookies in authorization_data,
        # which is separate from its optional top-level cookies mapping.
        auth_data = payload.get("authorization_data") if isinstance(payload, dict) else None
        if isinstance(auth_data, dict):
            for name in ("sessionid", "ds_user_id", "rur", "csrftoken"):
                raw_value = auth_data.get(name)
                value = raw_value.get("value") if isinstance(raw_value, dict) else raw_value
                if value is not None and str(value).strip():
                    cookies.setdefault(name, str(value).strip())
    except Exception:
        pass

    session_id = account.session_id.strip() or cookies.get("sessionid", "")
    session_user_id = session_id.split(":", 1)[0].strip() if session_id else ""

    if account.cookies_file and account.cookies_file.exists():
        try:
            jar = MozillaCookieJar(str(account.cookies_file))
            jar.load(ignore_discard=True, ignore_expires=True)
            jar_cookies = {
                cookie.name: cookie.value
                for cookie in jar
                if "instagram.com" in (cookie.domain or "")
            }
            jar_user_id = str(jar_cookies.get("ds_user_id", "")).strip()
            same_account = (
                not session_user_id
                or (session_user_id.isdigit() and jar_user_id == session_user_id)
            )
            if same_account:
                # CSRF, MID and RUR are session-bound too, so only supplement
                # from a cookie jar whose account identity is confirmed.
                for name, value in jar_cookies.items():
                    cookies.setdefault(name, value)
        except Exception:
            pass

    # Prefer an explicitly configured account session over a stale serialized
    # cookie, then derive ds_user_id from that same sessionid to keep the pair
    # coherent even when the source files were mixed accidentally.
    if session_id:
        cookies["sessionid"] = session_id
        user_id = session_id.split(":", 1)[0].strip()
        if user_id.isdigit():
            cookies["ds_user_id"] = user_id
    return cookies


def _web_reels_live_identifier(
    account: InstagramAccount,
    username: str,
) -> tuple[bool, str | None]:
    """Consulta somente leitura quando o transporte privado rejeita a sessao.

    Uma resposta sem sinal de live permanece inconclusiva; esta rota nunca
    confirma offline sozinha.
    """
    if not account.private_api_enabled:
        raise WebCheckFailed("private_api_disabled_no_safe_web_detector")

    cookies = _web_cookies_for_account(account)
    user_id = _user_id_cache.get(username) or _known_target_user_ids.get(username)
    if not cookies.get("sessionid") or not user_id:
        return False, None

    headers = {
        # The i.instagram.com endpoint expects the mobile API profile. A
        # browser Origin/Referer pair makes this endpoint return HTTP 400.
        "User-Agent": "Instagram 300.0.0.0.1 Android",
        "Accept": "application/json",
        # This is the mobile API host and Android User-Agent; the web app ID
        # (936619743392459) can make target-specific mobile endpoints reject
        # otherwise valid session cookies.
        "X-IG-App-ID": "567067343352427",
        "X-Requested-With": "XMLHttpRequest",
    }
    if cookies.get("csrftoken"):
        headers["X-CSRFToken"] = cookies["csrftoken"]
    proxies = {"http": account.proxy, "https": account.proxy} if account.proxy else None
    source_checks: list[str] = []
    try:
        response = requests.get(
            "https://i.instagram.com/api/v1/live/reels_tray_broadcasts/",
            headers=headers,
            cookies=cookies,
            proxies=proxies,
            timeout=min(20, max(5, ACCOUNT_CHECK_TIMEOUT_SECONDS)),
        )
    except requests.TooManyRedirects:
        raise WebCheckFailed("web_too_many_redirects") from None
    except requests.RequestException as exc:
        raise WebCheckFailed("web_timeout" if isinstance(exc, requests.Timeout) else "web_network_error") from None

    source_checks.append(f"live_tray_http_{response.status_code}")
    if response.status_code == 429:
        raise PleaseWaitFewMinutes("429 no fallback web")
    try:
        payload = response.json()
    except ValueError:
        raise WebCheckFailed(f"web_http_{response.status_code}_non_json") from None

    # Apenas codigos conhecidos sao registrados; mensagens livres podem conter segredos.
    reported = ""
    if isinstance(payload, dict):
        for key in ("message", "error_type"):
            value = payload.get(key)
            if isinstance(value, str) and value in ("login_required", "challenge_required", "checkpoint_required", "feedback_required", "rate_limit_error"):
                reported = value
                break
    if reported:
        raise WebCheckFailed(f"web_http_{response.status_code}_{reported}")
    if response.status_code != 200:
        raise WebCheckFailed(f"web_http_{response.status_code}_unclassified")
    if not isinstance(payload, dict) or payload.get("status") == "fail":
        raise WebCheckFailed("web_invalid_payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("broadcasts"), (dict, list)):
        raise WebCheckFailed("web_unexpected_schema")

    identifier = _extract_target_live_identifier(payload, username, str(user_id))
    if identifier:
        log.info(
            "Conta '%s': live detectada via fallback web (live_tray); fontes=%s",
            account.label,
            ",".join(source_checks),
        )
    else:
        log.info(
            "Conta '%s': nenhuma live confirmada pelo fallback web; fontes=%s",
            account.label,
            ",".join(source_checks),
        )
    return True, identifier


def _story_feed_live_identifier(client: Client, user_id: str, account: InstagramAccount) -> str | None:
    try:
        payload = client.private_request(f"feed/user/{user_id}/story/")
    except (LoginRequired, ChallengeRequired, TwoFactorRequired):
        raise
    except AccountCheckTimeout:
        raise
    except Exception as exc:
        if _is_rate_limit_error(exc):
            raise PleaseWaitFewMinutes("Instagram rate limit no story feed") from exc
        if _is_auth_rejection_error(exc):
            log.warning(
                "Conta '%s': story feed rejeitado por verificacao/autenticacao manual: %s",
                account.label,
                exc,
            )
            raise LoginRequired(
                f"Conta '{account.label}': verificacao manual exigida no story feed"
            ) from exc

        log.warning(
            "Conta '%s': story feed inconclusivo; nao sera tratado como offline: %s",
            account.label,
            exc,
        )
        raise LiveCheckInconclusive(f"story_feed_indisponivel: {exc}") from exc

    identifier = _extract_live_identifier(payload)
    if identifier:
        log.info("Conta '%s': live detectada via story feed", account.label)
    return identifier


def _reels_tray_live_identifier(
    client: Client,
    username: str,
    user_id: str,
    account: InstagramAccount,
) -> str | None:
    if not hasattr(client, "get_reels_tray_feed"):
        return None

    try:
        payload = client.get_reels_tray_feed(reason="pull_to_refresh")
    except Exception as exc:
        log.warning("Conta '%s': reels tray falhou: %s", account.label, exc)
        return None

    identifier = _extract_target_live_identifier(payload, username, str(user_id))
    if identifier:
        log.info("Conta '%s': live detectada via reels tray", account.label)
    return identifier


def _live_info_identifier(client: Client, broadcast_id: str, account: InstagramAccount) -> str | None:
    if not broadcast_id or broadcast_id.startswith(("http://", "https://")):
        return broadcast_id or None
    if not hasattr(client, "media_get_livestream_info"):
        return None

    try:
        payload = client.media_get_livestream_info(broadcast_id)
    except Exception as exc:
        log.warning("Conta '%s': live/%s/info falhou: %s", account.label, broadcast_id, exc)
        return None

    identifier = _extract_live_identifier(payload)
    if identifier:
        log.info("Conta '%s': manifest/ID obtido via live info para broadcast_id=%s", account.label, broadcast_id)
    return identifier


def _check_live_with_account(
    account: InstagramAccount,
    username: str,
) -> Tuple[bool, Optional[str]]:
    """Check the story feed, using one positive-only fallback on transient failure.

    The profile fallback is deliberately skipped after auth/rate-limit errors,
    and a missing live_broadcast_id never turns a failed story request into
    an offline result.
    """
    cl = get_client(account)
    user_id = _resolve_user_id(cl, username)
    try:
        story_identifier = _story_feed_live_identifier(cl, str(user_id), account)
    except LiveCheckInconclusive as story_error:
        try:
            user_info = cl.user_info(user_id)
        except (AccountCheckTimeout, LoginRequired, ChallengeRequired, TwoFactorRequired, PleaseWaitFewMinutes):
            raise
        except Exception as fallback_error:
            if _is_rate_limit_error(fallback_error):
                raise PleaseWaitFewMinutes("Instagram rate limit na contingencia user_info") from fallback_error
            if _is_auth_rejection_error(fallback_error):
                raise LoginRequired(f"Conta '{account.label}': user_info rejeitou a sessao") from fallback_error
            log.warning(
                "Conta '%s': contingencia user_info tambem falhou (%s); resultado permanece inconclusivo.",
                account.label,
                type(fallback_error).__name__,
            )
            raise story_error from fallback_error

        broadcast_id = getattr(user_info, "live_broadcast_id", None) if user_info is not None else None
        if broadcast_id:
            log.info(
                "Conta '%s': live detectada via user_info de contingencia - broadcast_id=%s",
                account.label,
                broadcast_id,
            )
            return True, str(broadcast_id)
        raise story_error

    if story_identifier:
        log.info("Conta '%s': %s esta AO VIVO - story_identifier=%s", account.label, username, story_identifier)
        return True, story_identifier

    log.info("Conta '%s': %s nao esta ao vivo", account.label, username)
    return False, None


def _resolve_manifest_with_account(
    account: InstagramAccount,
    username: str,
    live_identifier: str | None = None,
) -> str | None:
    cl = get_client(account)
    if live_identifier:
        identifier = _live_info_identifier(cl, str(live_identifier), account)
        if identifier and identifier.startswith(("http://", "https://")):
            return identifier

    user_id = _resolve_user_id(cl, username)
    if hasattr(cl, "user_broadcast"):
        broadcast = cl.user_broadcast(user_id)
        if broadcast:
            dash_url = getattr(broadcast, "dash_playback_url", None)
            if not dash_url:
                dash_url = getattr(broadcast, "dash_manifest", None)
            if dash_url:
                return dash_url

    story_identifier = _story_feed_live_identifier(cl, str(user_id), account)
    if story_identifier and story_identifier.startswith(("http://", "https://")):
        return story_identifier
    if story_identifier:
        identifier = _live_info_identifier(cl, story_identifier, account)
        if identifier and identifier.startswith(("http://", "https://")):
            return identifier

    reels_identifier = _reels_tray_live_identifier(cl, username, str(user_id), account)
    if reels_identifier and reels_identifier.startswith(("http://", "https://")):
        return reels_identifier
    if reels_identifier:
        identifier = _live_info_identifier(cl, reels_identifier, account)
        if identifier and identifier.startswith(("http://", "https://")):
            return identifier

    return None


def _handle_manifest_account_error(account: InstagramAccount, exc: Exception) -> None:
    pool = get_account_pool()
    _invalidate_client(account)
    if _is_rate_limit_error(exc):
        log.warning("Conta '%s': rate limit Instagram (429) durante manifest: %s", account.label, exc)
        pool.mark_rate_limited(account)
        return

    if isinstance(exc, (LoginRequired, ChallengeRequired, TwoFactorRequired)) or _is_auth_rejection_error(exc):
        log.warning("Conta '%s': autenticacao/challenge rejeitado durante manifest: %s", account.label, exc)
        challenge = _is_challenge_response(exc)
        pool.mark_auth_failed(
            account,
            scope="all",
            reason="challenge" if challenge else "auth_failed",
        )
        try:
            _notify_authentication_failed_once(
                account,
                f"Conta '{account.label}' bloqueada durante manifest ({exc.__class__.__name__}).\n"
                f"Erro: {exc}\n\n"
                f"Status do pool: {pool.status_summary()}"
            )
        except Exception:
            pass
        return

    msg = str(exc).lower()
    if _is_persistent_auth_error(msg):
        log.warning("Conta '%s': autenticacao rejeitada durante manifest: %s", account.label, exc)
        if "challenge_required" in msg or "checkpoint" in msg:
            pool.mark_auth_failed(account, scope="all", reason="challenge")
        else:
            pool.mark_auth_failed(account, scope="private_api")
        try:
            _notify_authentication_failed_once(
                account,
                f"Conta '{account.label}' bloqueada durante manifest (auth_rejected).\n"
                f"Erro: {exc}\n\n"
                f"Status do pool: {pool.status_summary()}"
            )
        except Exception:
            pass
        return


def _race_broadcast_manifest_url(
    username: str,
    live_identifier: str | None,
    accounts: list[InstagramAccount],
) -> str | None:
    if not accounts:
        return None
    account = accounts[0]
    if len(accounts) > 1:
        log.warning(
            "Resolucao paralela de manifest desativada por seguranca; usando somente a conta '%s'.",
            account.label,
        )
    try:
        manifest_url = _resolve_manifest_with_account(account, username, live_identifier)
        return manifest_url if manifest_url and manifest_url.startswith(("http://", "https://")) else None
    except Exception as exc:
        log.warning("Conta '%s': falha ao resolver manifest; nenhuma outra conta sera consultada: %s", account.label, exc)
        _handle_manifest_account_error(account, exc)
        return None


def get_broadcast_manifest_url(username: str | None = None, live_identifier: str | None = None) -> str | None:
    if username is None:
        username = TARGETS[0] if TARGETS else None
    if live_identifier and str(live_identifier).startswith(("http://", "https://")):
        return str(live_identifier)

    if not username:
        return None

    pool = get_account_pool()
    # Never probe several Instagram accounts in parallel for one broadcast.
    # They share the VPS egress IP, and a single rate limit/challenge must not
    # fan out to every account in the pool.
    account = next(pool.iter_accounts_for_check(), None)
    if account is None:
        return None
    try:
        manifest_url = _resolve_manifest_with_account(account, username, live_identifier)
        if manifest_url and manifest_url.startswith(("http://", "https://")):
            return manifest_url
        return None
    except Exception as exc:
        log.warning("Conta '%s': erro ao resolver manifest; nenhuma outra conta sera consultada nesta live: %s", account.label, exc)
        _handle_manifest_account_error(account, exc)
        return None


def _event_client(account, allowed):
    from live_archive.fbns_listener.pilot import bind_session, single_http

    client = _login_with_session_file(account)
    if client.proxy:
        raise ValueError("proxy disabled")
    bind_session(client)
    single_http(client, allowed)
    client.user_id_from_username = lambda name: str(client.user_info_by_username_v1(name).pk)
    return client


def get_notification_manifest_url(
    username: str | None = None,
    live_identifier: str | None = None,
) -> str | None:
    """Resolve a validated event with a single capture account, never the observer."""
    from live_archive.fbns_listener.media import checked_manifest

    if live_identifier is not None and not (str(live_identifier).isascii() and str(live_identifier).isdigit()):
        return None

    if username is None:
        username = TARGETS[0] if TARGETS else None

    if not username:
        return None

    captures = [
        account
        for account in load_instagram_accounts()
        if account.enabled and account.role == "capture"
    ]
    if len(captures) != 1:
        log.error(
            "Resolucao de push cancelada: esperado exatamente 1 conta capture; encontradas %d.",
            len(captures),
        )
        return None

    account = captures[0]
    if account.proxy or not account.session_file.exists():
        log.error("Conta de captura '%s' sem session.json local; manifest nao sera resolvido.", account.label)
        return None

    try:
        pool = get_account_pool()
        if pool._is_egress_on_cooldown() or pool._is_disabled(account) or pool._is_on_cooldown(account):
            return None
        allowed = {f"users/{username}/usernameinfo/"}
        client = _event_client(account, allowed)
        broadcast_id = str(live_identifier).strip() if live_identifier else ""
        if not broadcast_id:
            user_id = _resolve_user_id(client, username)
            allowed.add(f"feed/user/{user_id}/story/")
            # A live push often arrives while user_info has no live_broadcast_id.
            # The story feed is the endpoint that has returned the playable DASH
            # URL in successful captures, so use it first and avoid a wasted
            # profile lookup on the shared VPS egress.
            story_identifier = _story_feed_live_identifier(client, str(user_id), account)
            if story_identifier and story_identifier.startswith(("http://", "https://")):
                log.info("Manifest obtido no story feed apos push FBNS pela conta '%s'.", account.label)
                return checked_manifest(story_identifier)
            broadcast_id = str(story_identifier or "").strip()

        if not broadcast_id or not hasattr(client, "media_get_livestream_info"):
            log.warning(
                "Push FBNS sem URL/ID no evento nem no story feed; nenhuma consulta de perfil ou outra conta sera feita."
            )
            return None

        if not broadcast_id.isdecimal():
            return None
        allowed.add(f"live/{broadcast_id}/info/")
        info = client.media_get_livestream_info(broadcast_id)
        manifest_url = _extract_live_identifier(info)
        if manifest_url and manifest_url.startswith(("http://", "https://")):
            log.info("Manifest resolvido pela conta de captura '%s' apos push FBNS.", account.label)
            return checked_manifest(manifest_url)

        log.warning("Conta de captura '%s' nao encontrou URL de manifest para o evento recebido.", account.label)
        return None
    except Exception as exc:
        log.warning(
            "Resolucao pontual de manifest pela conta de captura '%s' falhou (%s). Sem retry API.",
            account.label,
            type(exc).__name__,
        )
        _handle_manifest_account_error(account, exc)
        return None


def _record_check(pool, account, status: str, reason: str = "") -> None:
    """Registra telemetria sem acoplar o detector a pools de teste/compatibilidade."""
    recorder = getattr(pool, "record_check", None)
    if callable(recorder):
        recorder(account, status, reason)


def is_user_live(username: str | None = None) -> LiveCheckResult:
    """Verifica uma unica conta por rodada e nunca chama falha de offline."""
    if username is None:
        username = TARGETS[0] if TARGETS else None
    if not username:
        return LiveCheckResult(False, None, "unavailable", "target_not_configured")
    pool = get_account_pool()
    account = next(pool.iter_accounts_for_check(), None)
    if account is None:
        account = next(pool.iter_accounts_for_web_fallback(), None)
        if account is not None:
            try:
                reachable, identifier = _web_reels_live_identifier(account, username)
                if identifier:
                    _record_check(pool, account, "live", "web_fallback")
                    _clear_account_auth_alert(account)
                    return LiveCheckResult(True, identifier, "live", "web_fallback")
                if reachable:
                    _record_check(pool, account, "unknown", "web_no_live_signal")
                    _clear_account_auth_alert(account)
                    log.info(
                        "Conta '%s': fallback web respondeu sem sinal positivo; estado permaneceu desconhecido.",
                        account.label,
                    )
                    return LiveCheckResult(False, None, "unknown", "web_no_live_signal")
                _record_check(pool, account, "unknown", "web_missing_session_or_target")
                return LiveCheckResult(False, None, "unknown", "web_missing_session_or_target")
            except WebCheckFailed as exc:
                _record_check(pool, account, "unknown", str(exc))
                if _is_web_auth_failure(str(exc)):
                    pool.mark_auth_failed(account, scope="all", **({"reason": "challenge"} if "challenge_required" in str(exc) or "checkpoint_required" in str(exc) else {}))
                    _notify_authentication_failed_once(
                        account,
                        f"Conta '{account.label}' bloqueada (sessao web rejeitada).\n"
                        f"Motivo: {exc}\n\nStatus do pool: {pool.status_summary()}",
                    )
                    log.warning(
                        "Conta '%s': sessao web rejeitada (%s); removida do rodizio ate atualizacao manual.",
                        account.label,
                        exc,
                    )
                log.warning("Conta '%s': verificacao inconclusiva (%s); a proxima conta sera usada na proxima rodada.", account.label, exc)
                return LiveCheckResult(False, None, "unknown", f"web_check_failed:{exc}")
            except PleaseWaitFewMinutes:
                pool.mark_rate_limited(account)
                _record_check(pool, account, "cooldown", "rate_limit")
                return LiveCheckResult(False, None, "unknown", "rate_limit")
        if not pool._is_egress_on_cooldown() and pool.accounts and not any(
            item.private_api_enabled for item in pool.accounts
        ):
            reason = "private_api_disabled_no_safe_web_detector"
            log.warning(
                "Nenhum transporte seguro habilitado para @%s; API privada esta desligada e o fallback mobile nao sera usado.",
                username,
            )
            return LiveCheckResult(False, None, "unknown", reason)
        message = "todas as contas estao em cooldown ou indisponiveis"
        log.error("Nao foi possivel verificar @%s: %s. %s", username, message, pool.status_summary())
        return LiveCheckResult(False, None, "unavailable", message)
    try:
        with _account_check_timeout(ACCOUNT_CHECK_TIMEOUT_SECONDS):
            is_live, live_identifier = _check_live_with_account(account, username)
        if is_live:
            _record_check(pool, account, "live", "private_api")
            _clear_account_auth_alert(account)
            return LiveCheckResult(True, live_identifier, "live")
        _record_check(pool, account, "offline", "private_api")
        _clear_account_auth_alert(account)
        log.info("Conta '%s': @%s confirmado offline nesta rodada.", account.label, username)
        return LiveCheckResult(False, None, "offline")
    except AccountCheckTimeout as exc:
        _record_check(pool, account, "unknown", "timeout")
        log.warning("Conta '%s': timeout. Estado de @%s ficou desconhecido: %s", account.label, username, exc)
        _invalidate_client(account)
        pool.mark_cooldown(
            account,
            max(1, ACCOUNT_TIMEOUT_COOLDOWN_MINUTES),
            "account_check_timeout",
        )
        return LiveCheckResult(False, None, "unknown", "timeout")
    except LiveCheckInconclusive as exc:
        _record_check(pool, account, "unknown", "user_info_unavailable")
        log.warning("Conta '%s': consulta inconclusiva para @%s: %s", account.label, username, exc)
        return LiveCheckResult(False, None, "unknown", "user_info_unavailable")
    except PleaseWaitFewMinutes as exc:
        _record_check(pool, account, "cooldown", "rate_limit")
        log.warning("Conta '%s': rate limit Instagram (429): %s", account.label, exc)
        pool.mark_rate_limited(account)
        _invalidate_client(account)
        return LiveCheckResult(False, None, "unknown", "rate_limit")
    except LoginRequired as exc:
        _record_check(pool, account, "blocked", "login_required")
        log.warning("Conta '%s': autenticacao rejeitada; encerrando a rodada sem tentar outro transporte: %s", account.label, exc)
        _invalidate_client(account)
        challenge = _is_challenge_response(exc)
        pool.mark_auth_failed(
            account,
            scope="all",
            reason="challenge" if challenge else "auth_failed",
        )
        try:
            _notify_authentication_failed_once(
                account,
                f"Conta '{account.label}' bloqueada (login_required).\n"
                f"Erro: {exc}\n\n"
                f"Status do pool: {pool.status_summary()}"
            )
        except Exception:
            pass
        status = "challenge" if challenge else "auth_failed"
        return LiveCheckResult(False, None, "unavailable", f"{account.label}: {status}")
    except (ChallengeRequired, TwoFactorRequired) as exc:
        _record_check(pool, account, "blocked", "challenge")
        log.warning("Conta '%s': challenge/bloqueio; entrando em cooldown: %s", account.label, exc)
        _invalidate_client(account)
        pool.mark_auth_failed(account, scope="all", reason="challenge")
        try:
            _notify_authentication_failed_once(
                account,
                f"Conta '{account.label}' bloqueada (challenge/2FA).\n"
                f"Erro: {exc}\n\n"
                f"Status do pool: {pool.status_summary()}"
            )
        except Exception:
            pass
        return LiveCheckResult(False, None, "unavailable", f"{account.label}: challenge")
    except UserNotFound:
        log.error("Usuario @%s nao encontrado.", username)
        return LiveCheckResult(False, None, "offline", "target_not_found")
    except Exception as exc:
        message = str(exc).lower()
        if _is_rate_limit_error(exc):
            _record_check(pool, account, "cooldown", "rate_limit")
            _invalidate_client(account)
            pool.mark_rate_limited(account)
            return LiveCheckResult(False, None, "unknown", "rate_limit")
        if _is_auth_rejection_error(exc):
            _record_check(pool, account, "blocked", "auth_rejected")
            log.warning("Conta '%s': autenticacao rejeitada; entrando em cooldown: %s", account.label, exc)
            _invalidate_client(account)
            if "challenge_required" in message or "checkpoint" in message:
                pool.mark_auth_failed(account, scope="all", reason="challenge")
            else:
                pool.mark_auth_failed(account, scope="private_api")
            try:
                _notify_authentication_failed_once(
                    account,
                    f"Conta '{account.label}' bloqueada (auth_rejected).\n"
                    f"Erro: {exc}\n\n"
                    f"Status do pool: {pool.status_summary()}"
                )
            except Exception:
                pass
            return LiveCheckResult(False, None, "unavailable", f"{account.label}: auth_rejected")
        log.warning("Conta '%s': erro transitorio. Estado de @%s ficou desconhecido: %s", account.label, username, exc)
        _record_check(pool, account, "unknown", "request_error")
        _invalidate_client(account)
        return LiveCheckResult(False, None, "unknown", "request_error")
