from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

_SELFTEST_DIR = Path(tempfile.mkdtemp(prefix="live_archive_selftest_"))
os.environ.setdefault("LOG_FILE", str(_SELFTEST_DIR / "logs" / "selftest.log"))
os.environ.setdefault("DOWNLOAD_DIR", str(_SELFTEST_DIR / "downloads"))


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def test_runtime_paths() -> None:
    from live_archive.config import BASE_DIR, resolve_runtime_path, validate_runtime_configuration
    from live_archive.instagram_accounts import InstagramAccount

    resolved = resolve_runtime_path("/data/downloads")
    if Path("/").anchor == "\\":
        _assert(str(resolved).startswith(str(BASE_DIR / "data")), "/data nao resolveu para ./data no Windows")

    account = InstagramAccount.from_dict(
        {
            "label": "selftest",
            "session_file": "/data/sessions/selftest.json",
            "cookies_file": "/data/cookies/instagram.txt",
        }
    )
    _assert("sessions" in str(account.session_file), "session_file nao foi resolvido corretamente")
    _assert("cookies" in str(account.cookies_file), "cookies_file nao foi resolvido corretamente")
    runtime_issues = validate_runtime_configuration()
    _assert(
        not any("rclone" in issue.lower() for issue in runtime_issues),
        "rclone/Drive nao pode bloquear a gravacao local em runtime",
    )


