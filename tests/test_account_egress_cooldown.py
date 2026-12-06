import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import live_archive.account_pool as account_pool
from live_archive.instagram_accounts import InstagramAccount


class AccountEgressCooldownTests(unittest.TestCase):
    def test_429_pauses_all_accounts_across_both_transports_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_file = root / "state.json"
            session = root / "session.json"
            session.write_text("{}", encoding="utf-8")
            first = InstagramAccount(label="first", username="first_user", session_file=session)
            second = InstagramAccount(label="second", username="second_user", session_file=session)

            with patch.object(account_pool, "STATE_FILE", state_file):
                pool = account_pool.AccountPool([first, second])
                pool.mark_rate_limited(first)

                self.assertEqual(list(pool.iter_accounts_for_check()), [])
                self.assertEqual(list(pool.iter_accounts_for_web_fallback()), [])
                self.assertIn("pausa global de seguranca do egress", pool.status_summary())

                restarted_pool = account_pool.AccountPool([first, second])
                self.assertEqual(list(restarted_pool.iter_accounts_for_check()), [])
                self.assertEqual(
                    restarted_pool._state["egress_cooldowns"]["instagram"],
                    pool._state["egress_cooldowns"]["instagram"],
                )

    def test_stale_worker_write_does_not_erase_global_pause(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_file = root / "state.json"
            session = root / "session.json"
            session.write_text("{}", encoding="utf-8")
            first = InstagramAccount(label="first", username="first_user", session_file=session)
            second = InstagramAccount(label="second", username="second_user", session_file=session)

            with patch.object(account_pool, "STATE_FILE", state_file):
                poller_pool = account_pool.AccountPool([first, second])
                worker_pool = account_pool.AccountPool([first, second])
                poller_pool.mark_rate_limited(first)

                # Simulate a different process saving a last-check record from stale memory.
                worker_pool.record_check(second, "unknown", "request_error")
                restarted_pool = account_pool.AccountPool([first, second])
                self.assertEqual(list(restarted_pool.iter_accounts_for_check()), [])


if __name__ == "__main__":
    unittest.main()
