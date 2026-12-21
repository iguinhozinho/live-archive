import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from live_archive.fbns_listener import listener


class FakeFbns:
    def __init__(self):
        self.subscriptions = []
        self.registered = []
        self.auth = type("Auth", (), {"to_settings": lambda self: {"device_id": "fake"}})()

    def subscribe(self, topic):
        self.subscriptions.append(topic)

    def register_token(self):
        return "push-token"

    def register_push_token(self, token):
        self.registered.append(token)


class FakeClient:
    def __init__(self):
        self.fbns = FakeFbns()
        self.settings = {}
        self.phone_id = "fake-phone-id"
        self.user_id = 42

    def fbns_connect(self, **kwargs):
        self.connect_kwargs = kwargs
        return self.fbns

    def fbns_on(self, event, handler):
        self.push_handler = handler


class FbnsListenerTests(unittest.TestCase):
    def test_requires_notification_only_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sessions").mkdir()
            capture = root / "sessions" / "capture.json"
            notify = root / "sessions" / "notify.json"
            capture.write_text("{}", encoding="utf-8")
            notify.write_text("{}", encoding="utf-8")
            config = root / "accounts.json"
            config.write_text(json.dumps({"accounts": [
                {"label": "capture", "role": "capture", "session_file": str(capture)},
                {"label": "notify", "role": "notification_only", "session_file": str(notify)},
            ]}), encoding="utf-8")

            path, label = listener.resolve_notification_session(config, str(notify), root)
            self.assertEqual(path, notify.resolve())
            self.assertEqual(label, "notify")
            with self.assertRaises(RuntimeError):
                listener.resolve_notification_session(config, str(capture), root)

    def test_extracts_live_identifier_from_nested_push(self):
        self.assertEqual(
            listener._extract_live_identifier({"data": {"broadcast_id": 1234}}),
            "1234",
        )
        self.assertEqual(
            listener._extract_live_identifier({"live": {"dash_playback_url": "https://cdn.example/live.mpd"}}),
            None,
        )

    def test_passive_connection_reuses_preprovisioned_push_state(self):
        client = FakeClient()
        cached = {"push_token": "cached", "fbns_auth": {"user_id": 1}}
        with patch.object(listener, "_write_auth_state") as save:
            listener._connect_passively(client, cached, "fingerprint", "account-fingerprint", "notify")
        self.assertEqual(client.connect_kwargs["register"], False)
        self.assertEqual(client.connect_kwargs["auth"].user_id, 0)
        self.assertEqual(client.fbns.subscriptions, [listener.FBNSTopics.MESSAGE])
        self.assertEqual(client.fbns.registered, [])
        self.assertEqual(cached["account_fingerprint"], "account-fingerprint")
        self.assertEqual(cached["source_account_label"], "notify")
        save.assert_called_once()

    def test_missing_provisioned_state_never_registers_or_connects(self):
        client = FakeClient()
        state = {}
        with self.assertRaisesRegex(RuntimeError, "No previously provisioned FBNS state"):
            listener._connect_passively(client, state, "fingerprint")
        self.assertFalse(hasattr(client, "connect_kwargs"))
        self.assertEqual(client.fbns.registered, [])

    def test_uncertain_registration_still_allows_passive_connect_without_registering(self):
        client = FakeClient()
        state = {
            "registration_pending": True,
            "push_token": "previous",
            "fbns_auth": {"user_id": 1},
        }
        listener._connect_passively(client, state, "fingerprint", "stable-account", "notify")
        self.assertEqual(client.connect_kwargs["register"], False)
        self.assertEqual(client.fbns.registered, [])

    def test_pending_registration_does_not_prevent_mqtt_retries(self):
        exc = TimeoutError("temporary socket timeout")
        self.assertFalse(listener._mqtt_credentials_rejected(exc))
        self.assertFalse(listener._mqtt_credentials_rejected(ConnectionError("connection reset")))

    def test_session_rotation_keeps_stable_account_fingerprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = Path(tmp) / "session.json"
            settings = {
                "authorization_data": {"ds_user_id": "123456"},
                "cookies": {"sessionid": "123456:first:token"},
            }
            session.write_text(json.dumps(settings), encoding="utf-8")
            before = listener._account_fingerprint(session)
            settings["cookies"]["sessionid"] = "123456:rotated:newtoken"
            session.write_text(json.dumps(settings), encoding="utf-8")
            self.assertEqual(listener._account_fingerprint(session), before)

    def test_auth_state_reuses_same_account_after_session_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "auth.json"
            state = {
                "session_fingerprint": "old-cookie",
                "account_fingerprint": "same-account",
                "source_account_label": "notify",
                "push_token": "opaque",
                "fbns_auth": {"device_id": "opaque"},
            }
            state_path.write_text(json.dumps(state), encoding="utf-8")
            loaded = listener._read_auth_state(
                state_path,
                "new-cookie",
                "same-account",
                "notify",
            )
            self.assertEqual(loaded, state)
            self.assertEqual(
                listener._read_auth_state(state_path, "new-cookie", "different-account", "notify"),
                {},
            )

    def test_legacy_state_migration_is_explicit_and_requires_cached_device_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "auth.json"
            state = {
                "session_fingerprint": "old-cookie",
                "push_token": "opaque",
                "fbns_auth": {"device_id": "opaque"},
                "registration_pending": True,
            }
            state_path.write_text(json.dumps(state), encoding="utf-8")
            self.assertEqual(
                listener._read_auth_state(state_path, "new-cookie", "account", "notify"),
                {},
            )
            migrated = listener._read_auth_state(
                state_path,
                "new-cookie",
                "account",
                "notify",
                allow_legacy_migration=True,
            )
            self.assertTrue(migrated.get("_legacy_state_migration"))
            self.assertEqual(migrated["push_token"], "opaque")

    def test_uncertain_push_registration_heartbeat_is_degraded(self):
        with patch.object(listener, "write_heartbeat") as heartbeat:
            listener._write_connection_heartbeat({"registration_pending": True})
        heartbeat.assert_called_once_with(
            "degraded",
            {
                "reason": "push_registration_uncertain",
                "connection": "connected",
                "push_registration_confirmed": False,
            },
        )

    def test_confirmed_push_registration_heartbeat_is_connected(self):
        with patch.object(listener, "write_heartbeat") as heartbeat:
            listener._write_connection_heartbeat({"registration_pending": False})
        heartbeat.assert_called_once_with(
            "connected",
            {"method": "instagrapi_fbns", "push_registration_confirmed": True},
        )

    def test_received_push_confirms_pending_registration_without_http(self):
        state = {
            "registration_pending": True,
            "push_token": "opaque",
            "fbns_auth": {"device_id": "opaque"},
        }
        with patch.object(listener, "_write_auth_state", return_value=True) as save, patch.object(
            listener, "write_heartbeat"
        ) as heartbeat, patch.object(listener, "_on_push") as dispatch:
            handler = listener._make_push_handler(
                state,
                "cookie-fingerprint",
                "account-fingerprint",
                "notify",
                Path("state.json"),
            )
            handler({"collapse_key": "direct_v2_message"})
        self.assertFalse(state["registration_pending"])
        self.assertEqual(state["account_fingerprint"], "account-fingerprint")
        save.assert_called_once()
        heartbeat.assert_called_once_with(
            "connected",
            {
                "method": "instagrapi_fbns",
                "push_registration_confirmed": True,
                "confirmation": "push_received",
            },
        )
        dispatch.assert_called_once_with({"collapse_key": "direct_v2_message"})

    def test_safe_error_summary_only_exposes_mqtt_code(self):
        exc = ConnectionError("FBNS MQTT connect failed: 5 sessionid=secret-value")
        self.assertEqual(listener._safe_error_summary(exc), "FBNS MQTT connect failed: 5")

    def test_mqtt_auth_rejection_is_terminal_but_transport_failure_is_not(self):
        self.assertTrue(listener._mqtt_credentials_rejected(ConnectionError("FBNS MQTT connect failed: 4")))
        self.assertTrue(listener._mqtt_credentials_rejected(ConnectionError("FBNS MQTT connect failed: 5")))
        self.assertFalse(listener._mqtt_credentials_rejected(ConnectionError("FBNS MQTT connect failed: 3")))
        self.assertFalse(listener._mqtt_credentials_rejected(TimeoutError("timed out")))

    def test_repeated_disconnects_back_off_then_auth_rejection_holds(self):
        class StopListener(BaseException):
            pass

        client = Mock()
        client.fbns_read_once.side_effect = ConnectionError("network lost")
        with patch.multiple(
            listener,
            resolve_notification_session=Mock(return_value=(Path("test.json"), "test")),
            _session_fingerprint=Mock(return_value="test"),
            _account_fingerprint=Mock(return_value="test"),
            _read_auth_state=Mock(return_value={"push_token": "test", "fbns_auth": {"data": "test"}}),
            _make_client=Mock(return_value=client),
        ), patch.object(listener, "_connect_passively", side_effect=[
            Mock(), Mock(), ConnectionError("FBNS MQTT connect failed: 5"),
        ]) as connect, patch.object(listener, "write_heartbeat") as heartbeat, patch.object(
            listener.random, "uniform", return_value=0
        ), patch.object(listener.time, "sleep", side_effect=[None, None]) as sleep:
            reason, details = listener.listen()

        self.assertEqual(sleep.call_args_list, [call(5), call(10)])
        self.assertEqual(connect.call_count, 3)
        self.assertEqual(reason, "fbns_credentials_rejected")

    def test_missing_identity_before_registration(self):
        with patch.multiple(listener, AUTH_STATE_FILE=Mock(),
                            resolve_notification_session=Mock(return_value=(Mock(), "test")),
                            _session_fingerprint=Mock(), _account_fingerprint=Mock(),
                            _read_auth_state=Mock(return_value={}), _make_client=Mock()):
            listener.AUTH_STATE_FILE.exists.return_value = False
            path, _ = listener.resolve_notification_session()
            path.read_text.return_value = '{"uuids":{"phone_id":"test"}}'
            self.assertEqual(listener.listen()[0], "device_identity_missing")
            path.read_text.return_value = '{"uuids":{"phone_id":"a","uuid":"b","android_device_id":"c"}}'
            self.assertEqual(listener.listen()[0], "state_missing")
            listener._make_client.assert_not_called()

    def test_listener_source_has_no_authenticated_or_registration_http_calls(self):
        source = Path(listener.__file__).read_text(encoding="utf-8")
        for forbidden in (
            "requests.Session",
            "requests.get",
            "user_info_v1(",
            "login_by_sessionid(",
            "register_push_token(",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, source)
        self.assertIn("register=False", source)


if __name__ == "__main__":
    unittest.main()