def test_placeholder_accounts_do_not_pass_validation() -> None:
    import json
    import tempfile

    import live_archive.config as config
    import live_archive.instagram_accounts as instagram_accounts

    with tempfile.TemporaryDirectory() as tmp:
        accounts_file = Path(tmp) / "instagram_accounts.json"
        accounts_file.write_text(
            json.dumps(
                {
                    "accounts": [
                        {
                            "label": "placeholder",
                            "username": "COLE_AQUI_USUARIO",
                            "password": "COLE_AQUI_SENHA",
                            "session_id": "COLE_AQUI_SESSION_ID",
                            "session_file": "/data/sessions/placeholder.json",
                            "enabled": True,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        original_file = instagram_accounts.INSTAGRAM_ACCOUNTS_FILE
        original_cookie_check = config.has_ytdlp_cookie_file
        original_browser = config.YTDLP_COOKIES_FROM_BROWSER
        try:
            instagram_accounts.INSTAGRAM_ACCOUNTS_FILE = accounts_file
            config.has_ytdlp_cookie_file = lambda: True
            config.YTDLP_COOKIES_FROM_BROWSER = ""
            issues = config.validate_runtime_configuration()
        finally:
            instagram_accounts.INSTAGRAM_ACCOUNTS_FILE = original_file
            config.has_ytdlp_cookie_file = original_cookie_check
            config.YTDLP_COOKIES_FROM_BROWSER = original_browser

    _assert(
        any("credenciais utilizaveis" in issue.lower() for issue in issues),
        "contas placeholder nao podem passar na validacao runtime",
    )


def test_missing_accounts_are_reported_once_without_critical_poll_crash() -> None:
    import live_archive.main as main
    import live_archive.notifier as notifier
    import live_archive.operational_state as operational_state

    notices: list[str] = []
    updates: list[dict] = []
    original_notify = notifier.notify_detection_inconclusive
    original_transition = operational_state.transition_alert
    original_alert_cooldown = operational_state.alert_cooldown_elapsed
    original_update = operational_state.update_runtime_state
    try:
        notifier.notify_detection_inconclusive = lambda message: notices.append(message)
        operational_state.transition_alert = lambda name, value: True
        operational_state.alert_cooldown_elapsed = lambda name, seconds: not notices
        operational_state.update_runtime_state = lambda **fields: updates.append(fields)
        # main imports these dependencies inside the function, so module-level
        # patches exercise the same non-throwing path used by the poller.
        _assert(
            main._handle_runtime_configuration_issues(["Nenhuma conta Instagram ativa"]),
            "configuracao ausente deve pausar a rodada sem levantar excecao",
        )
    finally:
        notifier.notify_detection_inconclusive = original_notify
        operational_state.transition_alert = original_transition
        operational_state.alert_cooldown_elapsed = original_alert_cooldown
        operational_state.update_runtime_state = original_update

    _assert(len(notices) == 1, "configuracao ausente deve gerar um unico alerta de estado")
    _assert(updates and updates[0]["last_round_status"] == "unavailable", "painel deve refletir conta indisponivel")


def test_safe_deploy_refuses_to_restart_an_active_recorder() -> None:
    source = Path("safe-deploy.sh").read_text(encoding="utf-8")
    _assert("docker top" in source and "ffmpeg" in source and "yt-dlp" in source, "deploy seguro deve detectar gravadores ativos")
    _assert("exit 75" in source, "deploy seguro deve recusar reinicio durante gravacao")
    _assert("fbns-listener" in source, "deploy seguro deve atualizar o listener FBNS quando seu codigo mudar")


def test_manifest_short_circuit() -> None:
    import live_archive.monitor as monitor

    url = "https://example.com/live.m3u8"
    _assert(
        monitor.get_broadcast_manifest_url("example_creator", live_identifier=url) == url,
        "URL direta de manifest nao foi preservada",
    )


def test_notification_account_resolves_only_after_push() -> None:
    import live_archive.monitor as monitor
    from live_archive.instagram_accounts import InstagramAccount

    with tempfile.TemporaryDirectory() as tmp:
        session_file = Path(tmp) / "notification.json"
        session_file.write_text("{}", encoding="utf-8")
        notification = InstagramAccount(
            label="observer",
            username="observer_user",
            session_file=session_file,
            role="capture",
            private_api_enabled=False,
        )
        api_calls: list[tuple[str, str]] = []

        class FakeClient:
            def private_request(self, path):
                api_calls.append(("story_feed", str(path)))
                return {"broadcast_id": "123"}

            def media_get_livestream_info(self, broadcast_id):
                api_calls.append(("media_info", str(broadcast_id)))
                return {"dash_playback_url": "https://cdn.example/live.mpd"}

            def user_info(self, user_id):
                raise AssertionError("push resolver must not spend a profile lookup")

        original_load = monitor.load_instagram_accounts
        original_get_client = monitor._event_client
        original_resolve_user_id = monitor._resolve_user_id
        try:
            monitor.load_instagram_accounts = lambda: [notification]
            monitor._event_client = lambda account, allowed: FakeClient()
            monitor._resolve_user_id = lambda client, username: "123456789"
            from unittest.mock import patch
            with patch("live_archive.fbns_listener.media.checked_manifest", side_effect=lambda url: url), patch.object(monitor, "get_account_pool") as mock_pool:
                pool = mock_pool.return_value
                pool._is_disabled.return_value = pool._is_on_cooldown.return_value = pool._is_egress_on_cooldown.return_value = False
                result = monitor.get_notification_manifest_url("example_creator")
            direct = monitor.get_notification_manifest_url(
                "example_creator",
                live_identifier="https://cdn.example/direct.mpd",
            )
        finally:
            monitor.load_instagram_accounts = original_load
            monitor._event_client = original_get_client
            monitor._resolve_user_id = original_resolve_user_id

    _assert(result == "https://cdn.example/live.mpd", "push sem ID deve resolver via sessao reservada")
    _assert(
        api_calls == [
            ("story_feed", "feed/user/123456789/story/"),
            ("media_info", "123"),
        ],
        "push deve priorizar story feed e limitar a resolucao a duas consultas pontuais",
    )
    _assert(direct is None, "URL recebida no push deve evitar consultas autenticadas")


def test_web_fallback_reads_instagram_session_settings() -> None:
    import json

    import live_archive.monitor as monitor
    from live_archive.instagram_accounts import InstagramAccount

    with tempfile.TemporaryDirectory() as tmp:
        session_file = Path(tmp) / "session.json"
        session_file.write_text(
            json.dumps(
                {
                    "authorization_data": {
                        "sessionid": "test-session-value",
                        "ds_user_id": "123456789",
                    }
                }
            ),
            encoding="utf-8",
        )
        account = InstagramAccount(label="selftest", session_file=session_file)
        cookies = monitor._web_cookies_for_account(account)

    _assert(cookies.get("sessionid") == "test-session-value", "fallback web deve ler sessionid de authorization_data")
    _assert(cookies.get("ds_user_id") == "123456789", "fallback web deve ler ds_user_id de authorization_data")


def test_web_fallback_checks_story_and_user_info_after_empty_live_tray() -> None:
    import json

    import live_archive.monitor as monitor
    from live_archive.instagram_accounts import InstagramAccount

    class FakeResponse:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def json(self):
            return self._payload

    with tempfile.TemporaryDirectory() as tmp:
        session_file = Path(tmp) / "session.json"
        session_file.write_text(
            json.dumps({"authorization_data": {"sessionid": "test-session-value"}}),
            encoding="utf-8",
        )
        account = InstagramAccount(label="selftest", session_file=session_file)
        old_user_id = monitor._user_id_cache.get("example_creator")
        old_get = monitor.requests.get
        monitor._user_id_cache["example_creator"] = "123456789"
        responses = iter([FakeResponse({"status": "ok", "broadcasts": []})])
        call_count = [0]
        try:
            def fake_get(*args, **kwargs):
                call_count[0] += 1
                return next(responses)
            monitor.requests.get = fake_get
            reachable, identifier = monitor._web_reels_live_identifier(account, "example_creator")
        finally:
            monitor.requests.get = old_get
            if old_user_id is None:
                monitor._user_id_cache.pop("example_creator", None)
            else:
                monitor._user_id_cache["example_creator"] = old_user_id

    _assert(reachable is True, "fallback deve preservar resposta acessivel")
    _assert(identifier is None, "tray vazio nao confirma live nem estado offline")
    _assert(call_count[0] == 1, "fallback web deve fazer uma unica requisicao por rodada")


def test_live_info_identifier() -> None:
    import live_archive.monitor as monitor

    client = type(
        "FakeClient",
        (),
        {"media_get_livestream_info": lambda self, broadcast_id: {"dash_playback_url": "https://example.com/live.mpd"}},
    )()
    account = SimpleNamespace(label="selftest")
    _assert(
        monitor._live_info_identifier(client, "123", account) == "https://example.com/live.mpd",
        "broadcast_id nao virou manifest via live info",
    )


def test_live_identifier_extraction_prefers_urls_and_ids() -> None:
    import live_archive.monitor as monitor

    _assert(
        monitor._extract_live_identifier({"dash_abr_playback_url": "https://example.com/live.mpd"})
        == "https://example.com/live.mpd",
        "extracao precisa aceitar URLs alternativas de playback",
    )
    _assert(
        monitor._extract_live_identifier(
            {
                "id": "123",
                "broadcast_status": "active",
                "dash_manifest": "<MPD><BaseURL>chunk</BaseURL></MPD>",
            }
        )
        == "123",
        "dash_manifest XML nao pode ser tratado como URL/manifest direto",
    )


def test_auth_failure_quarantines_account_and_shared_egress() -> None:
    import live_archive.account_pool as account_pool
    from live_archive.instagram_accounts import InstagramAccount

    original_state_file = account_pool.STATE_FILE
    try:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "pool.json"
            session_file = Path(tmp) / "primary.json"
            session_file.write_text("first", encoding="utf-8")
            account_pool.STATE_FILE = state_file
            account = InstagramAccount(label="primary", session_file=session_file)
            pool = account_pool.AccountPool([account])
            pool.mark_auth_failed(account, scope="private_api")
            _assert(next(pool.iter_accounts_for_check(), None) is None, "auth rejeitada deve bloquear a conta")
            _assert(
                next(pool.iter_accounts_for_web_fallback(), None) is None,
                "auth rejeitada deve pausar o fallback web no egress compartilhado",
            )

            newer = time.time_ns() + 1_000_000_000
            session_file.write_text("updated", encoding="utf-8")
            os.utime(session_file, ns=(newer, newer))
            _assert(
                next(pool.iter_accounts_for_check(), None) is None,
                "alterar a sessao nao deve remover quarentena automaticamente",
            )
    finally:
        account_pool.STATE_FILE = original_state_file


def test_web_auth_failure_disables_all_transports() -> None:
    import live_archive.account_pool as account_pool
    from live_archive.instagram_accounts import InstagramAccount

    original_state_file = account_pool.STATE_FILE
    try:
        with tempfile.TemporaryDirectory() as tmp:
            account_pool.STATE_FILE = Path(tmp) / "pool.json"
            session_file = Path(tmp) / "session.json"
            session_file.write_text("session", encoding="utf-8")
            account = InstagramAccount(label="web", session_file=session_file)
            pool = account_pool.AccountPool([account])
            pool.mark_auth_failed(account, scope="all")
            _assert(next(pool.iter_accounts_for_web_fallback(), None) is None, "sessao web rejeitada nao deve ser reutilizada")
            _assert(next(pool.iter_accounts_for_check(), None) is None, "sessao web rejeitada deve sair do polling privado")
    finally:
        account_pool.STATE_FILE = original_state_file


def test_account_credential_changes_do_not_reenable_quarantined_accounts() -> None:
    import live_archive.account_pool as account_pool
    from live_archive.instagram_accounts import InstagramAccount

    original_state_file = account_pool.STATE_FILE
    try:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "pool.json"
            primary_session = Path(tmp) / "primary.json"
            backup_session = Path(tmp) / "backup.json"
            primary_session.write_text("primary", encoding="utf-8")
            backup_session.write_text("backup", encoding="utf-8")
            account_pool.STATE_FILE = state_file
            primary = InstagramAccount(label="primary", session_id="old", session_file=primary_session)
            backup = InstagramAccount(label="backup1", session_id="same", session_file=backup_session)
            pool = account_pool.AccountPool([primary, backup])
            pool.mark_auth_failed(primary)
            pool.mark_auth_failed(backup)

            changed_primary = InstagramAccount(label="primary", session_id="new", session_file=primary_session)
            migrated = account_pool.AccountPool([changed_primary, backup])
            available = list(migrated.iter_accounts_for_check())
            _assert(available == [], "trocar credenciais nao deve reabilitar contas em quarentena automaticamente")
    finally:
        account_pool.STATE_FILE = original_state_file

def test_unknown_round_does_not_send_false_account_recovery() -> None:
    import live_archive.main as main
    import live_archive.notifier as notifier
    import live_archive.operational_state as operational_state

    calls: list[str] = []
    original_update = operational_state.update_runtime_state
    original_transition = operational_state.transition_alert
    original_recovered = notifier.notify_accounts_recovered
    original_failed = notifier.notify_authentication_failed
    original_inconclusive = notifier.notify_detection_inconclusive
    original_detection_recovered = notifier.notify_detection_recovered
    alert_states: dict[str, str | bool] = {"accounts_unavailable": "false"}

    def transition(name: str, value: str | bool, *, initial=None) -> bool:
        changed = alert_states.get(name) != value
        alert_states[name] = value
        return changed

    try:
        operational_state.update_runtime_state = lambda **kwargs: None
        operational_state.transition_alert = transition
        notifier.notify_accounts_recovered = lambda: calls.append("recovered")
        notifier.notify_authentication_failed = lambda detail: calls.append("unavailable")
        notifier.notify_detection_inconclusive = lambda reason: calls.append("inconclusive")
        notifier.notify_detection_recovered = lambda: calls.append("detection_recovered")

        main._handle_account_availability(SimpleNamespace(status="unknown", reason="timeout"))
        _assert(calls == ["inconclusive"], "rodada desconhecida deve alertar sem marcar conta como recuperada")

        main._handle_account_availability(SimpleNamespace(status="unknown", reason="timeout"))
        _assert(calls == ["inconclusive"], "rodadas desconhecidas repetidas devem respeitar o intervalo de alerta")

        main._handle_account_availability(SimpleNamespace(status="offline", reason=None))
        _assert(calls == ["inconclusive"], "estado offline nao deve repetir alerta nem inventar recuperacao de conta")

        main._handle_account_availability(SimpleNamespace(status="unknown", reason="timeout"))
        _assert(calls == ["inconclusive", "inconclusive"], "nova falha apos recuperacao deve abrir um novo incidente")

        main._handle_account_availability(SimpleNamespace(status="unavailable", reason="primary: auth_failed"))
        _assert(calls == ["inconclusive", "inconclusive"], "falha de auth ja notificada nao deve gerar segundo alerta geral")
    finally:
        operational_state.update_runtime_state = original_update
        operational_state.transition_alert = original_transition
        notifier.notify_accounts_recovered = original_recovered
        notifier.notify_authentication_failed = original_failed
        notifier.notify_detection_inconclusive = original_inconclusive
        notifier.notify_detection_recovered = original_detection_recovered

def test_live_detector_uses_one_account_per_round() -> None:
    import live_archive.monitor as monitor

    accounts = [SimpleNamespace(label="primary"), SimpleNamespace(label="backup1")]
    calls: list[str] = []

    class FakePool:
        def iter_accounts_for_check(self):
            yield from accounts

        def status_summary(self):
            return "ok"

    original_pool = monitor.get_account_pool
    original_check = monitor._check_live_with_account
    try:
        monitor.get_account_pool = lambda: FakePool()

        def fake_check(account, username):
            calls.append(account.label)
            return False, None

        monitor._check_live_with_account = fake_check
        result = monitor.is_user_live("example_creator")
    finally:
        monitor.get_account_pool = original_pool
        monitor._check_live_with_account = original_check
    _assert(result.status == "offline", "offline confiavel deve ser identificado")
    _assert(calls == ["primary"], "polling normal deve gastar somente uma conta por rodada")

def test_live_detector_does_not_use_reels_for_offline_confirmation() -> None:
    import live_archive.monitor as monitor

    account = SimpleNamespace(label="primary")

    class OfflineClient:
        def get_reels_tray_feed(self, **kwargs):
            raise AssertionError("reels tray nao pode rodar no polling normal")

    original_client = monitor.get_client
    original_resolve = monitor._resolve_user_id
    original_story = monitor._story_feed_live_identifier
    try:
        monitor.get_client = lambda selected_account: OfflineClient()
        monitor._resolve_user_id = lambda client, username: "123"
        monitor._story_feed_live_identifier = lambda client, user_id, selected_account: None
        is_live, identifier = monitor._check_live_with_account(account, "example_creator")
    finally:
        monitor.get_client = original_client
        monitor._resolve_user_id = original_resolve
        monitor._story_feed_live_identifier = original_story

    _assert(is_live is False and identifier is None, "story feed valido sem live confirma ausencia de sinal")


def test_live_detector_uses_one_story_feed_request_per_poll() -> None:
    import live_archive.monitor as monitor

    account = SimpleNamespace(label="primary")
    story_calls = []

    class SingleRouteClient:
        pass

    original_client = monitor.get_client
    original_resolve = monitor._resolve_user_id
    original_story = monitor._story_feed_live_identifier
    try:
        monitor.get_client = lambda selected_account: SingleRouteClient()
        monitor._resolve_user_id = lambda client, username: "123"

        def detect_story(client, user_id, selected_account):
            story_calls.append((user_id, selected_account.label))
            return "https://cdninstagram.com/live.mpd"

        monitor._story_feed_live_identifier = detect_story
        is_live, identifier = monitor._check_live_with_account(account, "example_creator")
    finally:
        monitor.get_client = original_client
        monitor._resolve_user_id = original_resolve
        monitor._story_feed_live_identifier = original_story

    _assert(is_live and identifier == "https://cdninstagram.com/live.mpd", "story feed positivo deve disparar captura")
    _assert(story_calls == [("123", "primary")], "cada rodada deve fazer uma unica consulta autenticada ao alvo")


def test_live_detector_timeout_preserves_unknown_and_cools_down_account() -> None:
    import live_archive.monitor as monitor

    account = SimpleNamespace(label="primary")
    cooldowns = []
    checks = []

    class FakePool:
        def iter_accounts_for_check(self):
            return iter([account])

        def status_summary(self):
            return "primary: ok"

        def record_check(self, selected_account, status, reason):
            checks.append((status, reason))

        def mark_cooldown(self, selected_account, minutes, reason):
            cooldowns.append((minutes, reason))

    original_pool = monitor.get_account_pool
    original_check = monitor._check_live_with_account
    try:
        monitor.get_account_pool = lambda: FakePool()

        def timeout_check(selected_account, username):
            raise monitor.AccountCheckTimeout("test timeout")

        monitor._check_live_with_account = timeout_check
        result = monitor.is_user_live("example_creator")
    finally:
        monitor.get_account_pool = original_pool
        monitor._check_live_with_account = original_check

    _assert(result.status == "unknown", "timeout nunca pode ser interpretado como offline")
    _assert(checks == [("unknown", "timeout")], "timeout deve ser registrado como desconhecido")
    _assert(
        cooldowns == [(max(1, monitor.ACCOUNT_TIMEOUT_COOLDOWN_MINUTES), "account_check_timeout")],
        "conta lenta deve entrar em cooldown para nao repetir a chamada no ciclo seguinte",
    )


def test_live_detector_marks_story_feed_failure_as_unknown() -> None:
    import live_archive.monitor as monitor

    account = SimpleNamespace(label="primary")
    calls: list[str] = []

    class BrokenClient:
        def private_request(self, path):
            calls.append("story")
            raise RuntimeError("network unavailable")

        def user_info(self, user_id):
            calls.append("user_info")
            return SimpleNamespace(live_broadcast_id=None)

    original_client = monitor.get_client
    original_resolve = monitor._resolve_user_id
    try:
        monitor.get_client = lambda selected_account: BrokenClient()
        monitor._resolve_user_id = lambda client, username: "123"
        try:
            monitor._check_live_with_account(account, "example_creator")
        except monitor.LiveCheckInconclusive:
            _assert(calls == ["story", "user_info"], "erro transitorio do story deve tentar user_info uma vez")
        else:
            raise AssertionError("falha do story feed sem sinal positivo deve ficar inconclusiva")
    finally:
        monitor.get_client = original_client
        monitor._resolve_user_id = original_resolve


def test_story_feed_failure_uses_positive_user_info_fallback() -> None:
    import live_archive.monitor as monitor

    account = SimpleNamespace(label="primary")

    class LiveInfoClient:
        def private_request(self, path):
            raise RuntimeError("temporary Instagram response error")

        def user_info(self, user_id):
            return SimpleNamespace(live_broadcast_id="987654321")

    original_client = monitor.get_client
    original_resolve = monitor._resolve_user_id
    try:
        monitor.get_client = lambda selected_account: LiveInfoClient()
        monitor._resolve_user_id = lambda client, username: "123"
        result = monitor._check_live_with_account(account, "example_creator")
    finally:
        monitor.get_client = original_client
        monitor._resolve_user_id = original_resolve

    _assert(result == (True, "987654321"), "user_info positivo deve resgatar live quando story feed falha")


def test_story_feed_http_429_skips_user_info_fallback() -> None:
    import live_archive.monitor as monitor

    account = SimpleNamespace(label="primary")
    calls: list[str] = []

    class GenericRateLimit(Exception):
        response = SimpleNamespace(status_code=429)

    class RateLimitedClient:
        def private_request(self, path):
            calls.append("story")
            raise GenericRateLimit("We're sorry, but something went wrong")

        def user_info(self, user_id):
            calls.append("user_info")
            return SimpleNamespace(live_broadcast_id="should-not-be-requested")

    original_client = monitor.get_client
    original_resolve = monitor._resolve_user_id
    try:
        monitor.get_client = lambda selected_account: RateLimitedClient()
        monitor._resolve_user_id = lambda client, username: "123"
        try:
            monitor._check_live_with_account(account, "example_creator")
        except monitor.PleaseWaitFewMinutes:
            _assert(calls == ["story"], "HTTP 429 deve impedir qualquer consulta autenticada adicional")
        else:
            raise AssertionError("HTTP 429 deve ser classificado como rate limit")
    finally:
        monitor.get_client = original_client
        monitor._resolve_user_id = original_resolve


def test_story_feed_manual_verification_disables_authentication() -> None:
    import live_archive.monitor as monitor

    account = SimpleNamespace(label="primary")

    class ChallengeClient:
        def private_request(self, path):
            raise RuntimeError("Manual verification required via Instagram native challenge flow")

    try:
        monitor._story_feed_live_identifier(ChallengeClient(), "123", account)
    except monitor.LoginRequired:
        return
    raise AssertionError("verificacao manual deve ser tratada como autenticacao rejeitada")


def test_story_feed_transient_failure_is_inconclusive() -> None:
    import live_archive.monitor as monitor

    account = SimpleNamespace(label="primary")

    class BrokenClient:
        def private_request(self, path):
            raise RuntimeError("temporary network failure")

    try:
        monitor._story_feed_live_identifier(BrokenClient(), "123", account)
    except monitor.LiveCheckInconclusive:
        return
    raise AssertionError("falha transitoria do story feed nao pode confirmar offline")


def test_story_feed_timeout_is_not_swallowed_as_generic_failure() -> None:
    import live_archive.monitor as monitor

    account = SimpleNamespace(label="primary")

    class TimedOutClient:
        def private_request(self, path):
            raise monitor.AccountCheckTimeout("story feed timeout")

    try:
        monitor._story_feed_live_identifier(TimedOutClient(), "123", account)
    except monitor.AccountCheckTimeout:
        return
    raise AssertionError("timeout deve subir ao controlador para registrar desconhecido e aplicar cooldown")

def test_live_detector_returns_unknown_for_inconclusive_check() -> None:
    import live_archive.monitor as monitor

    account = SimpleNamespace(label="primary")

    class FakePool:
        def iter_accounts_for_check(self):
            yield account

        def status_summary(self):
            return "ok"

    original_pool = monitor.get_account_pool
    original_check = monitor._check_live_with_account
    try:
        monitor.get_account_pool = lambda: FakePool()

        def fake_check(selected_account, username):
            raise monitor.LiveCheckInconclusive("user_info indisponivel")

        monitor._check_live_with_account = fake_check
        result = monitor.is_user_live("example_creator")
    finally:
        monitor.get_account_pool = original_pool
        monitor._check_live_with_account = original_check

    _assert(result.status == "unknown", "checagem inconclusiva nao pode concluir offline")
def test_live_detector_captures_positive_on_selected_account() -> None:
    import live_archive.monitor as monitor

    accounts = [SimpleNamespace(label="primary"), SimpleNamespace(label="backup1")]
    calls: list[str] = []

    class FakePool:
        def iter_accounts_for_check(self):
            yield from accounts

        def status_summary(self):
            return "ok"

    original_pool = monitor.get_account_pool
    original_check = monitor._check_live_with_account
    try:
        monitor.get_account_pool = lambda: FakePool()

        def fake_check(account, username):
            calls.append(account.label)
            return True, "https://example.com/live.mpd"

        monitor._check_live_with_account = fake_check
        result = monitor.is_user_live("example_creator")
    finally:
        monitor.get_account_pool = original_pool
        monitor._check_live_with_account = original_check
    _assert(result.is_live is True, "sinal positivo deve iniciar captura imediatamente")
    _assert(result.broadcast_id == "https://example.com/live.mpd", "manifest precisa ser preservado")
    _assert(calls == ["primary"], "nao deve consultar outra conta apos sinal positivo")

def test_external_live_signal_provider_detects_positive_only() -> None:
    import json
    import tempfile

    import live_archive.external_signals as external_signals

    with tempfile.TemporaryDirectory() as tmp:
        config_file = Path(tmp) / "external_live_signals.json"
        config_file.write_text(
            json.dumps(
                {
                    "providers": [
                        {
                            "name": "fake-api",
                            "url": "https://example.com/{username}",
                            "headers": {"Authorization": "Bearer ${FAKE_SIGNAL_TOKEN}"},
                            "live_paths": ["data.live"],
                            "identifier_paths": ["data.mpd"],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        original_enabled = external_signals.EXTERNAL_LIVE_SIGNALS_ENABLED
        original_file = external_signals.EXTERNAL_LIVE_SIGNALS_FILE
        original_fetch = external_signals._fetch_provider_payload
        os.environ["FAKE_SIGNAL_TOKEN"] = "secret"
        seen: dict[str, str] = {}
        try:
            external_signals.EXTERNAL_LIVE_SIGNALS_ENABLED = True
            external_signals.EXTERNAL_LIVE_SIGNALS_FILE = config_file

            def fake_fetch(provider, username):
                seen["url"] = external_signals._expand_value(provider["url"], username)
                seen["auth"] = external_signals._build_headers(provider, username)["Authorization"]
                return {"data": {"live": True, "mpd": "https://example.com/live.mpd"}}

            external_signals._fetch_provider_payload = fake_fetch
            signal = external_signals.find_external_live_signal("example_creator")
        finally:
            external_signals.EXTERNAL_LIVE_SIGNALS_ENABLED = original_enabled
            external_signals.EXTERNAL_LIVE_SIGNALS_FILE = original_file
            external_signals._fetch_provider_payload = original_fetch
            os.environ.pop("FAKE_SIGNAL_TOKEN", None)

    _assert(signal is not None and signal.is_live, "provider externo positivo deveria detectar live")
    _assert(signal.identifier == "https://example.com/live.mpd", "identifier externo nao foi preservado")
    _assert(seen["url"].endswith("/example_creator"), "{username} nao foi expandido na URL")
    _assert(seen["auth"] == "Bearer secret", "variavel de ambiente nao foi expandida no header")


def test_external_signal_provider_network_check_treats_offline_as_ok() -> None:
    import json
    import tempfile

    import live_archive.external_signals as external_signals

    with tempfile.TemporaryDirectory() as tmp:
        config_file = Path(tmp) / "external_live_signals.json"
        config_file.write_text(
            json.dumps(
                {
                    "providers": [
                        {"name": "offline-api", "url": "https://example.com/{username}", "live_paths": ["live"]},
                        {"name": "disabled-api", "url": "https://example.com/disabled", "enabled": False},
                    ]
                }
            ),
            encoding="utf-8",
        )

        original_fetch = external_signals._fetch_provider_payload
        original_file = external_signals.EXTERNAL_LIVE_SIGNALS_FILE
        try:
            external_signals.EXTERNAL_LIVE_SIGNALS_FILE = config_file
            external_signals._fetch_provider_payload = lambda provider, username: {"live": False}
            checks = external_signals.check_external_signal_providers("example_creator")
        finally:
            external_signals._fetch_provider_payload = original_fetch
            external_signals.EXTERNAL_LIVE_SIGNALS_FILE = original_file

    checks_by_name = {check.provider: check for check in checks}
    _assert(checks_by_name["offline-api"].ok is True, "provider offline mas respondendo deve ser OK no doctor")
    _assert(
        checks_by_name["offline-api"].status == "reachable_no_live",
        "provider sem live deve ser diagnosticado como reachable_no_live",
    )
    _assert(checks_by_name["disabled-api"].status == "disabled", "provider disabled deve aparecer como desligado")


def test_doctor_includes_external_signal_network_check() -> None:
    source = Path(__file__).with_name("doctor.py").read_text(encoding="utf-8")
    _assert("_check_external_signals_network" in source, "doctor precisa testar providers externos em --network")
    _assert("check_external_signal_providers" in source, "doctor precisa chamar diagnostico dos providers externos")
    _assert("respondeu JSON valido" in source, "doctor precisa tratar offline como conectividade OK")


def test_doctor_reports_manifest_race_profile() -> None:
    source = Path(__file__).with_name("doctor.py").read_text(encoding="utf-8")
    _assert("MANIFEST_RACE_ENABLED=true e ignorado" in source, "doctor precisa alertar que corrida antiga foi desativada")
    _assert("Resolucao de MPD sequencial" in source, "doctor precisa confirmar resolucao sequencial")


def test_capture_drill_exercises_real_downloader_without_instagram() -> None:
    source = Path(__file__).with_name("capture_drill.py").read_text(encoding="utf-8")
    _assert("ThreadingHTTPServer" in source, "capture_drill precisa servir MPD local por HTTP")
    _assert("testsrc2" in source and "manifest.mpd" in source, "capture_drill precisa gerar DASH sintetico")
    _assert(
        "downloader.download_live(" in source and '"capture_drill"' in source,
        "capture_drill precisa chamar downloader real para o alvo sintetico",
    )
    _assert("--keep-output" in source, "capture_drill precisa permitir manter arquivo final sob demanda")
    _assert("downloader.DOWNLOAD_DIR = drill_download_dir" in source, "capture_drill nao deve poluir DOWNLOAD_DIR operacional por padrao")
    _assert("getattr(downloader, \"DUAL_RECORDING_ENABLED\", None)" in source, "capture_drill deve aceitar o perfil de captura atual")
    _assert("YTDLP_DOWNLOADER_ARGS = \"\"" in source, "capture_drill precisa desligar reconnect_at_eof no MPD VOD")
    _assert("upload_to_drive" not in source, "capture_drill nao deve fazer upload")


def test_main_uses_external_signal_before_instagram_polling() -> None:
    import live_archive.broadcast_audit as broadcast_audit
    import live_archive.main as main
    import live_archive.monitor as monitor

    events: list[tuple[str, str | None, str]] = []
    saved: list[tuple[str, str]] = []
    poll_calls: list[str] = []
    original_check_external = main.check_external_live_signal
    original_enqueue = main.enqueue_live_task
    original_validate = main.validate_runtime_configuration
    original_recovery = main.AUTO_RECOVERY_UPLOADS
    original_fbns = main.is_fbns_active
    original_health = main.run_daily_health_check
    original_jitter = main.POLL_JITTER_MAX
    original_running = main.is_already_running
    original_create_lock = main.create_lock
    original_remove_lock = main.remove_lock
    original_monitor_check = monitor.is_user_live
    original_save = broadcast_audit.save_broadcast_id
    try:
        main.check_external_live_signal = lambda target: SimpleNamespace(
            provider="fake-api",
            identifier="https://example.com/live.mpd",
        )
        main.enqueue_live_task = lambda target, live_identifier=None, trigger_source="polling": events.append(
            (target, live_identifier, trigger_source)
        )
        main.validate_runtime_configuration = lambda: []
        main.AUTO_RECOVERY_UPLOADS = False
        main.is_fbns_active = lambda: False
        main.run_daily_health_check = lambda: None
        main.POLL_JITTER_MAX = 0
        main.is_already_running = lambda: False
        main.create_lock = lambda: None
        main.remove_lock = lambda: None
        monitor.is_user_live = lambda target: poll_calls.append(target) or (False, None)
        broadcast_audit.save_broadcast_id = lambda target, identifier: saved.append((target, identifier))

        main.main()
    finally:
        main.check_external_live_signal = original_check_external
        main.enqueue_live_task = original_enqueue
        main.validate_runtime_configuration = original_validate
        main.AUTO_RECOVERY_UPLOADS = original_recovery
        main.is_fbns_active = original_fbns
        main.run_daily_health_check = original_health
        main.POLL_JITTER_MAX = original_jitter
        main.is_already_running = original_running
        main.create_lock = original_create_lock
        main.remove_lock = original_remove_lock
        monitor.is_user_live = original_monitor_check
        broadcast_audit.save_broadcast_id = original_save

    _assert(events, "sinal externo positivo deveria enfileirar gravacao")
    _assert(events[0][1] == "https://example.com/live.mpd", "manifest externo nao chegou na task")
    _assert(events[0][2] == "external:fake-api", "trigger_source externo nao foi preservado")
    _assert(saved == [("example_creator", "https://example.com/live.mpd")], "broadcast externo nao foi auditado")
    _assert(poll_calls == [], "polling Instagram nao deveria rodar depois de sinal externo positivo")


def test_task_identifier_propagation() -> None:
    import live_archive.tasks as tasks

    seen: dict[str, str | None] = {}
    original_inline = tasks.PROCESS_INLINE_DOWNLOADS
    original_process_live_inline = tasks.process_live_inline
    try:
        tasks.PROCESS_INLINE_DOWNLOADS = True
        tasks.process_live_inline = lambda target_user, live_identifier=None, trigger_source="polling": seen.update(
            {"target": target_user, "live_identifier": live_identifier, "trigger_source": trigger_source}
        ) or True
        result = tasks.enqueue_or_run_live_task("example_creator", "12345", trigger_source="fbns")
    finally:
        tasks.PROCESS_INLINE_DOWNLOADS = original_inline
        tasks.process_live_inline = original_process_live_inline

    _assert(result is True, "enqueue inline nao retornou sucesso")
    _assert(
        seen == {"target": "example_creator", "live_identifier": "12345", "trigger_source": "fbns"},
        "live_identifier/trigger_source nao propagou",
    )


def test_ipc_server_propagates_live_identifier() -> None:
    import live_archive.ipc_server as ipc_server

    calls: list[tuple[str, str | None]] = []
    original_enqueue = ipc_server._enqueue_download
    try:
        ipc_server._enqueue_download = lambda target, live_identifier=None, trigger_source="fbns": calls.append(
            (target, live_identifier, trigger_source)
        )
        targets = ipc_server._targets_from_event({"target": "example_creator"})
        for target in targets:
            ipc_server._enqueue_download(target, live_identifier="https://example.com/live.mpd")
    finally:
        ipc_server._enqueue_download = original_enqueue

    _assert(
        calls == [("example_creator", "https://example.com/live.mpd", "fbns")],
        "IPC precisa propagar live_identifier para a task",
    )


def test_pipeline_uses_identifier() -> None:
    import live_archive.tasks as tasks

    calls: list[tuple[str, str | None]] = []
    original_get_manifest = tasks.get_broadcast_manifest_url
    original_notify_started = tasks.notify_live_started
    original_check_disk = tasks.check_disk_space
    original_download = tasks.download_live
    original_upload = tasks.upload_to_drive
    original_notify_upload = tasks.notify_upload_succeeded
    original_quality = tasks.build_recording_quality_report
    original_quality_warning = tasks.notify_recording_quality_warning
    quality_warnings: list[str] = []
    try:
        tasks.get_broadcast_manifest_url = lambda target, live_identifier=None: calls.append(
            (target, live_identifier)
        ) or "https://example.com/live.m3u8"
        tasks.notify_live_started = lambda target: None
        tasks.check_disk_space = lambda: True
        tasks.download_live = lambda target, manifest_url=None, manifest_resolver=None: (
            "selftest.mkv" if manifest_url else None
        )
        tasks.build_recording_quality_report = lambda filepath: SimpleNamespace(
            suspicious=False,
            issues=[],
            telegram_text=lambda username: "ok",
        )
        tasks.notify_recording_quality_warning = lambda target, report: quality_warnings.append(report)
        tasks.upload_to_drive = lambda filepath: True
        tasks.notify_upload_succeeded = lambda target: None
        ok = tasks._run_live_pipeline(
            "example_creator",
            SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None),
            live_identifier="999",
        )
    finally:
        tasks.get_broadcast_manifest_url = original_get_manifest
        tasks.notify_live_started = original_notify_started
        tasks.check_disk_space = original_check_disk
        tasks.download_live = original_download
        tasks.upload_to_drive = original_upload
        tasks.notify_upload_succeeded = original_notify_upload
        tasks.build_recording_quality_report = original_quality
        tasks.notify_recording_quality_warning = original_quality_warning

    _assert(ok is True, "pipeline nao concluiu no selftest")
    _assert(calls == [("example_creator", "999")], "pipeline nao usou live_identifier")
    _assert(quality_warnings == [], "qualidade OK nao deve gerar alerta")


def test_fbns_uses_notification_account_and_never_profile_fallback() -> None:
    import live_archive.tasks as tasks

    manifest_calls: list[tuple[str, str | None]] = []
    downloads: list[tuple[str, str | None, bool]] = []
    original_get_manifest = tasks.get_notification_manifest_url
    original_notify_started = tasks.notify_live_started
    original_check_disk = tasks.check_disk_space
    original_download = tasks.download_live
    original_quality = tasks.build_recording_quality_report
    original_upload = tasks.upload_to_drive
    original_notify_upload = tasks.notify_upload_succeeded
    try:
        tasks.get_notification_manifest_url = lambda target, live_identifier=None: manifest_calls.append((target, live_identifier)) or "https://cdn.example/live.mpd"
        tasks.notify_live_started = lambda target: None
        tasks.check_disk_space = lambda: True
        tasks.download_live = lambda target, manifest_url=None, manifest_resolver=None, allow_profile_fallback=True: downloads.append(
            (target, manifest_url, allow_profile_fallback)
        ) or "selftest.mkv"
        tasks.build_recording_quality_report = lambda filepath: SimpleNamespace(
            suspicious=False,
            issues=[],
            telegram_text=lambda username: "ok",
        )
        tasks.upload_to_drive = lambda filepath: True
        tasks.notify_upload_succeeded = lambda target: None

        ok = tasks._run_live_pipeline(
            "example_creator",
            SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None),
            live_identifier=None,
            trigger_source="fbns",
        )
    finally:
        tasks.get_notification_manifest_url = original_get_manifest
        tasks.notify_live_started = original_notify_started
        tasks.check_disk_space = original_check_disk
        tasks.download_live = original_download
        tasks.build_recording_quality_report = original_quality
        tasks.upload_to_drive = original_upload
        tasks.notify_upload_succeeded = original_notify_upload

    _assert(ok is True, "pipeline FBNS sem identificador deveria concluir no selftest")
    _assert(manifest_calls == [("example_creator", None)], "push deve resolver manifest com a conta de notificacao")
    _assert(
        downloads == [("example_creator", "https://cdn.example/live.mpd", False)],
        "downloader deve usar o manifest e proibir fallback pelo perfil em captura FBNS",
    )


def test_fbns_manifest_failure_stops_without_profile_or_retry() -> None:
    import live_archive.tasks as tasks

    downloads: list[str] = []
    alerts: list[str] = []
    original_get_manifest = tasks.get_notification_manifest_url
    original_notify_started = tasks.notify_live_started
    original_check_disk = tasks.check_disk_space
    original_download = tasks.download_live
    original_failure_alert = tasks.notify_download_failed
    try:
        tasks.get_notification_manifest_url = lambda target, live_identifier=None: None
        tasks.notify_live_started = lambda target: None
        tasks.check_disk_space = lambda: True
        tasks.download_live = lambda *args, **kwargs: downloads.append("called")
        tasks.notify_download_failed = lambda target: alerts.append(target)
        result = tasks._run_live_pipeline(
            "example_creator",
            SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None),
            live_identifier=None,
            trigger_source="fbns",
            notify_failures=False,
        )
    finally:
        tasks.get_notification_manifest_url = original_get_manifest
        tasks.notify_live_started = original_notify_started
        tasks.check_disk_space = original_check_disk
        tasks.download_live = original_download
        tasks.notify_download_failed = original_failure_alert

    _assert(result is False, "manifest ausente no FBNS deve encerrar sem retry")
    _assert(downloads == [], "manifest ausente nao deve chamar downloader/profile")
    _assert(alerts == ["example_creator"], "falha final do evento deve gerar um unico alerta")


def test_pipeline_can_suppress_intermediate_failure_alerts() -> None:
    import live_archive.tasks as tasks

    alerts: list[str] = []
    original_get_manifest = tasks.get_broadcast_manifest_url
    original_notify_started = tasks.notify_live_started
    original_check_disk = tasks.check_disk_space
    original_download = tasks.download_live
    original_notify_download_failed = tasks.notify_download_failed
    try:
        tasks.get_broadcast_manifest_url = lambda target, live_identifier=None: None
        tasks.notify_live_started = lambda target: None
        tasks.check_disk_space = lambda: True
        tasks.download_live = lambda target, manifest_url=None, manifest_resolver=None: None
        tasks.notify_download_failed = lambda target: alerts.append(target)
        try:
            tasks._run_live_pipeline(
                "example_creator",
                SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None),
                notify_failures=False,
            )
        except RuntimeError:
            pass
    finally:
        tasks.get_broadcast_manifest_url = original_get_manifest
        tasks.notify_live_started = original_notify_started
        tasks.check_disk_space = original_check_disk
        tasks.download_live = original_download
        tasks.notify_download_failed = original_notify_download_failed

    _assert(alerts == [], "falha intermediaria nao deve mandar alerta definitivo")


def test_pipeline_warns_on_suspicious_recording_but_uploads() -> None:
    import live_archive.tasks as tasks

    warnings: list[tuple[str, str]] = []
    uploads: list[str] = []
    original_get_manifest = tasks.get_broadcast_manifest_url
    original_notify_started = tasks.notify_live_started
    original_check_disk = tasks.check_disk_space
    original_download = tasks.download_live
    original_quality = tasks.build_recording_quality_report
    original_quality_warning = tasks.notify_recording_quality_warning
    original_upload = tasks.upload_to_drive
    original_notify_upload = tasks.notify_upload_succeeded
    try:
        tasks.get_broadcast_manifest_url = lambda target, live_identifier=None: "https://example.com/live.mpd"
        tasks.notify_live_started = lambda target: None
        tasks.check_disk_space = lambda: True
        tasks.download_live = lambda target, manifest_url=None, manifest_resolver=None: "/data/downloads/live.mkv"
        tasks.build_recording_quality_report = lambda filepath: SimpleNamespace(
            suspicious=True,
            issues=["bitrate final baixo"],
            telegram_text=lambda username: "RELATORIO FAKE",
        )
        tasks.notify_recording_quality_warning = lambda target, report: warnings.append((target, report))
        tasks.upload_to_drive = lambda filepath: uploads.append(filepath) or True
        tasks.notify_upload_succeeded = lambda target: None

        ok = tasks._run_live_pipeline(
            "example_creator",
            SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None),
        )
    finally:
        tasks.get_broadcast_manifest_url = original_get_manifest
        tasks.notify_live_started = original_notify_started
        tasks.check_disk_space = original_check_disk
        tasks.download_live = original_download
        tasks.build_recording_quality_report = original_quality
        tasks.notify_recording_quality_warning = original_quality_warning
        tasks.upload_to_drive = original_upload
        tasks.notify_upload_succeeded = original_notify_upload

    _assert(ok is True, "pipeline deve concluir mesmo com alerta de qualidade")
    _assert(warnings == [("example_creator", "RELATORIO FAKE")], "gravacao suspeita deve alertar Telegram")
    _assert(uploads == ["/data/downloads/live.mkv"], "upload deve continuar mesmo com qualidade suspeita")


def test_pipeline_does_not_retry_after_successful_upload_state_failure() -> None:
    import live_archive.operational_state as operational_state
    import live_archive.tasks as tasks

    uploads: list[str] = []
    warnings: list[str] = []
    original_get_manifest = tasks.get_broadcast_manifest_url
    original_notify_started = tasks.notify_live_started
    original_check_disk = tasks.check_disk_space
    original_download = tasks.download_live
    original_quality = tasks.build_recording_quality_report
    original_upload = tasks.upload_to_drive
    original_notify_upload = tasks.notify_upload_succeeded
    original_update_state = operational_state.update_runtime_state
    try:
        tasks.get_broadcast_manifest_url = lambda target, live_identifier=None: "https://example.com/live.mpd"
        tasks.notify_live_started = lambda target: None
        tasks.check_disk_space = lambda: True
        tasks.download_live = lambda target, manifest_url=None, manifest_resolver=None: "/data/downloads/live.mkv"
        tasks.build_recording_quality_report = lambda filepath: SimpleNamespace(
            suspicious=False,
            issues=[],
            telegram_text=lambda username: "ok",
        )
        tasks.upload_to_drive = lambda filepath: uploads.append(filepath) or True
        tasks.notify_upload_succeeded = lambda target: (_ for _ in ()).throw(RuntimeError("telegram fora"))
        operational_state.update_runtime_state = lambda **kwargs: (_ for _ in ()).throw(RuntimeError("estado fora"))

        ok = tasks._run_live_pipeline(
            "example_creator",
            SimpleNamespace(
                info=lambda *a, **k: None,
                warning=lambda msg, *args, **kwargs: warnings.append(msg % args if args else msg),
                error=lambda *a, **k: None,
            ),
        )
    finally:
        tasks.get_broadcast_manifest_url = original_get_manifest
        tasks.notify_live_started = original_notify_started
        tasks.check_disk_space = original_check_disk
        tasks.download_live = original_download
        tasks.build_recording_quality_report = original_quality
        tasks.upload_to_drive = original_upload
        tasks.notify_upload_succeeded = original_notify_upload
        operational_state.update_runtime_state = original_update_state

    _assert(ok is True, "falha pos-upload nao pode transformar a task em retry")
    _assert(uploads == ["/data/downloads/live.mkv"], "arquivo deve ser enviado uma unica vez")
    _assert(any("estado operacional" in warning for warning in warnings), "falha de estado deve virar warning")
    _assert(any("alerta de sucesso" in warning for warning in warnings), "falha de Telegram deve virar warning")


def test_upload_retries_same_recording_file() -> None:
    import live_archive.tasks as tasks

    attempts: list[str] = []
    original_upload = tasks.upload_to_drive
    original_sleep = tasks.time.sleep
    original_attempts = tasks.UPLOAD_RETRY_ATTEMPTS
    original_sleep_seconds = tasks.UPLOAD_RETRY_SLEEP_SECONDS
    try:
        tasks.UPLOAD_RETRY_ATTEMPTS = 3
        tasks.UPLOAD_RETRY_SLEEP_SECONDS = 0
        tasks.time.sleep = lambda seconds: None
        tasks.upload_to_drive = lambda filepath: attempts.append(filepath) or len(attempts) >= 2

        ok = tasks._upload_with_retries(
            "selftest.mkv",
            SimpleNamespace(warning=lambda *a, **k: None),
        )
    finally:
        tasks.upload_to_drive = original_upload
        tasks.time.sleep = original_sleep
        tasks.UPLOAD_RETRY_ATTEMPTS = original_attempts
        tasks.UPLOAD_RETRY_SLEEP_SECONDS = original_sleep_seconds

    _assert(ok is True, "upload deveria recuperar apos falha temporaria")
    _assert(attempts == ["selftest.mkv", "selftest.mkv"], "upload precisa retryar o mesmo arquivo local")


def test_uploader_discovers_recording_diagnostics() -> None:
    import tempfile
    from pathlib import Path

    import live_archive.uploader as uploader

    with tempfile.TemporaryDirectory() as tmp:
        video = Path(tmp) / "live_archive_live_2026-07-05_02-00-00.mkv"
        video.write_bytes(b"video")
        expected = [
            Path(str(video) + ".health.json"),
            video.with_suffix(".mpd"),
            video.with_suffix(".mpd.analysis.json"),
            video.with_suffix(".ytdlp.log"),
            video.with_suffix(".secondary-ffmpeg.log"),
            video.with_suffix(".progress.json"),
        ]
        for path in expected:
            path.write_text("diagnostic", encoding="utf-8")

        found = uploader.related_diagnostic_files(video)

    _assert([path.name for path in found] == [path.name for path in expected], "sidecars esperados nao foram encontrados")


def test_uploader_sends_diagnostics_to_drive_subfolder() -> None:
    from unittest.mock import patch
    import tempfile
    from pathlib import Path

    import live_archive.uploader as uploader

    calls: list[tuple[str, str]] = []
    original_copy = uploader._rclone_copy
    try:
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "live.mkv"
            video.write_bytes(b"video")
            Path(str(video) + ".health.json").write_text("{}", encoding="utf-8")
            video.with_suffix(".mpd.analysis.json").write_text("{}", encoding="utf-8")
            video.with_suffix(".progress.json").write_text("{}", encoding="utf-8")

            uploader._rclone_copy = lambda filepath, destination, timeout=3600: calls.append(
                (Path(filepath).name, destination)
            ) or True
            with patch.dict(os.environ, {"UPLOAD_DIAGNOSTICS": "true"}):
                uploaded = uploader.upload_diagnostic_files(video)
    finally:
        uploader._rclone_copy = original_copy

    _assert(uploaded == 3, "deveria enviar todos os diagnosticos existentes")
    _assert(all(destination.endswith("/diagnostics") for _, destination in calls), "diagnosticos devem ir para subpasta")


def test_uploader_reuses_existing_remote_recording() -> None:
    import tempfile
    from pathlib import Path

    import live_archive.uploader as uploader

    copied: list[str] = []
    marked: list[str] = []
    original_exists = uploader._remote_file_matches
    original_copy = uploader._rclone_copy
    original_diagnostics = uploader.upload_diagnostic_files
    original_mark = uploader.mark_upload_confirmed
    try:
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "live.mkv"
            video.write_bytes(b"video")
            uploader._remote_file_matches = lambda destination, filepath, digest: True
            uploader._rclone_copy = lambda filepath, destination, timeout=3600: copied.append(str(filepath)) or True
            uploader.upload_diagnostic_files = lambda filepath: 0
            uploader.mark_upload_confirmed = lambda filepath, destination, **kwargs: marked.append(str(filepath)) or Path(str(filepath) + ".upload.json")
            ok = uploader.upload_to_drive(video)
    finally:
        uploader._remote_file_matches = original_exists
        uploader._rclone_copy = original_copy
        uploader.upload_diagnostic_files = original_diagnostics
        uploader.mark_upload_confirmed = original_mark

    _assert(ok is True, "arquivo existente no Drive deveria ser confirmado")
    _assert(copied == [], "arquivo existente nao deve ser reenviado")
    _assert(marked == [str(video)], "arquivo existente deve receber metadata local")


def test_recovery_uploads_only_valid_media() -> None:
    import tempfile
    from pathlib import Path

    import live_archive.recovery as recovery

    uploaded: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        valid = tmpdir / "ok.mkv"
        invalid = tmpdir / "bad.mkv"
        raw = tmpdir / "live.raw.mkv"
        part = tmpdir / "live.mp4.part"
        drill = tmpdir / "capture_drill_live_2026-01-01_00-00-00.mkv"
        valid.write_bytes(b"valid")
        invalid.write_bytes(b"invalid")
        raw.write_bytes(b"raw")
        part.write_bytes(b"partial")
        drill.write_bytes(b"valid drill")

        original_download_dir = recovery.DOWNLOAD_DIR
        original_is_valid = recovery.is_valid_media_file
        original_upload = recovery.upload_to_drive
        try:
            recovery.DOWNLOAD_DIR = tmpdir
            recovery.is_valid_media_file = lambda path: Path(path).name in {"ok.mkv", drill.name}
            recovery.upload_to_drive = lambda path: uploaded.append(Path(path).name) or True
            pending = recovery.iter_pending_recordings()
            invalid_items = recovery.iter_invalid_recordings()
            count = recovery.upload_pending_recordings(notify=False)
        finally:
            recovery.DOWNLOAD_DIR = original_download_dir
            recovery.is_valid_media_file = original_is_valid
            recovery.upload_to_drive = original_upload

    _assert([p.name for p in pending] == ["ok.mkv"], "recovery pendente deve listar apenas midia valida real, sem drill")
    _assert([p.name for p in invalid_items] == ["bad.mkv"], "recovery deve separar midia invalida/corrompida")
    _assert(count == 1, "recovery deveria enviar apenas uma midia valida")
    _assert(uploaded == ["ok.mkv"], "recovery enviou arquivo errado")


def test_part_recovery_preserves_container_suffix() -> None:
    import tempfile
    from pathlib import Path

    import live_archive.downloader as downloader

    captured: list[list[str]] = []

    class FakeResult:
        returncode = 1
        stderr = "fake failure"

    with tempfile.TemporaryDirectory() as tmp:
        part_file = Path(tmp) / "live.mkv.part"
        part_file.write_bytes(b"partial")

        original_run = downloader.subprocess.run
        try:
            downloader.subprocess.run = lambda cmd, **kwargs: captured.append(cmd) or FakeResult()
            downloader._recover_part_file(part_file)
        finally:
            downloader.subprocess.run = original_run

    _assert(captured, "recovery deveria chamar ffmpeg")
    _assert(
        captured[0][-1].endswith("live.mkv"),
        "recovery de .mkv.part deve gerar .mkv, nao .mkv.mp4",
    )


def test_invalid_download_artifacts_are_quarantined() -> None:
    import tempfile
    from pathlib import Path

    import live_archive.downloader as downloader

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        invalid = tmpdir / "user_live_2026-01-01_00-00-00.mkv"
        invalid.write_bytes(b"")

        original_dir = downloader.DOWNLOAD_DIR
        try:
            downloader.DOWNLOAD_DIR = tmpdir
            downloader._quarantine_invalid_artifacts("user", "2026-01-01_00-00-00")
        finally:
            downloader.DOWNLOAD_DIR = original_dir

        _assert(not invalid.exists(), "arquivo invalido nao deve ficar na raiz de downloads")
        quarantined = list((tmpdir / "failed").glob("*.invalid*"))
        _assert(len(quarantined) == 1, "arquivo invalido deve ir para downloads/failed")


def test_find_download_result_ignores_diagnostic_sidecars() -> None:
    import tempfile
    from pathlib import Path

    import live_archive.downloader as downloader

    probed: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        prefix = "user_live_2026-01-01_00-00-00"
        media = tmpdir / f"{prefix}.mkv"
        media.write_bytes(b"media")
        for suffix in (".mpd", ".mpd.analysis.json", ".progress.json", ".ytdlp.log"):
            (tmpdir / f"{prefix}{suffix}").write_text("diagnostic", encoding="utf-8")

        original_dir = downloader.DOWNLOAD_DIR
        original_probe = downloader._is_valid_media_file
        try:
            downloader.DOWNLOAD_DIR = tmpdir
            downloader._is_valid_media_file = lambda path: probed.append(Path(path).name) or True
            result = downloader._find_download_result("user", "2026-01-01_00-00-00")
        finally:
            downloader.DOWNLOAD_DIR = original_dir
            downloader._is_valid_media_file = original_probe

    _assert(result == media, "deveria encontrar apenas arquivo de midia")
    _assert(probed == [media.name], "diagnosticos nao devem ser enviados ao ffprobe")


def test_ytdlp_command_uses_ffmpeg_reconnect_args() -> None:
    import tempfile
    from pathlib import Path

    import live_archive.downloader as downloader

    captured: list[list[str]] = []

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)

        original_dir = downloader.DOWNLOAD_DIR
        original_args = downloader.YTDLP_DOWNLOADER_ARGS
        original_probe = downloader._is_valid_media_file
        original_finalize = downloader.finalize_recording
        original_run_ytdlp = downloader._run_ytdlp

        def fake_run_ytdlp(cmd, debug_log_path=None, **kwargs):
            captured.append(cmd)
            output_template = Path(cmd[cmd.index("-o") + 1])
            output_path = Path(str(output_template).replace("%(ext)s", "mkv"))
            output_path.write_bytes(b"raw")
            return True

        def fake_finalize(source, output, replace=False):
            output = Path(output)
            output.write_bytes(b"final")
            return output

        try:
            downloader.DOWNLOAD_DIR = tmpdir
            downloader.YTDLP_DOWNLOADER_ARGS = "ffmpeg_i:-reconnect 1 -reconnect_streamed 1"
            downloader._is_valid_media_file = lambda path: False
            downloader.finalize_recording = fake_finalize
            downloader._run_ytdlp = fake_run_ytdlp
            result = downloader.download_live("example_creator")
        finally:
            downloader.DOWNLOAD_DIR = original_dir
            downloader.YTDLP_DOWNLOADER_ARGS = original_args
            downloader._is_valid_media_file = original_probe
            downloader.finalize_recording = original_finalize
            downloader._run_ytdlp = original_run_ytdlp

    _assert(result and result.endswith(".mkv"), "download deveria finalizar arquivo fake")
    _assert(captured, "yt-dlp deveria ser chamado")
    cmd = captured[0]
    _assert("--downloader-args" in cmd, "yt-dlp precisa receber --downloader-args")
    _assert(
        "ffmpeg_i:-reconnect 1 -reconnect_streamed 1" in cmd,
        "argumentos de reconexao do ffmpeg nao foram propagados",
    )


def test_ytdlp_watchdog_stops_stalled_process() -> None:
    import sys
    import tempfile
    from pathlib import Path

    import live_archive.downloader as downloader

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        original_timeout = downloader.YTDLP_STALL_TIMEOUT_SECONDS
        original_check = downloader.YTDLP_STALL_CHECK_SECONDS
        started = time.monotonic()
        try:
            downloader.YTDLP_STALL_TIMEOUT_SECONDS = 1
            downloader.YTDLP_STALL_CHECK_SECONDS = 1
            ok = downloader._run_ytdlp(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                debug_log_path=tmpdir / "yt.log",
                watch_dir=tmpdir,
                watch_prefix="live",
            )
        finally:
            downloader.YTDLP_STALL_TIMEOUT_SECONDS = original_timeout
            downloader.YTDLP_STALL_CHECK_SECONDS = original_check

    elapsed = time.monotonic() - started
    _assert(ok is False, "watchdog deve falhar processo sem progresso de midia")
    _assert(elapsed < 8, "watchdog nao pode esperar o processo travado terminar naturalmente")


def test_ffmpeg_watchdog_preserves_growing_file_when_media_time_stalls() -> None:
    import json
    import sys
    import tempfile
    from pathlib import Path

    import live_archive.downloader as downloader

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        media_path = tmpdir / "live.raw.mkv"
        ffmpeg_progress = tmpdir / "live.ffmpeg-progress.txt"
        report_path = tmpdir / "live.progress.json"
        script = (
            "from pathlib import Path; import sys,time; "
            "media=Path(sys.argv[1]); progress=Path(sys.argv[2]); "
            "media.write_bytes(b'x'*1024); "
            "progress.write_text('out_time_us=1000000'+chr(10)+'progress=continue'+chr(10)); "
            "exec('for _ in range(12):\\n time.sleep(0.25)\\n with media.open(\"ab\") as f: f.write(b\"x\"*1024)')"
        )
        original_timeout = downloader.YTDLP_STALL_TIMEOUT_SECONDS
        original_check = downloader.YTDLP_STALL_CHECK_SECONDS
        started = time.monotonic()
        try:
            downloader.YTDLP_STALL_TIMEOUT_SECONDS = 2
            downloader.YTDLP_STALL_CHECK_SECONDS = 1
            ok = downloader._run_ffmpeg_direct(
                [sys.executable, "-c", script, str(media_path), str(ffmpeg_progress)],
                debug_log_path=tmpdir / "ffmpeg.log",
                watch_dir=tmpdir,
                watch_prefix="live",
                progress_path=report_path,
                ffmpeg_progress_path=ffmpeg_progress,
            )
        finally:
            downloader.YTDLP_STALL_TIMEOUT_SECONDS = original_timeout
            downloader.YTDLP_STALL_CHECK_SECONDS = original_check

        elapsed = time.monotonic() - started
        payload = json.loads(report_path.read_text(encoding="utf-8"))

    _assert(ok is True, "watchdog deve preservar captura enquanto o arquivo cresce")
    _assert(elapsed < 8, "processo fake deve terminar naturalmente")
    _assert(payload.get("stalled") is not True, "timestamps parados nao bastam para encerrar a captura")
    _assert(payload.get("ffmpeg_media_time_us") == 1_000_000, "relatorio deve registrar tempo de midia")
    _assert(
        any("arquivo continua crescendo" in warning.get("message", "") for warning in payload.get("warnings", [])),
        "relatorio deve registrar divergencia entre crescimento do arquivo e timestamps",
    )


def test_ytdlp_writes_progress_report_and_low_bitrate_warning() -> None:
    import json
    import sys
    import tempfile
    from pathlib import Path

    import live_archive.downloader as downloader

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        progress_path = tmpdir / "live.progress.json"
        media_path = tmpdir / "live.raw.mkv"
        script = (
            "from pathlib import Path; import sys, time; "
            "Path(sys.argv[1]).write_bytes(b'x' * 1024); "
            "time.sleep(3)"
        )

        original_timeout = downloader.YTDLP_STALL_TIMEOUT_SECONDS
        original_check = downloader.YTDLP_STALL_CHECK_SECONDS
        original_warn_after = downloader.RECORDING_PROGRESS_WARN_AFTER_SECONDS
        original_min_kbps = downloader.RECORDING_PROGRESS_MIN_KBPS
        try:
            downloader.YTDLP_STALL_TIMEOUT_SECONDS = 0
            downloader.YTDLP_STALL_CHECK_SECONDS = 1
            downloader.RECORDING_PROGRESS_WARN_AFTER_SECONDS = 1
            downloader.RECORDING_PROGRESS_MIN_KBPS = 1000
            ok = downloader._run_ytdlp(
                [sys.executable, "-c", script, str(media_path)],
                debug_log_path=tmpdir / "yt.log",
                watch_dir=tmpdir,
                watch_prefix="live",
                progress_path=progress_path,
            )
        finally:
            downloader.YTDLP_STALL_TIMEOUT_SECONDS = original_timeout
            downloader.YTDLP_STALL_CHECK_SECONDS = original_check
            downloader.RECORDING_PROGRESS_WARN_AFTER_SECONDS = original_warn_after
            downloader.RECORDING_PROGRESS_MIN_KBPS = original_min_kbps

        payload = json.loads(progress_path.read_text(encoding="utf-8"))

    _assert(ok is True, "processo fake deveria terminar com sucesso")
    _assert(payload["samples"], "progress.json precisa conter amostras")
    _assert(payload["warnings"], "progress.json deveria alertar taxa baixa")
    _assert(payload["returncode"] == 0, "progress.json precisa registrar returncode")


def test_manifest_download_uses_single_direct_ffmpeg_capture() -> None:
    import tempfile
    from pathlib import Path

    import live_archive.downloader as downloader

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        ffmpeg_commands: list[list[str]] = []
        ytdlp_calls: list[list[str]] = []

        original_dir = downloader.DOWNLOAD_DIR
        original_start_secondary = downloader._start_secondary_ffmpeg_recorder
        original_run_ffmpeg = downloader._run_ffmpeg_direct
        original_run_ytdlp = downloader._run_ytdlp
        original_finalize = downloader.finalize_recording
        original_probe = downloader._is_valid_media_file
        original_save_manifest = downloader._save_manifest_snapshot
        original_select_streams = downloader._select_manifest_streams
        original_segment_capture = downloader.DASH_SEGMENT_CAPTURE_ENABLED

        def fake_run_ffmpeg(cmd, debug_log_path=None, **kwargs):
            ffmpeg_commands.append(cmd)
            Path(cmd[-1]).write_bytes(b"direct raw")
            return True

        def fake_finalize(source, output, replace=False):
            output = Path(output)
            output.write_bytes(b"direct final")
            return output

        try:
            downloader.DOWNLOAD_DIR = tmpdir
            downloader._select_manifest_streams = lambda url: (None, None)
            downloader.DASH_SEGMENT_CAPTURE_ENABLED = False
            downloader._start_secondary_ffmpeg_recorder = lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("gravador secundario nao deve iniciar no perfil recomendado")
            )
            downloader._run_ffmpeg_direct = fake_run_ffmpeg
            downloader._run_ytdlp = lambda cmd, debug_log_path=None, **kwargs: ytdlp_calls.append(cmd) or True
            downloader.finalize_recording = fake_finalize
            downloader._is_valid_media_file = lambda path: True
            downloader._save_manifest_snapshot = lambda manifest_url, destination: destination.write_text("mpd")

            result = downloader.download_live("example_creator", manifest_url="https://example.com/live.mpd")

            final_path = Path(result or "")
            _assert(result and result.endswith(".mkv"), "captura direta deveria retornar arquivo final")
            _assert(final_path.read_bytes() == b"direct final", "arquivo final deve vir do ffmpeg direto")
            _assert(ytdlp_calls == [], "manifest direto nao deve chamar yt-dlp")
            _assert(len(ffmpeg_commands) == 1, "manifest direto deve abrir um unico ffmpeg")
            cmd = ffmpeg_commands[0]
            _assert(cmd.count("-i") == 1, "ffmpeg direto deve ler o MPD uma unica vez")
            _assert("0:v:0" in cmd and "0:a:0?" in cmd, "ffmpeg direto deve mapear uma trilha de video e uma de audio")
            _assert("-progress" in cmd and "-stats_period" in cmd, "ffmpeg direto deve expor progresso de tempo de midia")
            _assert("-reconnect_at_eof" not in cmd, "ffmpeg direto nao deve reconectar no EOF da live")
        finally:
            downloader.DOWNLOAD_DIR = original_dir
            downloader._start_secondary_ffmpeg_recorder = original_start_secondary
            downloader._run_ffmpeg_direct = original_run_ffmpeg
            downloader._run_ytdlp = original_run_ytdlp
            downloader.finalize_recording = original_finalize
            downloader._is_valid_media_file = original_probe
            downloader._save_manifest_snapshot = original_save_manifest
            downloader._select_manifest_streams = original_select_streams
            downloader.DASH_SEGMENT_CAPTURE_ENABLED = original_segment_capture


def test_profile_download_resolves_manifest_before_ytdlp_fallback() -> None:
    import tempfile
    from pathlib import Path

    import live_archive.downloader as downloader

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        resolver_calls: list[str] = []
        ffmpeg_calls: list[list[str]] = []
        ytdlp_calls: list[list[str]] = []

        original_dir = downloader.DOWNLOAD_DIR
        original_run_ffmpeg = downloader._run_ffmpeg_direct
        original_run_ytdlp = downloader._run_ytdlp
        original_save_manifest = downloader._save_manifest_snapshot
        original_finalize = downloader.finalize_recording
        original_probe = downloader._is_valid_media_file
        original_segment_capture = downloader.DASH_SEGMENT_CAPTURE_ENABLED

        def resolver():
            resolver_calls.append("called")
            return "https://example.com/live.mpd"

        def fake_run_ffmpeg(cmd, debug_log_path=None, **kwargs):
            ffmpeg_calls.append(cmd)
            Path(cmd[-1]).write_bytes(b"direct raw")
            return True

        def fake_finalize(source, output, replace=False):
            output = Path(output)
            output.write_bytes(b"direct final")
            return output

        try:
            downloader.DOWNLOAD_DIR = tmpdir
            downloader._run_ffmpeg_direct = fake_run_ffmpeg
            downloader._run_ytdlp = lambda cmd, debug_log_path=None, **kwargs: ytdlp_calls.append(cmd) or True
            downloader._save_manifest_snapshot = lambda manifest_url, destination: destination.write_text("mpd")
            downloader.DASH_SEGMENT_CAPTURE_ENABLED = False
            downloader.finalize_recording = fake_finalize
            downloader._is_valid_media_file = lambda path: True

            result = downloader.download_live("example_creator", manifest_resolver=resolver)

            _assert(resolver_calls == ["called"], "resolver de manifest deve rodar antes do fallback")
            _assert(ffmpeg_calls, "manifest resolvido deve iniciar ffmpeg direto")
            _assert(ytdlp_calls == [], "resolver com MPD valido nao deve cair no yt-dlp")
            _assert(Path(result or "").read_bytes() == b"direct final", "resultado deve vir da captura direta")
        finally:
            downloader.DOWNLOAD_DIR = original_dir
            downloader._run_ffmpeg_direct = original_run_ffmpeg
            downloader._run_ytdlp = original_run_ytdlp
            downloader._save_manifest_snapshot = original_save_manifest
            downloader.finalize_recording = original_finalize
            downloader._is_valid_media_file = original_probe
            downloader.DASH_SEGMENT_CAPTURE_ENABLED = original_segment_capture


def test_secondary_recorder_logs_without_pipe_backpressure() -> None:
    source = Path(__file__).with_name("downloader.py").read_text(encoding="utf-8")
    _assert(
        "stdout=subprocess.PIPE" not in source,
        "gravador secundario nao deve usar PIPE; isso pode travar ffmpeg se o log crescer",
    )
    _assert(
        "stderr=subprocess.STDOUT" in source,
        "gravador secundario deve persistir stdout/stderr direto em arquivo de log",
    )


def test_mpd_analysis_extracts_best_video_representation() -> None:
    from live_archive.manifest_analyzer import analyze_mpd_text

    mpd = """<?xml version="1.0" encoding="UTF-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic" minimumUpdatePeriod="PT2S">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4" codecs="avc1.64001f">
      <Representation id="v-hd" bandwidth="350000" width="1920" height="1080" frameRate="30" />
      <Representation id="v-high-bandwidth" bandwidth="1600000" width="1280" height="720" frameRate="30" />
    </AdaptationSet>
    <AdaptationSet contentType="audio" mimeType="audio/mp4" codecs="mp4a.40.2">
      <Representation id="a1" bandwidth="96000" />
    </AdaptationSet>
  </Period>
</MPD>
"""
    analysis = analyze_mpd_text(mpd)
    best_video = analysis["best_video"]
    _assert(analysis["video_representation_count"] == 2, "analise MPD precisa contar representacoes de video")
    _assert(best_video["id"] == "v-high-bandwidth", "analise MPD precisa escolher a representacao de maior banda")
    _assert(best_video["height"] == 720, "representacao de maior banda deve preservar a altura real")
    _assert(best_video["bandwidth_kbps"] == 1600, "melhor representacao deve preservar bitrate estimado")


def test_recording_quality_flags_low_bitrate_against_manifest() -> None:
    import json
    import tempfile
    from pathlib import Path

    import live_archive.recording_quality as recording_quality

    class FakeValidation:
        valid = True
        duration = 60.0
        issues: list[str] = []

    class FakeQuality:
        validation = FakeValidation()
        bitrate_kbps = 200.0
        video_bitrate_kbps = 200.0
        video_gap_count = 0
        video_max_gap_seconds = 0.0

    with tempfile.TemporaryDirectory() as tmp:
        media_path = Path(tmp) / "live.mkv"
        media_path.write_bytes(b"fake-media")
        media_path.with_suffix(".mpd.analysis.json").write_text(
            json.dumps({"best_video": {"bandwidth_kbps": 1600}}),
            encoding="utf-8",
        )

        original_analyze = recording_quality.analyze_media_quality
        original_min_bitrate = recording_quality.QUALITY_WARN_MIN_BITRATE_KBPS
        original_ratio = recording_quality.QUALITY_WARN_MANIFEST_BITRATE_RATIO
        try:
            recording_quality.analyze_media_quality = lambda filepath: FakeQuality()
            recording_quality.QUALITY_WARN_MIN_BITRATE_KBPS = 100
            recording_quality.QUALITY_WARN_MANIFEST_BITRATE_RATIO = 0.35
            report = recording_quality.build_recording_quality_report(media_path)
        finally:
            recording_quality.analyze_media_quality = original_analyze
            recording_quality.QUALITY_WARN_MIN_BITRATE_KBPS = original_min_bitrate
            recording_quality.QUALITY_WARN_MANIFEST_BITRATE_RATIO = original_ratio

    _assert(report.suspicious is True, "bitrate muito abaixo do MPD deve marcar gravacao como suspeita")
    _assert(
        any("representacao de maior banda no MPD" in issue for issue in report.issues),
        "relatorio precisa explicar diferenca entre bitrate de video e banda do MPD",
    )


def test_finalizer_preserves_audio_by_default() -> None:
    import tempfile
    from pathlib import Path

    import live_archive.media_finalizer as media_finalizer

    captured: list[list[str]] = []

    class FakeResult:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        source = tmpdir / "live.raw.mkv"
        output = tmpdir / "live.mkv"
        source.write_bytes(b"raw")

        original_run = media_finalizer.subprocess.run

        def fake_run(cmd, **kwargs):
            captured.append(cmd)
            if cmd[0] == "ffmpeg":
                Path(cmd[-1]).write_bytes(b"fixed")
                return FakeResult(stderr="ok")
            if "-show_packets" in cmd:
                return FakeResult(stdout="")
            return FakeResult(stdout='{"format":{"duration":"12.5"},"streams":[]}')

        try:
            media_finalizer.subprocess.run = fake_run
            repaired = media_finalizer.finalize_recording(source, output)
        finally:
            media_finalizer.subprocess.run = original_run

    _assert(repaired == output, "finalizer deveria retornar arquivo final")
    ffmpeg_cmd = captured[0]
    _assert("-fflags" in ffmpeg_cmd and "+genpts+igndts" in ffmpeg_cmd, "finalizer precisa corrigir timestamps")
    _assert("-c:v" in ffmpeg_cmd and "copy" in ffmpeg_cmd, "finalizer nao deve reencodar video")
    _assert(
        "-c:a" in ffmpeg_cmd and ffmpeg_cmd[ffmpeg_cmd.index("-c:a") + 1] == "copy",
        "finalizer precisa preservar a trilha de audio por padrao",
    )
    _assert("-af" not in ffmpeg_cmd, "reparo de audio nao deve ser aplicado por padrao")


def test_finalizer_preserves_original_when_replace_fails() -> None:
    import tempfile
    from pathlib import Path

    import live_archive.media_finalizer as media_finalizer

    class FakeResult:
        returncode = 1
        stdout = ""
        stderr = "fake failure"

    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "live.mkv"
        source.write_bytes(b"original")
        original_run = media_finalizer.subprocess.run
        try:
            media_finalizer.subprocess.run = lambda cmd, **kwargs: FakeResult()
            repaired = media_finalizer.finalize_recording(source, replace=True)
        finally:
            media_finalizer.subprocess.run = original_run

        _assert(repaired is None, "finalizer deve falhar quando ffmpeg falha")
        _assert(source.read_bytes() == b"original", "replace nao pode corromper/substituir original em falha")


def test_pipeline_does_not_upload_when_download_finalization_fails() -> None:
    import live_archive.tasks as tasks

    uploaded: list[str] = []
    original_get_manifest = tasks.get_broadcast_manifest_url
    original_notify_started = tasks.notify_live_started
    original_check_disk = tasks.check_disk_space
    original_download = tasks.download_live
    original_upload = tasks.upload_to_drive
    try:
        tasks.get_broadcast_manifest_url = lambda target, live_identifier=None: "https://example.com/live.mpd"
        tasks.notify_live_started = lambda target: None
        tasks.check_disk_space = lambda: True
        tasks.download_live = lambda target, manifest_url=None, manifest_resolver=None: None
        tasks.upload_to_drive = lambda filepath: uploaded.append(filepath) or True
        try:
            tasks._run_live_pipeline(
                "example_creator",
                SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None),
                notify_failures=False,
            )
        except RuntimeError:
            pass
    finally:
        tasks.get_broadcast_manifest_url = original_get_manifest
        tasks.notify_live_started = original_notify_started
        tasks.check_disk_space = original_check_disk
        tasks.download_live = original_download
        tasks.upload_to_drive = original_upload

    _assert(uploaded == [], "upload nao pode rodar quando download/finalizacao falha")


def test_loop_interval_counts_from_iteration_start() -> None:
    import live_archive.main as main_module

    original_interval = main_module.POLL_INTERVAL
    try:
        main_module.POLL_INTERVAL = 120
        _assert(
            main_module.loop_sleep_seconds(iteration_started_at=1000.0, now=1090.0) == 30,
            "loop deve descontar o tempo gasto na rodada antes de dormir",
        )
        _assert(
            main_module.loop_sleep_seconds(iteration_started_at=1000.0, now=1130.0) == 0,
            "loop nao deve adicionar atraso extra se a rodada ja passou do intervalo",
        )
    finally:
        main_module.POLL_INTERVAL = original_interval


def test_legacy_lock_with_current_pid_is_stale() -> None:
    import tempfile
    from pathlib import Path

    import live_archive.main as main

    with tempfile.TemporaryDirectory() as tmp:
        lock_file = Path(tmp) / "live_archive_ripper.lock"
        lock_file.write_text(str(os.getpid()), encoding="utf-8")

        original_lock_file = main.LOCK_FILE
        try:
            main.LOCK_FILE = lock_file
            _assert(main.is_already_running() is False, "lock legado com PID atual precisa ser tratado como stale")
        finally:
            main.LOCK_FILE = original_lock_file

        _assert(not lock_file.exists(), "lock legado stale precisa ser removido")


def test_legacy_recording_lock_expires_quickly() -> None:
    import tempfile
    from pathlib import Path

    import live_archive.tasks as tasks

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        lock_file = tmpdir / "recording_example_creator.lock"
        lock_file.write_text(f"pid={os.getpid()}\ntarget=example_creator\nstarted_at=1\n", encoding="utf-8")
        old_time = time.time() - 700
        os.utime(lock_file, (old_time, old_time))

        original_log_dir = tasks.LOG_DIR
        try:
            tasks.LOG_DIR = tmpdir
            lock_path = tasks._acquire_recording_lock(
                "example_creator",
                SimpleNamespace(warning=lambda *a, **k: None),
            )
        finally:
            tasks.LOG_DIR = original_log_dir

        _assert(lock_path == lock_file, "lock legado velho nao pode bloquear nova gravacao")
        payload = lock_file.read_text(encoding="utf-8")
        _assert("start_time" in payload, "novo lock de gravacao precisa ter identidade segura do processo")


def test_compose_dashboard_has_ipc_socket() -> None:
    compose = Path("docker-compose.yml")
    if not compose.exists():
        return

    text = compose.read_text(encoding="utf-8")
    dashboard_block = text.split("  dashboard:", 1)[1].split("\n  ipc-server:", 1)[0]
    _assert(
        "ipc_sockets:/tmp/ipc" in dashboard_block,
        "dashboard precisa montar ipc_sockets para mostrar status FBNS correto",
    )


def test_fbns_dockerignore_excludes_session() -> None:
    ignore_file = Path(".dockerignore")
    _assert(ignore_file.exists(), "build Python do FBNS precisa usar .dockerignore da raiz")
    source = ignore_file.read_text(encoding="utf-8")
    _assert(
        "data/" in source and "instagram_accounts.json" in source and ".env" in source,
        "build do FBNS nao pode incluir sessoes nem credenciais locais",
    )


def test_fbns_docker_build_is_reproducible() -> None:
    compose = Path("docker-compose.yml").read_text(encoding="utf-8")
    requirements = Path("requirements.txt").read_text(encoding="utf-8")
    block = compose.split("  fbns-listener:", 1)[1].split("\n  celery-worker:", 1)[0]
    _assert("context: ." in block and "dockerfile: Dockerfile" in block, "FBNS deve compartilhar runtime Python testado")
    _assert('command: ["python", "-m", "live_archive.fbns_listener.listener"]' in block, "Compose deve iniciar o FBNS Python")
    _assert(re.search(r"(?m)^instagrapi==[0-9.]+", requirements), "instagrapi precisa estar travado no lock")
    _assert(re.search(r"(?m)^curl-adapter==[0-9.]+", requirements), "transporte curl precisa estar travado no lock")
    _assert("--require-hashes -r /app/requirements.txt" in Path("Dockerfile").read_text(encoding="utf-8"), "imagem deve exigir hashes do lock")


def test_python_containers_run_unprivileged() -> None:
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")
    compose = Path("docker-compose.yml").read_text(encoding="utf-8")
    _assert("USER app" in dockerfile, "servicos Python devem rodar como usuario nao-root")
    _assert("--disabled-password" in dockerfile, "imagem deve criar usuario de servico sem senha")
    _assert("chmod -R a-w /app /opt/live-archive-dashboard" in dockerfile, "codigo da imagem deve ser somente leitura")
    _assert("user: root" not in compose, "Compose nao deve sobrescrever usuario para root")
    _assert("- .:/app" not in compose, "Compose de producao nao deve montar o codigo inteiro no container")
    _assert("INSTAGRAM_ACCOUNTS_FILE=/data/config/instagram_accounts.json" in compose, "contas devem usar a configuracao persistente em /data")
    poller_block = compose.split("  poller:", 1)[1].split("\nvolumes:", 1)[0]
    _assert("INSTAGRAM_ACCOUNTS_FILE=/data/config/instagram_accounts.json" in poller_block, "poller precisa usar a configuracao persistente de contas")
    dashboard_block = compose.split("  dashboard:", 1)[1].split("  ipc-server:", 1)[0]
    _assert("INSTAGRAM_ACCOUNTS_FILE=/data/config/instagram_accounts.json" in dashboard_block, "dashboard precisa usar a configuracao persistente de contas")


def test_ttyd_docs_match_files() -> None:
    readme = Path("README.md").read_text(encoding="utf-8")
    install_script = Path("install-ttyd.sh").read_text(encoding="utf-8")
    service = Path("deploy/systemd/ttyd.service").read_text(encoding="utf-8")
    _assert("ttyd-shell.sh" not in readme, "README nao pode citar ttyd-shell.sh inexistente")
    _assert('PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"' in install_script, "install-ttyd.sh precisa resolver o diretorio real do projeto")
    _assert('sed -i "s|/root/live-archive|${PROJECT_DIR}|g"' in install_script, "install-ttyd.sh precisa ajustar caminhos da unit")
    _assert("--interface 127.0.0.1" in service, "ttyd precisa ficar limitado ao loopback")


def test_dashboard_react_static_server_contract() -> None:
    dashboard = Path(__file__).with_name("dashboard.py")
    if not dashboard.exists():
        return

    source = dashboard.read_text(encoding="utf-8")
    _assert(
        "STATIC_DIR" in source and "ThreadingHTTPServer" in source,
        "dashboard precisa servir o bundle React sem bloquear API durante streaming",
    )
    _assert(
        'path == "/api/data"' in source and 'path.startswith("/downloads/")' in source,
        "dashboard precisa preservar API de status e downloads",
    )
    _assert(
        'path.startswith("/media/")' in source and "Accept-Ranges" in source,
        "dashboard precisa oferecer streaming local com seek para o player",
    )

    package = Path("frontend/package.json")
    _assert(package.exists(), "dashboard React precisa ter package.json proprio")
    _assert("DASHBOARD_BIND_HOST" in source, "dashboard precisa permitir bind privado configuravel")
    package_text = package.read_text(encoding="utf-8")
    _assert(
        '"react"' in package_text and '"vite"' in package_text,
        "dashboard precisa usar React e Vite",
    )


def test_dashboard_does_not_publish_external_project_links() -> None:
    dashboard = Path(__file__).with_name("dashboard.py")
    if not dashboard.exists():
        return

    source = dashboard.read_text(encoding="utf-8").lower()
    _assert("github.com/OWNER" not in source, "dashboard nao deve exibir link do repositorio")
    _assert("http://{host}:7681" not in source, "dashboard nao deve publicar link direto do terminal quebrado")
    _assert('iframe id="terminal-frame"' not in source, "dashboard nao deve carregar iframe do ttyd automaticamente")


def test_doctor_checks_celery_worker() -> None:
    doctor = Path(__file__).with_name("doctor.py")
    if not doctor.exists():
        return

    source = doctor.read_text(encoding="utf-8")
    _assert("_check_celery_workers" in source, "doctor precisa checar workers Celery")
    _assert("app.control.ping" in source, "doctor precisa pingar workers Celery")
    _assert("if redis_ok:" in source, "doctor so deve pingar worker depois de Redis OK")
    _assert("for attempt in range(1, 4)" in source, "doctor precisa retry curto para worker Celery")
    _assert("_check_ipc_socket" in source, "doctor precisa checar socket IPC/FBNS")
    _assert("ig_live_trigger.sock" in source, "doctor precisa validar socket do trigger FBNS")
    _assert("fbns_heartbeat.json" in source, "doctor precisa validar heartbeat real do FBNS")
    _assert("_check_capture_profile" in source, "doctor precisa avaliar perfil de captura")
    _assert("DUAL_RECORDING_ENABLED=false (captura unica por manifest; perfil recomendado)" in source, "doctor precisa recomendar captura unica")
    _assert("OFFLINE_CONFIRMATION_ACCOUNTS deve ser 1" in source, "doctor precisa validar uma conta por rodada")
    _assert("YTDLP_STALL_TIMEOUT_SECONDS=0" in source, "doctor precisa alertar watchdog desligado")


def test_fbns_listener_syntax() -> None:
    import ast

    listener = Path(__file__).with_name("fbns_listener") / "listener.py"
    source = listener.read_text(encoding="utf-8")
    ast.parse(source)
    _assert(
        "delivery.submit" in source and "last_trigger_at" not in source,
        "listener FBNS precisa ter deduplicacao persistente",
    )
    _assert("fbns_heartbeat.json" in source and "write_heartbeat" in source, "listener FBNS precisa publicar heartbeat")
    _assert("notification_only" in source, "FBNS deve usar apenas conta dedicada de notificacoes")
    _assert("client.fbns_connect" in source and "register=False" in source, "FBNS deve conectar passivamente ao MQTT")
    _assert("register_push_token(" not in source and "register_token(" not in source, "FBNS nao pode registrar push via HTTP")
    _assert("requests.Session" not in source and "requests.get" not in source, "FBNS nao pode fazer bootstrap HTTP")
    _assert("user_info_v1(" not in source and "login_by_sessionid(" not in source, "FBNS nao pode validar/autenticar por API HTTP")
    _assert("with_signature=False" not in source, "nao deve existir registro HTTP que dependa de assinatura")
    _assert("client.login(" not in source, "FBNS nao pode fazer login por senha automaticamente")
    _assert("client.fbns_read_once()" in source, "FBNS precisa manter o loop de leitura de push")
    _assert("passive_fbns_state_unavailable" in source, "FBNS sem estado pronto deve falhar fechado sem HTTP")
    _assert("retry_delay = min(retry_delay * 2, 60)" in source, "FBNS deve reconectar com backoff limitado")
    _assert("state.get(\"push_token\")" in source, "reconexao deve reutilizar token de push persistido")


def test_account_is_usable_and_placeholder_filtering() -> None:
    import live_archive.instagram_accounts as instagram_accounts
    import live_archive.account_pool as account_pool
    from live_archive.instagram_accounts import InstagramAccount

    with tempfile.TemporaryDirectory() as tmp:
        sf = Path(tmp) / "sess.json"
        sf.write_text("{}", encoding="utf-8")
        acc_valid = InstagramAccount(label="v1", username="valid_user", session_file=sf)
        _assert(acc_valid.is_usable(), "conta com session_file existente deve ser usable")

        acc_placeholder = InstagramAccount.from_dict({
            "label": "p1",
            "username": "COLE_AQUI_USER",
            "password": "COLE_AQUI_SENHA",
            "session_id": "COLE_AQUI_SESSION",
            "proxy": "http://user:COLE_AQUI@proxy:8080",
            "session_file": str(Path(tmp) / "missing.json"),
        })
        _assert(acc_placeholder.username == "", "username placeholder deve ser sanitizado para vazio")
        _assert(acc_placeholder.password == "", "password placeholder deve ser sanitizado para vazio")
        _assert(acc_placeholder.session_id == "", "session_id placeholder deve ser sanitizado para vazio")
        _assert(acc_placeholder.proxy == "", "proxy com placeholder deve ser sanitizado para vazio")
        _assert(not acc_placeholder.is_usable(), "conta placeholder nao deve ser usable")

        cfg_file = Path(tmp) / "accounts.json"
        cfg_file.write_text(json.dumps({
            "accounts": [
                {"label": "valid", "username": "real_user", "session_file": str(sf)},
                {"label": "invalid", "username": "COLE_AQUI_USER", "session_file": str(Path(tmp) / "nonexistent.json")},
            ]
        }), encoding="utf-8")
        orig_file = instagram_accounts.INSTAGRAM_ACCOUNTS_FILE
        try:
            instagram_accounts.INSTAGRAM_ACCOUNTS_FILE = cfg_file
            loaded = instagram_accounts.load_instagram_accounts()
            _assert(len(loaded) == 2, "load_instagram_accounts carrega as entradas do arquivo para validacao")
            _assert(loaded[0].is_usable() is True, "conta valida deve ser usable")
            _assert(loaded[1].is_usable() is False, "conta placeholder nao pode ser usable")
            pool = account_pool.AccountPool(loaded)
            _assert(len(pool.accounts) == 1 and pool.accounts[0].label == "valid", "AccountPool deve conter apenas contas usable")
        finally:
            instagram_accounts.INSTAGRAM_ACCOUNTS_FILE = orig_file


def test_notification_only_account_is_excluded_from_capture_pool() -> None:
    import live_archive.account_pool as account_pool
    from live_archive.instagram_accounts import InstagramAccount

    with tempfile.TemporaryDirectory() as tmp:
        sf = Path(tmp) / "sess.json"
        sf.write_text("{}", encoding="utf-8")
        capture = InstagramAccount(label="capture", username="capture_user", session_file=sf)
        observer = InstagramAccount(label="observer", username="observer_user", session_file=sf, role="notification_only")
        pool = account_pool.AccountPool([observer, capture])
        _assert([account.label for account in pool.accounts] == ["capture"], "conta notification_only nao pode entrar no pool de captura")
        _assert(observer.is_capture_account() is False, "papel notification_only deve ser excluido do polling")


def test_account_pool_atomic_save_state() -> None:
    import live_archive.account_pool as account_pool
    from live_archive.instagram_accounts import InstagramAccount

    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "pool_state.json"
        orig_state = account_pool.STATE_FILE
        try:
            account_pool.STATE_FILE = state_file
            sf = Path(tmp) / "sess.json"
            sf.write_text("{}", encoding="utf-8")
            acc = InstagramAccount(label="acc1", username="user1", session_file=sf)
            pool = account_pool.AccountPool([acc])
            pool.mark_rate_limited(acc)
            _assert(state_file.exists(), "state_file deve existir apos mark_rate_limited")
            data = json.loads(state_file.read_text(encoding="utf-8"))
            _assert("cooldowns" in data and "user:user1" in data["cooldowns"], "estado de cooldown deve usar identidade estavel da conta")
            _assert(len(data["cooldowns"]["user:user1"]) > 0, "cooldown ISO timestamp deve estar gravado")
            _assert("egress_cooldowns" in data and "instagram" in data["egress_cooldowns"], "429 deve persistir pausa global do egress Instagram")
        finally:
            account_pool.STATE_FILE = orig_state


def test_manifest_account_error_isolation() -> None:
    import live_archive.monitor as monitor
    import live_archive.account_pool as account_pool
    from instagrapi.exceptions import PleaseWaitFewMinutes, LoginRequired
    from live_archive.instagram_accounts import InstagramAccount

    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "pool_state.json"
        orig_state = account_pool.STATE_FILE
        orig_pool = account_pool._pool
        orig_revision = account_pool._pool_config_revision
        try:
            account_pool.STATE_FILE = state_file
            sf = Path(tmp) / "sess.json"
            sf.write_text("{}", encoding="utf-8")
            acc = InstagramAccount(label="acc_test", username="test_user", session_file=sf)
            pool = account_pool.AccountPool([acc])
            account_pool._pool = pool
            account_pool._pool_config_revision = account_pool._accounts_config_revision()

            monitor._handle_manifest_account_error(acc, PleaseWaitFewMinutes("429 Too Many Requests"))
            _assert("user:test_user" in pool._state.get("cooldowns", {}), "429 deve marcar cooldown/rate-limit no pool")

            monitor._handle_manifest_account_error(acc, LoginRequired("login required"))
            _assert("user:test_user" in pool._state.get("disabled", {}), "LoginRequired deve marcar disabled no pool")
            _assert(pool._state["disabled"]["user:test_user"]["reason"] == "auth_failed", "motivo de disabled deve ser auth_failed")
        finally:
            account_pool.STATE_FILE = orig_state
            account_pool._pool = orig_pool
            account_pool._pool_config_revision = orig_revision


def test_main_passes_full_fbns_health_to_handler() -> None:
    source = Path(__file__).with_name("main.py").read_text(encoding="utf-8")
    _assert("fbns_health = get_fbns_health()" in source, "main precisa ler o estado completo do FBNS")
    _assert("fbns_active = _handle_fbns_status(fbns_health)" in source, "main nao pode passar booleano ao manipulador FBNS")


def test_fbns_log_is_rate_limited() -> None:
    source = Path(__file__).with_name("main.py").read_text(encoding="utf-8")
    _assert("_last_fbns_log_signature" in source, "main precisa memorizar o estado logado do FBNS")
    _assert("FBNS_DOWN_ALERT_INTERVAL_SECONDS" in source, "main precisa limitar repeticao do log FBNS")
    _assert("signature != _last_fbns_log_signature" in source, "main precisa logar mudancas de estado do FBNS")


def test_fbns_health_classifies_optional_states() -> None:
    import live_archive.fbns_status as fbns_status

    original_path = fbns_status.HEARTBEAT_PATH
    with tempfile.TemporaryDirectory() as tmp:
        heartbeat = Path(tmp) / "fbns_heartbeat.json"
        fbns_status.HEARTBEAT_PATH = heartbeat
        try:
            missing = fbns_status.read_fbns_health()
            _assert(missing["state"] == "nao configurado", "heartbeat ausente deve ser opcional")
            heartbeat.write_text(json.dumps({"status": "degraded", "details": {"reason": "private_client_rejected_session"}, "timestamp": time.time() * 1000}), encoding="utf-8")
            rejected = fbns_status.read_fbns_health()
            _assert(rejected["state"] == "degradado", "cliente privado rejeitando sessao deve ficar degradado")
            _assert("cliente privado" in rejected["reason"], "motivo nao pode alegar sessao expirada")
            heartbeat.write_text(json.dumps({"status": "degraded", "details": {"reason": "push_registration_rejected"}, "timestamp": time.time() * 1000}), encoding="utf-8")
            registration_rejected = fbns_status.read_fbns_health()
            _assert(registration_rejected["reason"] == "cliente privado rejeitou o registro de push", "registro de push rejeitado precisa ter diagnostico claro")
            heartbeat.write_text(json.dumps({"status": "degraded", "details": {"reason": "passive_fbns_state_unavailable"}, "timestamp": time.time() * 1000}), encoding="utf-8")
            passive_unavailable = fbns_status.read_fbns_health()
            _assert("estado MQTT passivo ausente" in passive_unavailable["reason"], "estado FBNS nao provisionado deve explicar que nao havera login/registro automatico")
            heartbeat.write_text(json.dumps({"status": "degraded", "details": {"reason": "notification_session_rejected"}, "timestamp": time.time() * 1000}), encoding="utf-8")
            session_rejected = fbns_status.read_fbns_health()
            _assert("sessao da conta de notificacoes rejeitada" in session_rejected["reason"], "sessao dedicada rejeitada deve ser distinguida da falha de registro")
            heartbeat.write_text(json.dumps({"status": "connected", "timestamp": time.time() * 1000}), encoding="utf-8")
            unconfirmed = fbns_status.read_fbns_health()
            _assert(unconfirmed["active"] is False, "socket conectado sem registro confirmado nao pode ser considerado ativo")
            _assert("sem confirmacao" in unconfirmed["reason"], "estado passivo precisa explicar a falta de confirmacao")
            heartbeat.write_text(json.dumps({"status": "connected", "details": {"push_registration_confirmed": True}, "timestamp": time.time() * 1000}), encoding="utf-8")
            active = fbns_status.read_fbns_health()
            _assert(active["active"] is True, "heartbeat conectado com registro confirmado deve ficar ativo")
        finally:
            fbns_status.HEARTBEAT_PATH = original_path


def test_operational_alerts_deduplicate_and_recover() -> None:
    import live_archive.operational_state as operational_state

    original_file = operational_state.STATE_FILE
    with tempfile.TemporaryDirectory() as tmp:
        operational_state.STATE_FILE = Path(tmp) / "state.json"
        try:
            _assert(operational_state.transition_alert("fbns_operational", "degraded") is True, "primeira degradacao deve alertar")
            _assert(operational_state.transition_alert("fbns_operational", "degraded") is False, "mesmo estado nao pode repetir alerta")
            _assert(operational_state.transition_alert("fbns_operational", "active") is True, "recuperacao deve alertar uma vez")
        finally:
            operational_state.STATE_FILE = original_file


def test_retention_only_removes_confirmed_old_recordings() -> None:
    import live_archive.recording_retention as recording_retention

    original_dir = recording_retention.DOWNLOAD_DIR
    original_days = recording_retention.LOCAL_RECORDING_RETENTION_DAYS
    with tempfile.TemporaryDirectory() as tmp:
        recording_retention.DOWNLOAD_DIR = Path(tmp)
        recording_retention.LOCAL_RECORDING_RETENTION_DAYS = 30
        try:
            confirmed = Path(tmp) / "confirmed.mkv"
            pending = Path(tmp) / "pending.mkv"
            invalid = Path(tmp) / "bad.mkv"
            confirmed.write_bytes(b"ok")
            pending.write_bytes(b"pending")
            invalid.write_bytes(b"bad")
            old = time.time() - (31 * 86400)
            os.utime(confirmed, (old, old))
            recording_retention.mark_upload_confirmed(confirmed, "gdrive:Live-Archive")
            os.utime(pending, (old, old))
            _assert(not recording_retention.cleanup_confirmed_recordings(), "upload recente deve permanecer")
            removed = recording_retention.cleanup_confirmed_recordings(now=time.time() + 31 * 86400)
            _assert(confirmed in removed and not confirmed.exists(), "midia confirmada antiga deve ser removida")
            _assert(pending.exists(), "midia pendente deve ser preservada")
            _assert(invalid.exists(), "midia invalida deve ser preservada")
        finally:
            recording_retention.DOWNLOAD_DIR = original_dir
            recording_retention.LOCAL_RECORDING_RETENTION_DAYS = original_days


def test_interrupted_stream_with_eof_warning_is_successfully_recovered() -> None:
    import tempfile
    from pathlib import Path
    import live_archive.media_finalizer as media_finalizer

    class FakeResult:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        source = tmpdir / "interrupted.raw.mkv"
        output = tmpdir / "interrupted.mkv"
        source.write_bytes(b"stream raw data")

        original_run = media_finalizer.subprocess.run

        def fake_run(cmd, **kwargs):
            if cmd[0] == "ffmpeg":
                Path(cmd[-1]).write_bytes(b"recovered stream")
                return FakeResult(returncode=0, stderr="some ffmpeg info")
            if "-show_packets" in cmd:
                return FakeResult(returncode=0, stdout="0.0\n1.0\n2.0\n")
            probe_json = json.dumps({
                "format": {"duration": "45.0"},
                "streams": [{"codec_type": "video", "duration": "45.0"}],
            })
            return FakeResult(returncode=0, stdout=probe_json, stderr="[matroska,webm @ 0x123] File ended prematurely\n")

        try:
            media_finalizer.subprocess.run = fake_run
            res = media_finalizer.finalize_recording(source, output)
        finally:
            media_finalizer.subprocess.run = original_run

        _assert(res == output, "stream interrompida com aviso de premature EOF deve ser finalizada e preservada com sucesso")
        _assert(output.exists(), "arquivo final de stream interrompida deve existir no disco")
        _assert(output.read_bytes() == b"recovered stream", "conteudo recuperado deve ser o arquivo final")


def test_stream_duration_extracted_when_format_duration_missing() -> None:
    import tempfile
    from pathlib import Path
    import live_archive.media_finalizer as media_finalizer

    class FakeResult:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    with tempfile.TemporaryDirectory() as tmp:
        media_file = Path(tmp) / "stream_only_dur.ts"
        media_file.write_bytes(b"ts stream data")

        original_run = media_finalizer.subprocess.run

        def fake_run(cmd, **kwargs):
            probe_json = json.dumps({
                "format": {"duration": "N/A"},
                "streams": [
                    {"codec_type": "video", "duration": "55.8"},
                    {"codec_type": "audio", "duration": "55.8"},
                ],
            })
            return FakeResult(returncode=0, stdout=probe_json, stderr="")

        try:
            media_finalizer.subprocess.run = fake_run
            validation = media_finalizer.probe_media_file(media_file)
        finally:
            media_finalizer.subprocess.run = original_run

        _assert(validation.valid is True, "midia com duracao apenas na stream deve ser considerada valida")
        _assert(validation.duration == 55.8, f"duracao extraida deveria ser 55.8, obtido {validation.duration}")


def test_non_media_files_ignored_without_invalid_media_warnings() -> None:
    import tempfile
    from pathlib import Path
    import live_archive.media_finalizer as media_finalizer

    logged_warnings: list[str] = []
    original_warning = media_finalizer.log.warning

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        for ext in (".json", ".mpd", ".log", ".tmp", ".txt", ".part"):
            p = tmpdir / f"test{ext}"
            p.write_text("dummy", encoding="utf-8")
            try:
                media_finalizer.log.warning = lambda msg, *args: logged_warnings.append(msg % args if args else msg)
                valid = media_finalizer.is_valid_media_file(p)
            finally:
                media_finalizer.log.warning = original_warning

            _assert(valid is False, f"arquivo {ext} nao deve ser midia valida")

    _assert(len(logged_warnings) == 0, f"nenhum log de aviso deve ser emitido para arquivos de texto/sidecars, mas recebeu: {logged_warnings}")


def test_secondary_recorder_grace_period_and_termination() -> None:
    import tempfile
    import subprocess
    from pathlib import Path
    import live_archive.downloader as downloader

    class FakeHangingProcess:
        def __init__(self):
            self.terminated = False
            self.killed = False

        def wait(self, timeout=None):
            if not self.terminated and timeout is not None:
                raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout)
            return 255 if self.terminated else 0

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True

        def poll(self):
            return 255

    with tempfile.TemporaryDirectory() as tmp:
        log_path = Path(tmp) / "secondary.log"
        fake_proc = FakeHangingProcess()
        ok = downloader._wait_secondary_recorder(fake_proc, log_path, grace_seconds=1)

        _assert(fake_proc.terminated is True, "processo secundario travado deve receber terminate apos grace period")
        _assert(ok is True, "retorno 255 em SIGTERM deve ser considerado encerramento gracioso valido")
        _assert(log_path.exists(), "log do gravador secundario deve ser gravado")
        _assert("returncode" in log_path.read_text(encoding="utf-8"), "returncode deve ser registrado no log")


def test_part_recovery_cleans_part_file_on_success() -> None:
    import tempfile
    from pathlib import Path
    import live_archive.downloader as downloader

    class FakeResult:
        returncode = 0
        stderr = ""

    with tempfile.TemporaryDirectory() as tmp:
        part_file = Path(tmp) / "live.mkv.part"
        part_file.write_bytes(b"partial video data")

        original_run = downloader.subprocess.run
        original_probe = downloader._is_valid_media_file

        def fake_run(cmd, **kwargs):
            out_file = Path(cmd[-1])
            out_file.write_bytes(b"recovered video data")
            return FakeResult()

        try:
            downloader.subprocess.run = fake_run
            downloader._is_valid_media_file = lambda p: True
            recovered = downloader._recover_part_file(part_file)
        finally:
            downloader.subprocess.run = original_run
            downloader._is_valid_media_file = original_probe

        _assert(recovered is not None and recovered.exists(), "arquivo recuperado deve existir")
        _assert(not part_file.exists(), "arquivo .part deve ser deletado apos recuperacao bem-sucedida")


def test_successful_download_without_false_missing_final_file_warning() -> None:
    import tempfile
    from pathlib import Path
    import live_archive.downloader as downloader

    logged_warnings: list[str] = []
    original_warning = downloader.log.warning

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)

        original_dir = downloader.DOWNLOAD_DIR
        original_run = downloader._run_ytdlp
        original_run_ffmpeg = downloader._run_ffmpeg_direct
        original_finalize = downloader.finalize_recording
        original_probe = downloader._is_valid_media_file
        original_segment_capture = downloader.DASH_SEGMENT_CAPTURE_ENABLED

        def fake_run_ytdlp(cmd, debug_log_path=None, **kwargs):
            output_template = Path(cmd[cmd.index("-o") + 1])
            raw_path = Path(str(output_template).replace("%(ext)s", "mkv"))
            raw_path.write_bytes(b"raw media")
            return True

        def fake_run_ffmpeg(cmd, debug_log_path=None, **kwargs):
            Path(cmd[-1]).write_bytes(b"raw media")
            return True

        def fake_finalize(source, output, replace=False):
            Path(output).write_bytes(b"finalized media")
            return Path(output)

        try:
            downloader.DOWNLOAD_DIR = tmpdir
            downloader._run_ytdlp = fake_run_ytdlp
            downloader._run_ffmpeg_direct = fake_run_ffmpeg
            downloader.finalize_recording = fake_finalize
            downloader._is_valid_media_file = lambda p: True
            downloader.DASH_SEGMENT_CAPTURE_ENABLED = False
            downloader.log.warning = lambda msg, *args: logged_warnings.append(msg % args if args else msg)

            result = downloader.download_live("example_creator", manifest_url="https://example.com/live.mpd")
        finally:
            downloader.DOWNLOAD_DIR = original_dir
            downloader._run_ytdlp = original_run
            downloader._run_ffmpeg_direct = original_run_ffmpeg
            downloader.finalize_recording = original_finalize
            downloader._is_valid_media_file = original_probe
            downloader.DASH_SEGMENT_CAPTURE_ENABLED = original_segment_capture
            downloader.log.warning = original_warning

        _assert(result is not None and Path(result).exists(), "download deveria retornar arquivo final")
        false_warnings = [w for w in logged_warnings if "terminou sem erro, mas nao gerou arquivo final" in w]
        _assert(len(false_warnings) == 0, f"nenhum falso warning de arquivo nao gerado deve ocorrer: {false_warnings}")


