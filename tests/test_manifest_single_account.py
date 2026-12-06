import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import live_archive.monitor as monitor
from live_archive.instagram_accounts import InstagramAccount


class ManifestSingleAccountTests(unittest.TestCase):
    def test_manifest_resolution_uses_one_account_and_never_starts_race(self):
        first = Mock(label="first")
        second = Mock(label="second")
        pool = Mock()
        pool.iter_accounts_for_check.return_value = iter([first, second])

        with patch.object(monitor, "get_account_pool", return_value=pool), patch.object(
            monitor, "_resolve_manifest_with_account", return_value="https://cdn.example/live.mpd"
        ) as resolve, patch.object(monitor, "_race_broadcast_manifest_url") as race:
            result = monitor.get_broadcast_manifest_url("example_creator", "broadcast-id")

        self.assertEqual(result, "https://cdn.example/live.mpd")
        resolve.assert_called_once_with(first, "example_creator", "broadcast-id")
        race.assert_not_called()

    def test_manifest_error_does_not_fall_through_to_another_account(self):
        first = Mock(label="first")
        second = Mock(label="second")
        pool = Mock()
        pool.iter_accounts_for_check.return_value = iter([first, second])

        with patch.object(monitor, "get_account_pool", return_value=pool), patch.object(
            monitor, "_resolve_manifest_with_account", side_effect=RuntimeError("temporary failure")
        ) as resolve, patch.object(monitor, "_handle_manifest_account_error") as handle:
            result = monitor.get_broadcast_manifest_url("example_creator", "broadcast-id")

        self.assertIsNone(result)
        resolve.assert_called_once_with(first, "example_creator", "broadcast-id")
        handle.assert_called_once_with(first, unittest.mock.ANY)

    def test_push_without_story_signal_does_not_probe_profile_or_capture_accounts(self):
        with TemporaryDirectory() as tmp:
            session_file = Path(tmp) / "notification.json"
            session_file.write_text("{}", encoding="utf-8")
            notification = InstagramAccount(
                label="observer",
                username="observer_user",
                session_file=session_file,
                role="notification_only",
            )
            client = Mock()
            client.private_request.return_value = {"items": []}

            with patch.object(monitor, "load_instagram_accounts", return_value=[notification]), patch.object(
                monitor, "get_client", return_value=client
            ), patch.object(monitor, "_resolve_user_id", return_value="123456789"):
                result = monitor.get_notification_manifest_url("example_creator")

        self.assertIsNone(result)
        client.private_request.assert_called_once_with("feed/user/123456789/story/")
        client.user_info.assert_not_called()
        client.media_get_livestream_info.assert_not_called()


if __name__ == "__main__":
    unittest.main()
