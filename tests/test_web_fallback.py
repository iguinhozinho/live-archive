import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import live_archive.monitor as monitor
from live_archive.account_pool import AccountPool
from live_archive.instagram_accounts import InstagramAccount


class WebFallbackTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(monitor, "_known_target_user_ids", {"example_creator": "123456789"}))

    def test_http_failure_is_unknown_and_does_not_blame_whole_pool(self):
        pool = Mock()
        pool.iter_accounts_for_check.return_value = iter([])
        pool.iter_accounts_for_web_fallback.return_value = iter([InstagramAccount(label="fallback_a")])
        with patch.object(monitor, "get_account_pool", return_value=pool), patch.object(
            monitor, "_web_reels_live_identifier", side_effect=monitor.WebCheckFailed("web_http_400_unclassified")
        ):
            result = monitor.is_user_live("example_creator")
        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.reason, "web_check_failed:web_http_400_unclassified")
        pool.mark_auth_failed.assert_not_called()

    def test_technical_failure_does_not_consume_next_web_account_in_same_round(self):
        pool = Mock()
        pool.iter_accounts_for_check.return_value = iter([])
        accounts = [InstagramAccount(label="fallback_a"), InstagramAccount(label="fallback_b")]
        pool.iter_accounts_for_web_fallback.return_value = iter(accounts)
        with patch.object(monitor, "get_account_pool", return_value=pool), patch.object(
            monitor,
            "_web_reels_live_identifier",
            side_effect=monitor.WebCheckFailed("web_http_400_unclassified"),
        ) as check:
            result = monitor.is_user_live("example_creator")
        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.reason, "web_check_failed:web_http_400_unclassified")
        self.assertEqual(check.call_count, 1)

    def test_checkpoint_disables_web_account_until_manual_session_update(self):
        pool = Mock()
        pool.iter_accounts_for_check.return_value = iter([])
        account = InstagramAccount(label="fallback_a")
        pool.iter_accounts_for_web_fallback.return_value = iter([account])
        with patch.object(monitor, "get_account_pool", return_value=pool), patch.object(
            monitor,
            "_web_reels_live_identifier",
            side_effect=monitor.WebCheckFailed("web_http_400_checkpoint_required"),
        ):
            result = monitor.is_user_live("example_creator")
        self.assertEqual(result.status, "unknown")
        pool.mark_auth_failed.assert_called_once_with(account, scope="all", reason="challenge")

    def test_http_401_disables_web_account_until_manual_session_update(self):
        pool = Mock()
        pool.iter_accounts_for_check.return_value = iter([])
        account = InstagramAccount(label="fallback_a")
        pool.iter_accounts_for_web_fallback.return_value = iter([account])
        with patch.object(monitor, "get_account_pool", return_value=pool), patch.object(
            monitor,
            "_web_reels_live_identifier",
            side_effect=monitor.WebCheckFailed("web_http_401_unclassified"),
        ):
            result = monitor.is_user_live("example_creator")
        self.assertEqual(result.status, "unknown")
        pool.mark_auth_failed.assert_called_once_with(account, scope="all")

    def test_too_many_redirects_are_classified_as_auth_failure(self):
        pool = Mock()
        pool.iter_accounts_for_check.return_value = iter([])
        account = InstagramAccount(label="fallback_a")
        pool.iter_accounts_for_web_fallback.return_value = iter([account])
        with patch.object(monitor, "get_account_pool", return_value=pool), patch.object(
            monitor,
            "_web_reels_live_identifier",
            side_effect=monitor.WebCheckFailed("web_too_many_redirects"),
        ):
            result = monitor.is_user_live("example_creator")
        self.assertEqual(result.status, "unknown")
        pool.mark_auth_failed.assert_called_once_with(account, scope="all")

    def test_reachable_first_account_does_not_consume_second_account(self):
        pool = Mock()
        pool.iter_accounts_for_check.return_value = iter([])
        accounts = [InstagramAccount(label="fallback_a"), InstagramAccount(label="fallback_b")]
        pool.iter_accounts_for_web_fallback.return_value = iter(accounts)
        with patch.object(monitor, "get_account_pool", return_value=pool), patch.object(
            monitor, "_web_reels_live_identifier", return_value=(True, None)
        ) as check:
            result = monitor.is_user_live("example_creator")
        self.assertEqual(result.status, "unknown")
        self.assertEqual(check.call_count, 1)

    def test_error_payloads_are_not_healthy_and_do_not_leak_secrets(self):
        cases = [
            (400, {"message": "secret-cookie-value"}, "web_http_400_unclassified"),
            (200, {"message": "login_required"}, "web_http_200_login_required"),
            (200, {"status": "ok"}, "web_unexpected_schema"),
            (200, {"status": "fail", "broadcasts": []}, "web_invalid_payload"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            account = self._account(directory)
            for status, payload, reason in cases:
                with self.subTest(reason=reason):
                    response = Mock(status_code=status)
                    response.json.return_value = payload
                    with patch.object(monitor.requests, "get", return_value=response):
                        with self.assertRaisesRegex(monitor.WebCheckFailed, reason):
                            monitor._web_reels_live_identifier(account, "example_creator")

    def test_web_only_account_skips_private_rotation(self):
        account = InstagramAccount(
            label="primary",
            username="viewer",
            session_id="123:session",
            private_api_enabled=False,
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "live_archive.account_pool.STATE_FILE", Path(directory) / "state.json"
        ):
            pool = AccountPool([account])
            self.assertEqual(list(pool.iter_accounts_for_check()), [])
            self.assertIsNone(pool.next_account_for_web_fallback())
            self.assertIn("sem polling autenticado", pool.status_summary())

    def test_private_mobile_endpoint_refuses_web_only_account_before_network(self):
        account = InstagramAccount(
            label="web-only",
            session_id="123:session",
            private_api_enabled=False,
        )
        with patch.object(monitor.requests, "get") as request:
            with self.assertRaisesRegex(monitor.WebCheckFailed, "private_api_disabled"):
                monitor._web_reels_live_identifier(account, "example_creator")
        request.assert_not_called()

    def test_detector_does_not_use_private_mobile_route_when_disabled(self):
        account = InstagramAccount(
            label="web-only",
            session_id="123:session",
            private_api_enabled=False,
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "live_archive.account_pool.STATE_FILE", Path(directory) / "state.json"
        ):
            pool = AccountPool([account])
            with patch.object(monitor, "get_account_pool", return_value=pool), patch.object(
                monitor, "_web_reels_live_identifier"
            ) as detector:
                result = monitor.is_user_live("example_creator")

        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.reason, "private_api_disabled_no_safe_web_detector")
        detector.assert_not_called()

    def test_web_fallback_skips_auth_disabled_account(self):
        account = InstagramAccount(
            label="fallback_a",
            username="viewer",
            session_id="123:session",
            private_api_enabled=False,
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "live_archive.account_pool.STATE_FILE", Path(directory) / "state.json"
        ):
            pool = AccountPool([account])
            pool.mark_auth_failed(account)
            self.assertEqual(list(pool.iter_accounts_for_web_fallback()), [])

    def _account(self, directory: str) -> InstagramAccount:
        session_file = Path(directory) / "primary.json"
        session_file.write_text(json.dumps({"cookies": {"sessionid": "valid-test-cookie"}}))
        return InstagramAccount(label="primary", session_file=session_file)

    def test_detects_live_identifier_from_dedicated_live_tray(self):
        with tempfile.TemporaryDirectory() as directory:
            account = self._account(directory)
            response = Mock(status_code=200)
            response.json.return_value = {
                "status": "ok",
                "broadcasts": [
                    {
                        "id": "987",
                        "broadcast_status": "active",
                        "broadcast_owner": {"pk": "123456789", "username": "example_creator"},
                        "dash_playback_url": "https://cdn/live.mpd",
                    }
                ],
            }
            with patch.object(monitor.requests, "get", return_value=response):
                reachable, identifier = monitor._web_reels_live_identifier(
                    account, "example_creator"
                )
            self.assertTrue(reachable)
            self.assertEqual(identifier, "https://cdn/live.mpd")

    def test_web_fallback_reuses_complete_persistent_cookie_jar(self):
        with tempfile.TemporaryDirectory() as directory:
            session_file = Path(directory) / "primary.json"
            session_file.write_text(
                json.dumps(
                    {
                        "cookies": {
                            "sessionid": "123:session",
                            "csrftoken": "csrf-token",
                            "mid": "mid-token",
                        }
                    }
                )
            )
            account = InstagramAccount(label="primary", session_file=session_file)
            response = Mock(status_code=200)
            response.json.return_value = {"status": "ok", "broadcasts": []}
            with patch.object(monitor.requests, "get", return_value=response) as request:
                monitor._web_reels_live_identifier(account, "example_creator")

            sent_cookies = request.call_args.kwargs["cookies"]
            self.assertIn("/live/reels_tray_broadcasts/", request.call_args_list[0].args[0])
            self.assertEqual(sent_cookies["sessionid"], "123:session")
            self.assertEqual(sent_cookies["ds_user_id"], "123")
            self.assertEqual(sent_cookies["csrftoken"], "csrf-token")
            self.assertEqual(request.call_args.kwargs["headers"]["X-CSRFToken"], "csrf-token")
            self.assertEqual(
                request.call_args.kwargs["headers"]["X-IG-App-ID"],
                "567067343352427",
            )

    def test_shared_cookie_jar_cannot_mix_account_identity_cookies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session_file = root / "account.json"
            session_file.write_text(
                json.dumps(
                    {
                        "cookies": {
                            "sessionid": "111:account-session",
                            "ds_user_id": "111",
                            "rur": "account-rur",
                        }
                    }
                )
            )
            shared_cookie_file = root / "shared-cookies.txt"
            shared_cookie_file.write_text(
                "# Netscape HTTP Cookie File\n"
                ".instagram.com\tTRUE\t/\tTRUE\t0\t"
                "sessionid\t222:other-account-session\n"
                ".instagram.com\tTRUE\t/\tTRUE\t0\t"
                "ds_user_id\t222\n"
                ".instagram.com\tTRUE\t/\tTRUE\t0\t"
                "csrftoken\tshared-csrf\n"
            )
            account = InstagramAccount(
                label="account-111",
                session_file=session_file,
                cookies_file=shared_cookie_file,
            )

            cookies = monitor._web_cookies_for_account(account)

            self.assertEqual(cookies["sessionid"], "111:account-session")
            self.assertEqual(cookies["ds_user_id"], "111")
            self.assertEqual(cookies["rur"], "account-rur")
            self.assertNotIn("csrftoken", cookies)

    def test_matching_cookie_jar_supplements_same_account_session(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session_file = root / "account.json"
            session_file.write_text(
                json.dumps({"cookies": {"sessionid": "111:account-session"}})
            )
            cookie_file = root / "account-cookies.txt"
            cookie_file.write_text(
                "# Netscape HTTP Cookie File\n"
                ".instagram.com\tTRUE\t/\tTRUE\t0\t"
                "ds_user_id\t111\n"
                ".instagram.com\tTRUE\t/\tTRUE\t0\t"
                "csrftoken\taccount-csrf\n"
            )
            account = InstagramAccount(
                label="account-111",
                session_file=session_file,
                cookies_file=cookie_file,
            )

            cookies = monitor._web_cookies_for_account(account)

            self.assertEqual(cookies["sessionid"], "111:account-session")
            self.assertEqual(cookies["ds_user_id"], "111")
            self.assertEqual(cookies["csrftoken"], "account-csrf")

    def test_explicit_account_session_id_overrides_stale_session_cookie(self):
        with tempfile.TemporaryDirectory() as directory:
            session_file = Path(directory) / "account.json"
            session_file.write_text(
                json.dumps(
                    {
                        "cookies": {
                            "sessionid": "111:old-session",
                            "ds_user_id": "111",
                        }
                    }
                )
            )
            account = InstagramAccount(
                label="account-333",
                session_id="333:new-session",
                session_file=session_file,
            )

            cookies = monitor._web_cookies_for_account(account)

            self.assertEqual(cookies["sessionid"], "333:new-session")
            self.assertEqual(cookies["ds_user_id"], "333")

    def test_no_live_signal_is_reachable_but_inconclusive(self):
        with tempfile.TemporaryDirectory() as directory:
            account = self._account(directory)
            response = Mock(status_code=200)
            response.json.return_value = {
                "status": "ok",
                "broadcasts": [],
            }
            with patch.object(monitor.requests, "get", return_value=response):
                reachable, identifier = monitor._web_reels_live_identifier(
                    account, "example_creator"
                )
            self.assertTrue(reachable)
            self.assertIsNone(identifier)


if __name__ == "__main__":
    unittest.main()