def test_fbns_passive_lifecycle_and_public_csrf_bootstrap() -> None:
    from live_archive.fbns_listener import listener

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        session = root / "notification.json"
        session.write_text(
            json.dumps(
                {
                    "authorization_data": {"ds_user_id": "123456"},
                    "cookies": {"sessionid": "123456:private-session-value"},
                }
            ),
            encoding="utf-8",
        )
        state_path = root / "fbns_state.json"
        _assert(listener._session_fingerprint(session) != "private-session-value", "estado persistido nao pode gravar sessionid em claro")
        account_fingerprint = listener._account_fingerprint(session)
        _assert(listener._read_auth_state(state_path, "fingerprint") == {}, "estado ausente deve iniciar limpo")
        state = {
            "session_fingerprint": "fingerprint",
            "account_fingerprint": account_fingerprint,
            "source_account_label": "notification",
        }
        _assert(listener._write_auth_state(state_path, state), "estado FBNS deve ser persistido atomicamente")
        _assert(
            listener._read_auth_state(state_path, "rotated-cookie", account_fingerprint, "notification").get("session_fingerprint") == "fingerprint",
            "estado FBNS deve sobreviver a rotacao do cookie da mesma conta",
        )
        _assert(
            listener._read_auth_state(state_path, "other-cookie", "other-account", "notification") == {},
            "estado de outra conta nao pode ser reutilizado",
        )


