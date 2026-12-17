import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import live_archive.monitor as monitor
from live_archive.instagram_accounts import InstagramAccount


class ManifestSingleAccountTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("live_archive.fbns_listener.media.checked_manifest", side_effect=lambda url: url))
        pool = self.enterContext(patch.object(monitor, "get_account_pool")).return_value
        pool._is_disabled.return_value = pool._is_on_cooldown.return_value = pool._is_egress_on_cooldown.return_value = False

    def test_push_manifest_url_is_rejected(self):
        manifest = "https://cdn.example/live.mpd"

        with patch.object(monitor, "load_instagram_accounts") as load_accounts:
            result = monitor.get_notification_manifest_url(
                "example_creator", live_identifier=manifest
            )

        self.assertIsNone(result)
        load_accounts.assert_not_called()

    def test_push_without_identifier_resolves_from_capture_account_once(self):
        manifest = "https://cdn.example/live.mpd"
        with TemporaryDirectory() as tmp:
            session_file = Path(tmp) / "notification.json"
            session_file.write_text("{}", encoding="utf-8")
            capture_account = Mock(enabled=True, role="notification_only")
            notification = InstagramAccount(
                label="observer",
                username="observer_user",
                session_file=session_file,
                role="capture",
            )
            client = Mock()
            client.private_request.return_value = {"dash_abr_playback_url": manifest}

            with patch.object(
                monitor,
                "load_instagram_accounts",
                return_value=[capture_account, notification, capture_account],
            ), patch.object(monitor, "_event_client", return_value=client), patch.object(
                monitor, "_resolve_user_id", return_value="123456789"
            ) as resolve_user_id, patch.object(monitor, "get_account_pool") as capture_pool:
                capture_pool.return_value._is_egress_on_cooldown.return_value = False
                capture_pool.return_value._is_disabled.return_value = False
                capture_pool.return_value._is_on_cooldown.return_value = False
                result = monitor.get_notification_manifest_url("example_creator")

        self.assertEqual(result, manifest)
        resolve_user_id.assert_called_once_with(client, "example_creator")
        client.private_request.assert_called_once_with("feed/user/123456789/story/")
        client.user_info.assert_not_called()
        client.get_reels_tray_feed.assert_not_called()
        client.media_get_livestream_info.assert_not_called()
        capture_pool.return_value.iter_accounts_for_check.assert_not_called()

    def test_push_story_broadcast_id_gets_one_live_info_lookup(self):
        manifest = "https://cdn.example/live.mpd"
        with TemporaryDirectory() as tmp:
            session_file = Path(tmp) / "notification.json"
            session_file.write_text("{}", encoding="utf-8")
            notification = InstagramAccount(
                label="observer",
                username="observer_user",
                session_file=session_file,
                role="capture",
            )
            client = Mock()
            client.private_request.return_value = {"broadcast_id": "123"}
            client.media_get_livestream_info.return_value = {
                "dash_abr_playback_url": manifest
            }

            with patch.object(
                monitor, "load_instagram_accounts", return_value=[notification]
            ), patch.object(monitor, "_event_client", return_value=client), patch.object(
                monitor, "_resolve_user_id", return_value="123456789"
            ):
                result = monitor.get_notification_manifest_url("example_creator")

        self.assertEqual(result, manifest)
        client.private_request.assert_called_once_with("feed/user/123456789/story/")
        client.media_get_livestream_info.assert_called_once_with("123")
        client.user_info.assert_not_called()
        client.get_reels_tray_feed.assert_not_called()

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
                role="capture",
            )
            client = Mock()
            client.private_request.return_value = {"items": []}

            with patch.object(monitor, "load_instagram_accounts", return_value=[notification]), patch.object(
                monitor, "_event_client", return_value=client
            ), patch.object(monitor, "_resolve_user_id", return_value="123456789"):
                result = monitor.get_notification_manifest_url("example_creator")

        self.assertIsNone(result)
        client.private_request.assert_called_once_with("feed/user/123456789/story/")
        client.user_info.assert_not_called()
        client.media_get_livestream_info.assert_not_called()


if __name__ == "__main__":
    unittest.main()
