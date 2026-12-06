import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import live_archive.main as main
import live_archive.monitor as monitor
import live_archive.notifier as notifier
import live_archive.operational_state as operational_state


class AuthenticationAlertDedupTests(unittest.TestCase):
    def test_poller_notifies_only_after_real_outage(self):
        healthy = monitor.LiveCheckResult(False, None, "offline")
        unavailable = monitor.LiveCheckResult(False, None, "unavailable")
        unknown = monitor.LiveCheckResult(False, None, "unknown")
        with tempfile.TemporaryDirectory() as directory, patch.object(
            operational_state, "STATE_FILE", Path(directory) / "state.json"
        ), patch.object(notifier, "notify_accounts_recovered") as recovered, patch.object(
            notifier, "notify_authentication_failed"
        ) as failed:
            main._handle_account_availability(healthy)
            recovered.assert_not_called()
            main._handle_account_availability(unavailable)
            main._handle_account_availability(unavailable)
            main._handle_account_availability(unknown)
            recovered.assert_not_called()
            main._handle_account_availability(healthy)
            main._handle_account_availability(healthy)
            recovered.assert_called_once_with()
            failed.assert_called_once()

    def test_initial_healthy_state_does_not_report_recovery(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            operational_state, "STATE_FILE", Path(directory) / "state.json"
        ):
            transition = operational_state.transition_alert
            self.assertFalse(transition("accounts_unavailable", "false", initial="false"))
            self.assertTrue(transition("accounts_unavailable", "true"))
            self.assertTrue(transition("accounts_unavailable", "false", initial="false"))
            self.assertFalse(transition("accounts_unavailable", "false", initial="false"))

    def test_auth_alert_sends_once_until_account_recovers(self):
        account = SimpleNamespace(label="backup", username="backup.user")
        with tempfile.TemporaryDirectory() as temporary_dir:
            state_file = Path(temporary_dir) / "operational_state.json"
            with patch.object(operational_state, "STATE_FILE", state_file), patch.object(
                notifier, "notify_authentication_failed", return_value=True
            ) as send_alert:
                monitor._notify_authentication_failed_once(account, "login_required")
                monitor._notify_authentication_failed_once(account, "login_required")
                self.assertEqual(send_alert.call_count, 1)

                monitor._clear_account_auth_alert(account)
                monitor._notify_authentication_failed_once(account, "login_required")
                self.assertEqual(send_alert.call_count, 2)

    def test_auth_and_disk_alert_helpers_deduplicate_persistently(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            state_file = Path(temporary_dir) / "operational_state.json"
            with patch.object(operational_state, "STATE_FILE", state_file), patch.object(
                notifier, "notify_authentication_failed", return_value=True
            ) as auth_send, patch.object(notifier, "send_message") as telegram_send:
                notifier.notify_authentication_failed_once("user:backup.user", "login_required")
                notifier.notify_authentication_failed_once("user:backup.user", "login_required")
                notifier.clear_authentication_alert("user:backup.user")
                notifier.notify_authentication_failed_once("user:backup.user", "login_required")
                self.assertEqual(auth_send.call_count, 2)

                notifier.notify_low_disk_space("/data", 1.0, 2.0)
                notifier.notify_low_disk_space("/data", 1.0, 2.0)
                self.assertEqual(telegram_send.call_count, 1)

    def test_inconclusive_alert_cooldown_survives_repeated_rounds(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            state_file = Path(temporary_dir) / "operational_state.json"
            with patch.object(operational_state, "STATE_FILE", state_file), patch(
                "live_archive.operational_state.time.time", side_effect=[1000, 1001, 1000 + 6 * 60 * 60]
            ):
                self.assertTrue(operational_state.alert_cooldown_elapsed("inconclusive", 6 * 60 * 60))
                self.assertFalse(operational_state.alert_cooldown_elapsed("inconclusive", 6 * 60 * 60))
                self.assertTrue(operational_state.alert_cooldown_elapsed("inconclusive", 6 * 60 * 60))


if __name__ == "__main__":
    unittest.main()