def test_fbns_extract_live_identifier_deep_parsing() -> None:
    import live_archive.monitor as monitor

    url_direct = "https://instagram.com/live/123/stream.mpd"
    _assert(monitor._extract_live_identifier({"dash_playback_url": url_direct}) == url_direct, "url direta em dash_playback_url deve ser extraida")

    abr_url = "https://instagram.com/live/123/abr.mpd"
    _assert(monitor._extract_live_identifier({"dash_abr_playback_url": abr_url}) == abr_url, "url em dash_abr_playback_url deve ser extraida")
    _assert(
        monitor._extract_live_identifier({"dash_playback_url": url_direct, "dash_abr_playback_url": abr_url}) == abr_url,
        "quando ambas as rotas DASH existirem, priorizar a rota ABR",
    )

    hls_url = "https://instagram.com/live/123/master.m3u8"
    _assert(monitor._extract_live_identifier({"hls_playback_url": hls_url, "playback_url": hls_url}) == hls_url, "url em playback_url deve ser extraida")

    _assert(monitor._extract_live_identifier({"broadcast_id": 987654321}) == "987654321", "broadcast_id numerico deve ser convertido para string")
    _assert(monitor._extract_live_identifier({"live_broadcast_id": "11223344"}) == "11223344", "live_broadcast_id deve ser extraido")

    nested_payload = {
        "broadcast": {
            "id": "55667788",
            "dash_playback_url": "https://instagram.com/nested.mpd",
        }
    }
    _assert(monitor._extract_live_identifier(nested_payload) == "https://instagram.com/nested.mpd", "url aninhada em dict deve ser extraida com prioridade")

    nested_live = {
        "live_event": {
            "playback_url": "https://instagram.com/live_event.m3u8",
        }
    }
    _assert(monitor._extract_live_identifier(nested_live) == "https://instagram.com/live_event.m3u8", "url aninhada em live_event deve ser extraida")


