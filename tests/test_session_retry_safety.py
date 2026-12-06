import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import live_archive.monitor as monitor
from live_archive.instagram_accounts import InstagramAccount


class SessionRetrySafetyTests(unittest.TestCase):
    def test_new_client_disables_automatic_retries_in_both_transports(self):
        client = Mock()
        with patch.object(monitor, "Client", return_value=client) as client_factory:
            result = monitor._new_client()

        self.assertIs(result, client)
        client_factory.assert_called_once_with(private_transport="requests")
        client.set_retry_config.assert_called_once_with(
            public_request_retries_count=1,
            public_request_retries_timeout=0,
            session_retry_total=0,
            session_retry_backoff_factor=0,
            session_retry_statuses=[],
        )

    def test_legacy_saved_retries_are_overridden_without_auth_request(self):
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory) / "session.json"
            session.write_text("{}")
            account = InstagramAccount(label="restore", username="restore", session_file=session)
            events = []
            client = Mock()
            client.get_settings.return_value = {"device_settings": {"model": "phone"}, "uuids": {"uuid": "saved"}}
            client.set_retry_config.side_effect = lambda **kwargs: events.append(("retry_config", kwargs))
            client.load_settings.side_effect = lambda path: events.append(("load", path))
            client.dump_settings.side_effect = lambda path: events.append(("save", path))

            with patch.object(monitor, "_new_client", return_value=client):
                result = monitor._login_with_session_file(account)

            self.assertIs(result, client)
            event_names = [name for name, _ in events]
            self.assertLess(event_names.index("load"), event_names.index("retry_config"))
            retry_settings = next(value for name, value in events if name == "retry_config")
            self.assertEqual(retry_settings["session_retry_total"], 0)
            self.assertEqual(retry_settings["session_retry_statuses"], [])
            self.assertEqual(retry_settings["public_request_retries_count"], 1)

    def test_real_saved_session_adapters_have_no_429_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory) / "session.json"
            account = InstagramAccount(label="restore", username="restore", session_file=session)
            legacy = monitor.Client()
            legacy.set_retry_config(
                public_request_retries_count=3,
                public_request_retries_timeout=2,
                session_retry_total=3,
                session_retry_backoff_factor=2,
                session_retry_statuses=[429, 500, 502, 503, 504],
            )
            legacy.dump_settings(str(session))

            restored = monitor._login_with_session_file(account)

            self.assertEqual(restored.public_request_retries_count, 1)
            self.assertEqual(restored.session_retry_total, 0)
            self.assertEqual(restored.session_retry_statuses, [])
            for requests_session in (restored.private, restored.public):
                policy = requests_session.get_adapter("https://").max_retries
                self.assertEqual(policy.total, 0)
                self.assertFalse(policy.status_forcelist)

    def test_challenge_stops_other_authentication_methods(self):
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory) / "session.json"
            session.write_text("{}")
            account = InstagramAccount(label="test", session_file=session, username="test", password="password", session_id="session")
            suspended_error = type("AccountSuspended", (Exception,), {})
            error = suspended_error("challenge_required")
            with patch.object(monitor, "_login_with_session_file", side_effect=error):
                with self.assertRaisesRegex(Exception, "challenge_required"):
                    monitor.get_client(account, force_reauth=True)

    def test_login_required_stops_all_automatic_authentication_fallbacks(self):
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory) / "session.json"
            session.write_text("{}")
            account = InstagramAccount(
                label="test_fallback",
                session_file=session,
                username="test",
                password="password",
                session_id="session",
            )
            with patch.object(
                monitor,
                "_login_with_session_file",
                side_effect=monitor.LoginRequired("login_required"),
            ):
                with self.assertRaisesRegex(monitor.LoginRequired, "login_required"):
                    monitor.get_client(account, force_reauth=True)

    def test_transient_session_restore_failure_is_inconclusive_not_auth_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory) / "session.json"
            session.write_text("{}")
            account = InstagramAccount(
                label="transient",
                session_file=session,
                username="test",
                password="password",
                session_id="session",
            )
            with patch.object(
                monitor,
                "_login_with_session_file",
                side_effect=OSError("temporary network failure"),
            ):
                with self.assertRaisesRegex(
                    monitor.LiveCheckInconclusive,
                    "restauracao_de_sessao_inconclusiva",
                ):
                    monitor.get_client(account, force_reauth=True)

    def test_client_cache_is_reloaded_after_dashboard_updates_session_file(self):
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory) / "session.json"
            session.write_text('{"cookies": {"sessionid": "old"}}', encoding="utf-8")
            account = InstagramAccount(label="refresh", username="refresh", session_file=session)
            first, second = Mock(), Mock()
            original_clients = dict(monitor._clients)
            original_signatures = dict(monitor._client_session_signatures)
            try:
                monitor._clients.clear()
                monitor._client_session_signatures.clear()
                with patch.object(monitor, "_login_with_session_file", side_effect=[first, second]) as restore:
                    self.assertIs(monitor.get_client(account), first)
                    session.write_text('{"cookies": {"sessionid": "newer-value"}}', encoding="utf-8")
                    self.assertIs(monitor.get_client(account), second)
                self.assertEqual(restore.call_count, 2)
            finally:
                monitor._clients.clear()
                monitor._clients.update(original_clients)
                monitor._client_session_signatures.clear()
                monitor._client_session_signatures.update(original_signatures)


if __name__ == "__main__":
    unittest.main()
