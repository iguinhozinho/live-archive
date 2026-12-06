import unittest
from unittest.mock import patch

import live_archive.external_signals as external_signals


class ExternalSignalManifestTests(unittest.TestCase):
    def setUp(self):
        self.provider = {
            "name": "test-provider",
            "url": "https://provider.invalid/check",
            "live_paths": ["0.isLive"],
            "identifier_paths": ["0.rawBroadcast.dash_playback_url"],
            "require_identifier": True,
            "require_instagram_manifest": True,
            "positive_values": [True],
        }

    def test_positive_requires_manifest_url_from_instagram_cdn(self):
        payload = [{
            "isLive": True,
            "rawBroadcast": {
                "dash_playback_url": "https://scontent-ord5.cdninstagram.com/live/test.mpd?sig=ok",
            },
        }]
        with patch.object(external_signals, "_fetch_provider_payload", return_value=payload):
            result = external_signals._evaluate_provider(self.provider, "example_creator")
        self.assertIsNotNone(result)
        self.assertEqual(result.identifier, payload[0]["rawBroadcast"]["dash_playback_url"])

    def test_positive_without_manifest_is_not_a_capture_signal(self):
        payload = [{"isLive": True, "broadcastId": "12345"}]
        with patch.object(external_signals, "_fetch_provider_payload", return_value=payload):
            result = external_signals._evaluate_provider(self.provider, "example_creator")
        self.assertIsNone(result)

    def test_rejects_non_instagram_or_non_https_manifest(self):
        for url in (
            "http://scontent.cdninstagram.com/live/test.mpd",
            "https://cdninstagram.com.evil.invalid/live/test.mpd",
            "https://example.com/live/test.mpd",
            "https://scontent.cdninstagram.com/live/test.m3u8",
            "https://user:pass@scontent.cdninstagram.com/live/test.mpd",
            "https://scontent.cdninstagram.com:8443/live/test.mpd",
        ):
            with self.subTest(url=url):
                self.assertFalse(external_signals._is_instagram_manifest_url(url))

    def test_accepts_instagram_manifest(self):
        self.assertTrue(
            external_signals._is_instagram_manifest_url(
                "https://scontent-ord5.cdninstagram.com/live/test.mpd?signature=secret"
            )
        )


if __name__ == "__main__":
    unittest.main()