def test_account_pool_exhaustion_behavior() -> None:
    import live_archive.account_pool as account_pool
    import live_archive.monitor as monitor
    from live_archive.instagram_accounts import InstagramAccount

    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "pool_state.json"
        sf = Path(tmp) / "sess.json"
        sf.write_text("{}", encoding="utf-8")
        orig_state = account_pool.STATE_FILE
        orig_pool = account_pool._pool
        orig_revision = account_pool._pool_config_revision
        try:
            account_pool.STATE_FILE = state_file
            acc1 = InstagramAccount(label="acc1", username="u1", session_file=sf)
            acc2 = InstagramAccount(label="acc2", username="u2", session_file=sf)
            pool = account_pool.AccountPool([acc1, acc2])
            account_pool._pool = pool
            account_pool._pool_config_revision = account_pool._accounts_config_revision()

            pool.mark_cooldown(acc1, 120, "individual_test_cooldown")
            pool.mark_auth_failed(acc2)

            result = monitor.is_user_live("example_creator")
            _assert(result.is_live is False, "pool esgotado nao pode reportar is_live=True")
            _assert(result.status == "unavailable", "pool sem conta consultavel deve ter status 'unavailable'")
            _assert(result.broadcast_id is None, "pool esgotado nao deve ter broadcast_id")
            _assert(result.reason is not None and "todas as contas" in result.reason, "motivo de esgotamento deve ser explicitado")
        finally:
            account_pool.STATE_FILE = orig_state
            account_pool._pool = orig_pool
            account_pool._pool_config_revision = orig_revision


