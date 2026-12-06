import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import live_archive.account_pool as account_pool
import live_archive.dashboard_accounts as dashboard_accounts
from live_archive.instagram_accounts import InstagramAccount


class ChallengeQuarantineTests(unittest.TestCase):
    def test_auth_failure_does_not_auto_clear_when_session_file_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            account = InstagramAccount(label="test", username="test", session_file=root / "session.json")
            with patch.object(account_pool, "STATE_FILE", root / "state.json"):
                pool = account_pool.AccountPool([account])
                pool.mark_auth_failed(account, scope="all", reason="auth_failed")
                self.assertTrue(pool._is_egress_on_cooldown())
                account.session_file.write_text("{}")
                pool = account_pool.AccountPool([account])
                self.assertTrue(pool._is_disabled(account, "web"))

    def test_challenge_pauses_every_account_on_shared_egress(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = InstagramAccount(label="first", username="first", session_file=root / "first.json")
            second = InstagramAccount(label="second", username="second", session_file=root / "second.json")
            with patch.object(account_pool, "STATE_FILE", root / "state.json"):
                pool = account_pool.AccountPool([first, second])
                pool.mark_auth_failed(first, scope="all", reason="challenge")
                self.assertTrue(pool._is_egress_on_cooldown())
                self.assertEqual(list(pool.iter_accounts_for_web_fallback()), [])
                state = json.loads((root / "state.json").read_text())
                self.assertIn("instagram", state["egress_cooldowns"])

    def test_recent_legacy_challenge_migrates_to_shared_egress_pause(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            updated = account_pool.datetime.now(account_pool.timezone.utc).isoformat()
            state = root / "state.json"
            state.write_text(json.dumps({
                "disabled": {"old-account": {"reason": "challenge", "updated_at": updated}},
            }), encoding="utf-8")
            account = InstagramAccount(label="test", username="test", session_file=root / "session.json")
            with patch.object(account_pool, "STATE_FILE", state):
                pool = account_pool.AccountPool([account])
                self.assertTrue(pool._is_egress_on_cooldown())

    def test_challenge_survives_session_change_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            account = InstagramAccount(label="test", username="test", session_file=root / "session.json")
            with patch.object(account_pool, "STATE_FILE", root / "state.json"):
                pool = account_pool.AccountPool([account])
                pool.mark_auth_failed(account, scope="all", reason="challenge")
                account.session_file.write_text("{}")
                pool = account_pool.AccountPool([account])
                self.assertTrue(pool._is_disabled(account, "private_api"))
                self.assertTrue(pool._is_disabled(account, "web"))

    def test_existing_challenge_is_migrated_before_credential_change(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state.json"
            state.write_text(json.dumps({"disabled": {"test": {"reason": "auth_failed", "scope": "all", "credential_revision": "old"}}, "last_checks": {"test": {"reason": "web_http_400_challenge_required"}}}))
            account = InstagramAccount(label="test", username="test", session_file=root / "session.json")
            with patch.object(account_pool, "STATE_FILE", state):
                pool = account_pool.AccountPool([account])
                self.assertTrue(pool._is_disabled(account, "web"))
                self.assertEqual(json.loads(state.read_text())["disabled"]["user:test"]["reason"], "challenge")

    def test_dashboard_edit_preserves_challenge(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state.json"
            state.write_text(json.dumps({"disabled": {"test": {"reason": "challenge"}}}))
            with patch.object(dashboard_accounts, "STATE_FILE", state):
                dashboard_accounts._clear_account_state("test", preserve_challenge=True)
                self.assertIn("test", json.loads(state.read_text())["disabled"])

    def test_dashboard_edit_preserves_auth_quarantine_and_cooldown_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state.json"
            state.write_text(json.dumps({
                "disabled": {"test": {"reason": "auth_failed", "scope": "all"}},
                "cooldowns": {"test": "2099-01-01T00:00:00+00:00"},
            }))
            with patch.object(dashboard_accounts, "STATE_FILE", state):
                dashboard_accounts._clear_account_state("test", preserve_challenge=True)
                saved = json.loads(state.read_text())
                self.assertIn("test", saved["disabled"])
                self.assertIn("test", saved["cooldowns"])
                dashboard_accounts._clear_account_state("test", preserve_challenge=False)
                saved = json.loads(state.read_text())
                self.assertNotIn("test", saved["disabled"])
                self.assertNotIn("test", saved["cooldowns"])

    def test_case_changed_label_migrates_challenge_by_username(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state.json"
            state.write_text(json.dumps({
                "disabled": {"Levi": {"reason": "challenge", "scope": "all", "updated_at": "2026-10-29T23:45:03+00:00"}},
                "last_checks": {
                    "levi": {"status": "unknown", "reason": "web_no_live_signal", "checked_at": "2026-10-25T04:18:00+00:00"},
                    "Levi": {"status": "unknown", "reason": "web_http_400_challenge_required", "checked_at": "2026-10-29T23:45:03+00:00"},
                },
            }), encoding="utf-8")
            account = InstagramAccount(label="levi", username="example_operator", session_file=root / "session.json", private_api_enabled=False)
            with patch.object(account_pool, "STATE_FILE", state):
                pool = account_pool.AccountPool([account])
                self.assertTrue(pool._is_disabled(account, "web"))
                self.assertEqual(list(pool.iter_accounts_for_web_fallback()), [])
                saved = json.loads(state.read_text(encoding="utf-8"))
                self.assertEqual(saved["disabled"]["user:example_operator"]["reason"], "challenge")
                self.assertNotIn("Levi", saved["disabled"])

    def test_dashboard_shows_legacy_case_variant_challenge(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = root / "session.json"
            session.write_text("{}", encoding="utf-8")
            accounts = root / "accounts.json"
            accounts.write_text(json.dumps({"accounts": [{
                "label": "levi", "username": "example_operator", "session_file": str(session),
            }]}), encoding="utf-8")
            state = root / "state.json"
            state.write_text(json.dumps({"disabled": {"Levi": {"reason": "challenge", "scope": "all"}}}), encoding="utf-8")
            with patch.object(dashboard_accounts, "INSTAGRAM_ACCOUNTS_FILE", accounts), patch.object(dashboard_accounts, "STATE_FILE", state):
                self.assertEqual(dashboard_accounts.list_accounts()[0]["health"]["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
