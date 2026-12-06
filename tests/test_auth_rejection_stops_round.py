import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import live_archive.monitor as monitor
from live_archive.instagram_accounts import InstagramAccount


class AuthRejectionStopsRoundTests(unittest.TestCase):
    def test_known_target_id_avoids_extra_username_lookup(self):
        client = Mock()
        with patch.object(monitor, "_user_id_cache", {}), patch.object(monitor, "_known_target_user_ids", {"example_creator": "123456789"}):
            self.assertEqual(monitor._resolve_user_id(client, "example_creator"), "123456789")
        client.user_id_from_username.assert_not_called()

    def test_story_feed_challenge_stops_the_round_without_extra_routes(self):
        account = InstagramAccount(label="capture")
        client = SimpleNamespace(private_request=Mock(side_effect=monitor.ChallengeRequired("challenge_required")))
        with patch.object(monitor, "get_client", return_value=client), patch.object(
            monitor, "_resolve_user_id", return_value="123"
        ):
            with self.assertRaises(monitor.ChallengeRequired):
                monitor._check_live_with_account(account, "example_creator")
        client.private_request.assert_called_once_with("feed/user/123/story/")

    def test_http_401_story_rejection_is_quarantinable_auth_failure(self):
        account = InstagramAccount(label="capture")
        client = SimpleNamespace(
            private_request=Mock(side_effect=RuntimeError("HTTP 401 Unauthorized")),
        )
        with patch.object(monitor, "get_client", return_value=client), patch.object(
            monitor, "_resolve_user_id", return_value="123"
        ):
            with self.assertRaises(monitor.LoginRequired):
                monitor._check_live_with_account(account, "example_creator")
        client.private_request.assert_called_once()

    def test_http_429_story_rejection_becomes_rate_limit(self):
        account = InstagramAccount(label="capture")
        client = SimpleNamespace(
            private_request=Mock(side_effect=RuntimeError("HTTP 429 Too Many Requests")),
        )
        with patch.object(monitor, "get_client", return_value=client), patch.object(
            monitor, "_resolve_user_id", return_value="123"
        ):
            with self.assertRaises(monitor.PleaseWaitFewMinutes):
                monitor._check_live_with_account(account, "example_creator")
        client.private_request.assert_called_once()

    def test_normal_poll_uses_exactly_one_authenticated_story_request(self):
        account = InstagramAccount(label="capture")
        client = SimpleNamespace(private_request=Mock(return_value={
            "broadcasts": [{"dash_playback_url": "https://cdninstagram.com/live.mpd"}],
        }))
        with patch.object(monitor, "get_client", return_value=client), patch.object(
            monitor, "_resolve_user_id", return_value="123"
        ):
            result = monitor._check_live_with_account(account, "example_creator")
        self.assertEqual(result, (True, "https://cdninstagram.com/live.mpd"))
        client.private_request.assert_called_once_with("feed/user/123/story/")

    def test_login_required_does_not_retry_same_account_via_web(self):
        account = InstagramAccount(label="capture")
        pool = Mock()
        pool.iter_accounts_for_check.return_value = iter([account])
        with patch.object(monitor, "get_account_pool", return_value=pool), patch.object(
            monitor, "_check_live_with_account", side_effect=monitor.LoginRequired("login_required")
        ), patch.object(monitor, "_web_reels_live_identifier") as web, patch.object(
            monitor, "_notify_authentication_failed_once"
        ):
            result = monitor.is_user_live("example_creator")
        self.assertEqual(result.status, "unavailable")
        web.assert_not_called()
        pool.mark_auth_failed.assert_called_once_with(account, scope="all", reason="auth_failed")


if __name__ == "__main__":
    unittest.main()