def test_account_pool_cooldown_and_rate_limit_rotation() -> None:
    import live_archive.account_pool as account_pool
    from live_archive.instagram_accounts import InstagramAccount

    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "pool_state.json"
        sf = Path(tmp) / "sess.json"
        sf.write_text("{}", encoding="utf-8")
        orig_state = account_pool.STATE_FILE
        try:
            account_pool.STATE_FILE = state_file
            acc1 = InstagramAccount(label="acc1", username="u1", session_file=sf)
            acc2 = InstagramAccount(label="acc2", username="u2", session_file=sf)
            acc3 = InstagramAccount(label="acc3", username="u3", session_file=sf)
            pool = account_pool.AccountPool([acc1, acc2, acc3])

            first = next(pool.iter_accounts_for_check())
            _assert(first.label == "acc1", f"primeira conta esperada acc1, obtido {first.label}")

            pool.mark_cooldown(acc1, 120, "individual_test_cooldown")
            _assert(pool._is_on_cooldown(acc1) is True, "acc1 deve estar em cooldown")

            second = next(pool.iter_accounts_for_check())
            _assert(second.label == "acc2", f"segunda conta esperada acc2, obtido {second.label}")

            pool.mark_auth_failed(acc2)
            _assert(pool._is_disabled(acc2) is True, "acc2 deve estar desabilitada")

            third = next(pool.iter_accounts_for_check(), None)
            _assert(third is None, "rejeicao de autenticacao deve pausar as demais contas no mesmo IP")

            summary = pool.status_summary()
            _assert("acc1: pausa global ate" in summary, "status de acc1 deve refletir pausa global do IP")
            _assert("acc2: bloqueada" in summary, "status de acc2 deve indicar bloqueada")
            _assert("acc3: pausa global ate" in summary, "status de acc3 deve refletir pausa global do IP")
        finally:
            account_pool.STATE_FILE = orig_state


def test_comprehensive_placeholder_sanitization_all_fields() -> None:
    from live_archive.instagram_accounts import InstagramAccount, is_placeholder_value

    _assert(is_placeholder_value("COLE_AQUI") is True, "COLE_AQUI deve ser placeholder")
    _assert(is_placeholder_value("COLE_AQUI_SEU_USUARIO") is True, "COLE_AQUI_SEU_USUARIO deve ser placeholder")
    _assert(is_placeholder_value("seu_usuario_aqui") is True, "seu_usuario_aqui deve ser placeholder")
    _assert(is_placeholder_value("sua_senha_secreta") is True, "sua_senha_secreta deve ser placeholder")
    _assert(is_placeholder_value("password") is True, "password deve ser placeholder")
    _assert(is_placeholder_value("username") is True, "username deve ser placeholder")
    _assert(is_placeholder_value("sessionid") is True, "sessionid deve ser placeholder")
    _assert(is_placeholder_value("   ") is True, "espacos em branco devem ser placeholder")
    _assert(is_placeholder_value("") is True, "string vazia deve ser placeholder")
    _assert(is_placeholder_value(None) is True, "None deve ser placeholder")
    _assert(is_placeholder_value("live_archive_real_account") is False, "nome real nao pode ser placeholder")

    with tempfile.TemporaryDirectory() as tmp:
        acc = InstagramAccount.from_dict({
            "label": "test_ph",
            "username": "COLE_AQUI_USUARIO",
            "password": "sua_senha_aqui",
            "session_id": "COLE_AQUI_SESSION_ID",
            "proxy": "http://user:COLE_AQUI@proxy.local:8080",
            "session_file": str(Path(tmp) / "nonexistent_session.json"),
        })
        _assert(acc.username == "", "username placeholder deve virar vazio")
        _assert(acc.password == "", "password placeholder deve virar vazio")
        _assert(acc.session_id == "", "session_id placeholder deve virar vazio")
        _assert(acc.proxy == "", "proxy placeholder deve virar vazio")
        _assert(acc.has_session_auth() is False, "conta placeholder nao deve ter auth de sessao")
        _assert(acc.has_password_auth() is False, "conta placeholder nao deve ter auth de senha")
        _assert(acc.is_usable() is False, "conta sem credenciais nem sessao nao deve ser usable")

        acc.session_file.write_text('{"cookies": {}}', encoding="utf-8")
        _assert(acc.is_usable() is True, "conta com session_file existente deve se tornar usable")


def legacy_test_manifest_race_error_isolation_multithreaded() -> None:
    import live_archive.account_pool as account_pool
    import live_archive.monitor as monitor
    from instagrapi.exceptions import LoginRequired, PleaseWaitFewMinutes
    from live_archive.instagram_accounts import InstagramAccount

    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "pool_state.json"
        sf = Path(tmp) / "sess.json"
        sf.write_text("{}", encoding="utf-8")
        orig_state = account_pool.STATE_FILE
        orig_pool = account_pool._pool
        orig_revision = account_pool._pool_config_revision
        orig_resolve = monitor._resolve_manifest_with_account
        orig_workers = monitor.MANIFEST_RACE_MAX_WORKERS
        orig_timeout = monitor.MANIFEST_RACE_TIMEOUT_SECONDS
        orig_settle = monitor.MANIFEST_RACE_SETTLE_SECONDS

        try:
            account_pool.STATE_FILE = state_file
            acc_rate = InstagramAccount(label="acc_rate", username="ur", session_file=sf)
            acc_auth = InstagramAccount(label="acc_auth", username="ua", session_file=sf)
            acc_win = InstagramAccount(label="acc_win", username="uw", session_file=sf)
            pool = account_pool.AccountPool([acc_rate, acc_auth, acc_win])
            account_pool._pool = pool
            account_pool._pool_config_revision = account_pool._accounts_config_revision()

            monitor.MANIFEST_RACE_MAX_WORKERS = 3
            monitor.MANIFEST_RACE_TIMEOUT_SECONDS = 5
            monitor.MANIFEST_RACE_SETTLE_SECONDS = 0.5

            def fake_resolve(account, username, live_identifier=None):
                if account.label == "acc_rate":
                    raise PleaseWaitFewMinutes("429 Too Many Requests")
                elif account.label == "acc_auth":
                    raise LoginRequired("login required")
                elif account.label == "acc_win":
                    time.sleep(0.1)
                    return "https://example.com/winning_stream.mpd"
                return None

            monitor._resolve_manifest_with_account = fake_resolve

            winning_url = monitor._race_broadcast_manifest_url(
                "example_creator", None, [acc_rate, acc_auth, acc_win]
            )

            _assert(winning_url == "https://example.com/winning_stream.mpd", f"url vencedora esperada, obtido {winning_url}")
            _assert("user:ur" in pool._state.get("cooldowns", {}), "acc_rate deve ter sido colocada em cooldown apos 429 na corrida")
            _assert("user:ua" in pool._state.get("disabled", {}), "acc_auth deve ter sido desabilitada apos LoginRequired na corrida")
            _assert(pool._is_on_cooldown(acc_rate) is True, "acc_rate deve estar em cooldown")
            _assert(pool._is_disabled(acc_auth) is True, "acc_auth deve estar desabilitada")
            _assert(pool._is_disabled(acc_win) is False, "acc_win deve permanecer ativa")
        finally:
            account_pool.STATE_FILE = orig_state
            account_pool._pool = orig_pool
            account_pool._pool_config_revision = orig_revision
            monitor._resolve_manifest_with_account = orig_resolve
            monitor.MANIFEST_RACE_MAX_WORKERS = orig_workers
            monitor.MANIFEST_RACE_TIMEOUT_SECONDS = orig_timeout
            monitor.MANIFEST_RACE_SETTLE_SECONDS = orig_settle


def test_media_finalizer_handles_corrupt_and_truncated_streams() -> None:
    import tempfile
    from pathlib import Path
    import live_archive.media_finalizer as media_finalizer

    class FakeResult:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        raw_source = tmpdir / "truncated.raw.mkv"
        final_output = tmpdir / "truncated.mkv"
        raw_source.write_bytes(b"truncated raw bytes")

        orig_run = media_finalizer.subprocess.run

        def fake_run(cmd, **kwargs):
            if cmd[0] == "ffmpeg":
                Path(cmd[-1]).write_bytes(b"finalized remuxed stream")
                return FakeResult(returncode=0, stderr="ffmpeg finished with warnings")
            if "-show_packets" in cmd:
                return FakeResult(returncode=0, stdout="0.0\n0.5\n1.0\n2.5\n3.0\n")
            probe_json = json.dumps({
                "format": {"duration": "35.5"},
                "streams": [
                    {"codec_type": "video", "duration": "35.5", "codec_name": "h264"},
                    {"codec_type": "audio", "duration": "35.5", "codec_name": "aac"},
                ],
            })
            return FakeResult(
                returncode=0,
                stdout=probe_json,
                stderr="[matroska,webm @ 0x123] File ended prematurely\n[h264 @ 0x123] missing picture in access unit\n",
            )

        try:
            media_finalizer.subprocess.run = fake_run
            res = media_finalizer.finalize_recording(raw_source, final_output)
        finally:
            media_finalizer.subprocess.run = orig_run

        _assert(res == final_output, "finalizacao deve preservar midia interrompida com dados validos")
        _assert(final_output.exists() and final_output.read_bytes() == b"finalized remuxed stream", "arquivo final deve ser gerado")
        health_file = Path(str(final_output) + ".health.json")
        _assert(health_file.exists(), "relatorio .health.json deve ser criado")
        health_data = json.loads(health_file.read_text(encoding="utf-8"))
        _assert(health_data["valid"] is True, "relatorio de saude deve marcar como valido")
        _assert(health_data["duration_seconds"] == 35.5, "duracao de 35.5s deve constar no health report")


def test_secondary_recorder_termination_escalation() -> None:
    import live_archive.downloader as downloader
    import subprocess
    import tempfile
    from pathlib import Path

    class FakeStubbornProcess:
        def __init__(self):
            self.terminate_called = False
            self.kill_called = False

        def wait(self, timeout=None):
            if not self.terminate_called:
                raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout)
            if not self.kill_called:
                raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout)
            return -9

        def terminate(self):
            self.terminate_called = True

        def kill(self):
            self.kill_called = True

        def poll(self):
            return -9 if self.kill_called else None

    with tempfile.TemporaryDirectory() as tmp:
        log_path = Path(tmp) / "sec.log"
        stubborn_proc = FakeStubbornProcess()
        downloader._wait_secondary_recorder(stubborn_proc, log_path, grace_seconds=0.1)

        _assert(stubborn_proc.terminate_called is True, "terminate deve ser chamado primeiramente")
        _assert(stubborn_proc.kill_called is True, "kill deve ser chamado quando terminate nao encerra no tempo")
        _assert(log_path.exists(), "log de encerramento do processo secundario deve ser gravado")
        log_text = log_path.read_text(encoding="utf-8")
        _assert("-9" in log_text or "returncode" in log_text, "returncode deve constar no log")


def test_operational_state_concurrent_multiprocess_locking() -> None:
    import subprocess
    import sys
    import tempfile
    from pathlib import Path
    import live_archive.operational_state as operational_state

    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "operational_state.json"
        orig_state_file = operational_state.STATE_FILE

        child_code = f"""
import sys
import time
from pathlib import Path
import live_archive.operational_state as operational_state

operational_state.STATE_FILE = Path(r'{state_file}')
proc_id = int(sys.argv[1])
for i in range(20):
    operational_state.update_runtime_state(**{{f"worker_{{proc_id}}_count": i}})
    time.sleep(0.01)
sys.exit(0)
"""
        try:
            operational_state.STATE_FILE = state_file
            processes = []
            for p in range(4):
                proc = subprocess.Popen(
                    [sys.executable, "-c", child_code, str(p)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                processes.append(proc)

            for proc in processes:
                stdout, stderr = proc.communicate(timeout=45)
                _assert(proc.returncode == 0, f"Subprocesso concorrente falhou (code {proc.returncode}): {stderr}")

            data = operational_state.read_runtime_state()
            for p in range(4):
                key = f"worker_{p}_count"
                _assert(key in data, f"Chave {key} ausente do estado apos gravacao concorrente multiprocesso")
                _assert(data[key] == 19, f"Valor de {key} esperado 19, obtido {data.get(key)}")
        finally:
            operational_state.STATE_FILE = orig_state_file


def test_operational_state_concurrent_multithreaded_locking() -> None:
    import concurrent.futures
    import tempfile
    from pathlib import Path
    import live_archive.operational_state as operational_state

    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "operational_state.json"
        orig_state_file = operational_state.STATE_FILE
        try:
            operational_state.STATE_FILE = state_file

            def worker_fn(thread_id: int):
                for i in range(10):
                    operational_state.update_runtime_state(**{f"t_{thread_id}": i})
                    time.sleep(0.005)
                return True

            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                futures = [executor.submit(worker_fn, t) for t in range(8)]
                for fut in concurrent.futures.as_completed(futures):
                    _assert(fut.result() is True, "worker thread falhou")

            final_state = operational_state.read_runtime_state()
            for t in range(8):
                _assert(f"t_{t}" in final_state, f"t_{t} nao encontrado no estado final")
                _assert(final_state[f"t_{t}"] == 9, f"t_{t} esperado 9, obtido {final_state.get(f't_{t}')}")
        finally:
            operational_state.STATE_FILE = orig_state_file


def test_operational_state_lock_timeout_resilience() -> None:
    import tempfile
    import threading
    from pathlib import Path
    import live_archive.operational_state as operational_state

    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "operational_state.json"
        orig_state_file = operational_state.STATE_FILE
        try:
            operational_state.STATE_FILE = state_file

            acquired_in_thread = False
            lock_released_event = threading.Event()

            def lock_holder():
                nonlocal acquired_in_thread
                with operational_state.state_lock(timeout=2.0):
                    acquired_in_thread = True
                    lock_released_event.wait(timeout=0.4)

            holder_thread = threading.Thread(target=lock_holder)
            holder_thread.start()
            time.sleep(0.1)

            started = time.monotonic()
            with operational_state.state_lock(timeout=0.1):
                pass
            elapsed = time.monotonic() - started

            lock_released_event.set()
            holder_thread.join(timeout=2.0)

            _assert(elapsed >= 0.08, f"state_lock deveria aguardar pelo menos timeout, levou {elapsed:.3f}s")
        finally:
            operational_state.STATE_FILE = orig_state_file


def test_operational_state_atomic_replacement_write() -> None:
    import tempfile
    from pathlib import Path
    import live_archive.operational_state as operational_state

    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "operational_state.json"
        orig_state_file = operational_state.STATE_FILE
        try:
            operational_state.STATE_FILE = state_file
            operational_state._write_state({"test_key": "test_value"})

            _assert(state_file.exists(), "operational_state.json deve existir apos _write_state")
            content = json.loads(state_file.read_text(encoding="utf-8"))
            _assert(content.get("test_key") == "test_value", "conteudo escrito no JSON deve ser integro")

            temp_files = list(Path(tmp).glob(".operational_state.*"))
            _assert(len(temp_files) == 0, f"nenhum arquivo temporario .operational_state.* deve restar: {temp_files}")
        finally:
            operational_state.STATE_FILE = orig_state_file


def test_telegram_account_degraded_alert_content() -> None:
    import live_archive.notifier as notifier

    sent_messages: list[str] = []
    orig_send = notifier.send_message
    try:
        notifier.send_message = lambda text: sent_messages.append(text) or True

        notifier.notify_account_degraded("acc_primary", "rate_limit_429 (120 min cooldown)", remaining_usable=2)

        _assert(len(sent_messages) == 1, "notify_account_degraded deve enviar uma mensagem")
        msg = sent_messages[0]
        _assert("CONTA INSTAGRAM DEGRADADA" in msg, "alerta deve conter titulo CONTA INSTAGRAM DEGRADADA")
        _assert("Conta: acc_primary" in msg, "alerta deve conter nome da conta")
        _assert("rate_limit_429" in msg, "alerta deve conter o motivo da degradacao")
        _assert("Contas restantes ativas: 2" in msg, "alerta deve conter contagem de contas restantes")
        _assert("O pool isolou esta conta automaticamente" in msg, "alerta deve conter aviso de isolamento")
    finally:
        notifier.send_message = orig_send


def test_telegram_stream_promoted_alert_content() -> None:
    import live_archive.notifier as notifier

    sent_messages: list[str] = []
    orig_send = notifier.send_message
    try:
        notifier.send_message = lambda text: sent_messages.append(text) or True

        notifier.notify_stream_promoted(
            "example_creator",
            "secondary-ffmpeg",
            "/data/downloads/live_archive_live_2026-08-16.secondary.mkv",
            {"duracao": "45.0s", "bitrate": "2200 kbps", "gaps": "0"},
        )

        _assert(len(sent_messages) == 1, "notify_stream_promoted deve enviar uma mensagem")
        msg = sent_messages[0]
        _assert("STREAM PROMOVIDO" in msg, "alerta deve conter STREAM PROMOVIDO")
        _assert("@example_creator" in msg, "alerta deve conter conta alvo")
        _assert("Fonte promovida: secondary-ffmpeg" in msg, "alerta deve conter fonte promovida")
        _assert("live_archive_live_2026-08-16.secondary.mkv" in msg, "alerta deve conter nome do arquivo promovido")
        _assert("duracao: 45.0s" in msg, "alerta deve conter detalhes de duracao")
        _assert("bitrate: 2200 kbps" in msg, "alerta deve conter detalhes de bitrate")
    finally:
        notifier.send_message = orig_send


def test_telegram_upload_succeeded_enriched_telemetry_content() -> None:
    import live_archive.notifier as notifier

    sent_messages: list[str] = []
    orig_send = notifier.send_message
    try:
        notifier.send_message = lambda text: sent_messages.append(text) or True

        notifier.notify_upload_succeeded(
            "example_creator",
            duration_seconds=185.5,
            size_mb=48.25,
            resolution="720x1280",
            bitrate_kbps=2130.0,
            format_name="matroska",
            source="secondary-ffmpeg",
            extra_stats={"Timestamp gaps": "0", "Score": "99.5"},
        )

        _assert(len(sent_messages) == 1, "notify_upload_succeeded deve enviar uma mensagem")
        msg = sent_messages[0]
        _assert("Upload concluido" in msg, "mensagem deve conter Upload concluido")
        _assert("@example_creator" in msg, "mensagem deve conter conta alvo")
        _assert("• Duracao: 185.5s (3.1 min)" in msg, "mensagem deve conter duracao formatada")
        _assert("• Tamanho: 48.25 MB" in msg, "mensagem deve conter tamanho em MB")
        _assert("• Resolucao: 720x1280" in msg, "mensagem deve conter resolucao")
        _assert("• Bitrate: 2130 kbps" in msg, "mensagem deve conter bitrate em kbps")
        _assert("• Formato: matroska" in msg, "mensagem deve conter formato")
        _assert("• Fonte de captura: secondary-ffmpeg" in msg, "mensagem deve conter fonte de captura")
        _assert("• Timestamp gaps: 0" in msg, "mensagem deve conter extra_stats")
        _assert("• Score: 99.5" in msg, "mensagem deve conter score de extra_stats")
    finally:
        notifier.send_message = orig_send


def test_telegram_recording_finalized_telemetry_content() -> None:
    import live_archive.notifier as notifier

    sent_messages: list[str] = []
    orig_send = notifier.send_message
    try:
        notifier.send_message = lambda text: sent_messages.append(text) or True

        notifier.notify_recording_finalized(
            "example_creator",
            filepath="/data/downloads/live_rec.mkv",
            duration_seconds=95.0,
            size_mb=25.5,
            resolution="1080x1920",
            bitrate_kbps=2250.0,
            format_name="matroska",
            source="manifest",
        )

        _assert(len(sent_messages) == 1, "notify_recording_finalized deve enviar uma mensagem")
        msg = sent_messages[0]
        _assert("GRAVACAO FINALIZADA" in msg, "mensagem deve conter GRAVACAO FINALIZADA")
        _assert("@example_creator" in msg, "mensagem deve conter conta alvo")
        _assert("live_rec.mkv" in msg, "mensagem deve conter nome do arquivo")
        _assert("• Duracao: 95.0s (1.6 min)" in msg, "mensagem deve conter duracao")
        _assert("• Tamanho: 25.50 MB" in msg, "mensagem deve conter tamanho")
        _assert("• Resolucao: 1080x1920" in msg, "mensagem deve conter resolucao")
        _assert("• Bitrate: 2250 kbps" in msg, "mensagem deve conter bitrate")
        _assert("• Formato: matroska" in msg, "mensagem deve conter formato")
        _assert("• Fonte: manifest" in msg, "mensagem deve conter fonte")
    finally:
        notifier.send_message = orig_send


def test_telegram_send_message_rate_limiting_and_429_backoff() -> None:
    import live_archive.notifier as notifier

    orig_token = notifier.TELEGRAM_BOT_TOKEN
    orig_chat = notifier.TELEGRAM_CHAT_ID
    orig_exec = notifier._execute_async_send
    orig_sleep = notifier.time.sleep

    attempts = 0
    sleeps: list[float] = []

    def fake_exec(coro_fn):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise Exception("Telegram API error: 429 Too Many Requests: retry after 1")
        return None

    try:
        notifier.TELEGRAM_BOT_TOKEN = "fake_bot_token"
        notifier.TELEGRAM_CHAT_ID = "fake_chat_id"
        notifier._execute_async_send = fake_exec
        notifier.time.sleep = lambda s: sleeps.append(s)

        ok = notifier.send_message("teste rate limit backoff", max_retries=3)

        _assert(ok is True, "send_message deve ter sucesso apos retry de 429")
        _assert(attempts == 2, f"esperadas 2 tentativas, obtido {attempts}")
        _assert(len(sleeps) >= 1, "sleep deve ter sido chamado para backoff")
        _assert(any(s >= 1.0 for s in sleeps), "sleep de retry_after deve ser >= 1.0s")
    finally:
        notifier.TELEGRAM_BOT_TOKEN = orig_token
        notifier.TELEGRAM_CHAT_ID = orig_chat
        notifier._execute_async_send = orig_exec
        notifier.time.sleep = orig_sleep


def test_telegram_execute_async_send_in_running_event_loop() -> None:
    import asyncio
    import live_archive.notifier as notifier

    async def sample_coro():
        await asyncio.sleep(0.01)
        return "async_ok"

    async def run_in_loop():
        return notifier._execute_async_send(sample_coro)

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(run_in_loop())
    finally:
        loop.close()


def main() -> int:
    tests = [
        test_runtime_paths,
        test_placeholder_accounts_do_not_pass_validation,
        test_missing_accounts_are_reported_once_without_critical_poll_crash,
        test_safe_deploy_refuses_to_restart_an_active_recorder,
        test_manifest_short_circuit,
        test_notification_account_resolves_only_after_push,
        test_live_info_identifier,
        test_live_identifier_extraction_prefers_urls_and_ids,
        test_auth_failure_quarantines_account_and_shared_egress,
        test_web_auth_failure_disables_all_transports,
        test_account_credential_changes_do_not_reenable_quarantined_accounts,
        test_unknown_round_does_not_send_false_account_recovery,
        test_live_detector_uses_one_account_per_round,
        test_live_detector_does_not_use_reels_for_offline_confirmation,
        test_live_detector_uses_one_story_feed_request_per_poll,
        test_live_detector_timeout_preserves_unknown_and_cools_down_account,
        test_live_detector_marks_story_feed_failure_as_unknown,
        test_story_feed_failure_uses_positive_user_info_fallback,
        test_story_feed_http_429_skips_user_info_fallback,
        test_story_feed_manual_verification_disables_authentication,
        test_story_feed_transient_failure_is_inconclusive,
        test_story_feed_timeout_is_not_swallowed_as_generic_failure,
        test_live_detector_returns_unknown_for_inconclusive_check,
        test_live_detector_captures_positive_on_selected_account,
        test_external_live_signal_provider_detects_positive_only,
        test_external_signal_provider_network_check_treats_offline_as_ok,
        test_doctor_includes_external_signal_network_check,
        test_doctor_reports_manifest_race_profile,
        test_capture_drill_exercises_real_downloader_without_instagram,
        test_task_identifier_propagation,
        test_ipc_server_propagates_live_identifier,
        test_pipeline_uses_identifier,
        test_fbns_uses_notification_account_and_never_profile_fallback,
        test_fbns_manifest_failure_stops_without_profile_or_retry,
        test_pipeline_can_suppress_intermediate_failure_alerts,
        test_pipeline_warns_on_suspicious_recording_but_uploads,
        test_pipeline_does_not_retry_after_successful_upload_state_failure,
        test_upload_retries_same_recording_file,
        test_uploader_discovers_recording_diagnostics,
        test_uploader_sends_diagnostics_to_drive_subfolder,
        test_uploader_reuses_existing_remote_recording,
        test_recovery_uploads_only_valid_media,
        test_part_recovery_preserves_container_suffix,
        test_invalid_download_artifacts_are_quarantined,
        test_find_download_result_ignores_diagnostic_sidecars,
        test_ytdlp_command_uses_ffmpeg_reconnect_args,
        test_ytdlp_watchdog_stops_stalled_process,
        test_ffmpeg_watchdog_preserves_growing_file_when_media_time_stalls,
        test_ytdlp_writes_progress_report_and_low_bitrate_warning,
        test_manifest_download_uses_single_direct_ffmpeg_capture,
        test_profile_download_resolves_manifest_before_ytdlp_fallback,
        test_secondary_recorder_logs_without_pipe_backpressure,
        test_mpd_analysis_extracts_best_video_representation,
        test_recording_quality_flags_low_bitrate_against_manifest,
        test_finalizer_preserves_audio_by_default,
        test_finalizer_preserves_original_when_replace_fails,
        test_pipeline_does_not_upload_when_download_finalization_fails,
        test_loop_interval_counts_from_iteration_start,
        test_legacy_lock_with_current_pid_is_stale,
        test_legacy_recording_lock_expires_quickly,
        test_compose_dashboard_has_ipc_socket,
        test_fbns_dockerignore_excludes_session,
        test_fbns_docker_build_is_reproducible,
        test_python_containers_run_unprivileged,
        test_ttyd_docs_match_files,
        test_dashboard_react_static_server_contract,
        test_dashboard_does_not_publish_external_project_links,
        test_doctor_checks_celery_worker,
        test_main_passes_full_fbns_health_to_handler,
        test_fbns_log_is_rate_limited,
        test_fbns_health_classifies_optional_states,
        test_operational_alerts_deduplicate_and_recover,
        test_retention_only_removes_confirmed_old_recordings,
        test_fbns_listener_syntax,
        test_account_is_usable_and_placeholder_filtering,
        test_account_pool_atomic_save_state,
        test_manifest_account_error_isolation,
        test_interrupted_stream_with_eof_warning_is_successfully_recovered,
        test_stream_duration_extracted_when_format_duration_missing,
        test_non_media_files_ignored_without_invalid_media_warnings,
        test_secondary_recorder_grace_period_and_termination,
        test_part_recovery_cleans_part_file_on_success,
        test_successful_download_without_false_missing_final_file_warning,
        test_fbns_passive_lifecycle_and_public_csrf_bootstrap,
        test_fbns_extract_live_identifier_deep_parsing,
        test_account_pool_exhaustion_behavior,
        test_account_pool_cooldown_and_rate_limit_rotation,
        test_comprehensive_placeholder_sanitization_all_fields,
        test_media_finalizer_handles_corrupt_and_truncated_streams,
        test_secondary_recorder_termination_escalation,
        test_operational_state_concurrent_multiprocess_locking,
        test_operational_state_concurrent_multithreaded_locking,
        test_operational_state_lock_timeout_resilience,
        test_operational_state_atomic_replacement_write,
        test_telegram_account_degraded_alert_content,
        test_telegram_stream_promoted_alert_content,
        test_telegram_upload_succeeded_enriched_telemetry_content,
        test_telegram_recording_finalized_telemetry_content,
        test_telegram_send_message_rate_limiting_and_429_backoff,
        test_telegram_execute_async_send_in_running_event_loop,
    ]

    for test in tests:
        test()
        print(f"[OK] {test.__name__}")

    print("Selftest final: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
