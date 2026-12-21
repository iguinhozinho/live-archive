import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from live_archive import protected_poll as p


class ProtectedPollTest(unittest.TestCase):
    def test_alert_only_on_coverage_transition(self):
        state = {}
        with patch.object(p, "read_runtime_state", return_value=state), patch.object(
            p, "update_runtime_state", side_effect=state.update
        ), patch.object(p, "read_fbns_health", return_value={"active": False}) as health, patch.object(
            p, "send_message", return_value=True
        ) as send:
            for status in ("offline", "unknown", "unavailable", "unknown", "offline", "offline"):
                p.notify_coverage(status)
            self.assertEqual(send.call_count, 2)
            health.return_value = {"active": True}
            p.notify_coverage("unavailable")
            self.assertEqual(send.call_count, 2)
            health.return_value = {"active": False}
            send.return_value = False
            p.notify_coverage("unknown")
            self.assertFalse(state["protected_blind"])

    def test_grouped_broadcasts(self):
        live = dict(id=123, broadcast_status="active", broadcast_owner={"pk":99})
        other = dict(live, id=456, broadcast_owner={"pk":88})
        for group in ([other, live], {"a":other, "b":live}, live):
            self.assertEqual(p.identify(dict(status="ok", broadcasts=group), "99"), "123")
        for item in (dict(live, id=789), dict(live, broadcast_owner={})):
            with self.assertRaises(ValueError):
                p.identify(dict(status="ok", broadcasts=[live, item]), "99")
        for status in ("preview", "replay", "ended"):
            self.assertIsNone(p.identify(dict(status="ok", broadcasts=[other, dict(live, broadcast_status=status)]), "99"))

    def test_no_arbitrary_url_id(self):
        with self.assertRaises(ValueError):
            p.identify(dict(status="ok", broadcast={"url":"https://example.org/123.jpg"}), "99")

    def setUp(self):
        self.capture = Mock(role="capture", enabled=True, proxy="", session_file=Path(__file__))
        self.accounts = [self.capture, Mock(role="notification_only", session_file=Path("other"))]
        self.enterContext(patch.object(p.m, "load_instagram_accounts", return_value=self.accounts))
        self.pool = self.enterContext(patch.object(p, "AccountPool")).return_value
        self.pool._is_disabled.return_value = self.pool._is_on_cooldown.return_value = False
        self.client = self.enterContext(patch.object(p.m, "_event_client"))

    def test_one_call(self):
        request = self.client.return_value.private_request
        request.return_value = {"status":"ok", "broadcast":{"id":123}}
        self.assertEqual(p.check("99"), ("live", "story_feed", "123"))
        self.client.assert_called_once_with(self.capture, {"feed/user/99/story/"})
        request.assert_called_once_with("feed/user/99/story/", params={
            "supported_capabilities_new": p.json.dumps(p.ig_config.SUPPORTED_CAPABILITIES)
        })

    def test_http_200_error_body(self):
        from instagrapi.exceptions import ClientError
        client = self.client.return_value
        for code, expected in (("challenge_required", "challenge"), ("login_required", "auth_failed"),
                               ("rate_limit_error", "rate_limit"), ("unknown", "story_api_error")):
            client.last_json = {"status": "fail", "error_type": code, "broadcast": {"id": 123}}
            client.private_request.side_effect = ClientError(response=Mock(status_code=200))
            status, reason, bid = p.check("99")
            self.assertEqual(reason, expected)
            self.assertNotEqual(status, "offline")
            self.assertIsNone(bid)
        self.assertEqual(client.private_request.call_count, 4)
        self.pool.mark_cooldown.assert_called_once_with(self.capture, 30, "story_api_error")

    def test_numeric_ids_are_not_http_codes(self):
        exc = RuntimeError("request id=14014034290")
        self.assertFalse(p.m._is_auth_rejection_error(exc))
        self.assertFalse(p.m._is_rate_limit_error(exc))
        self.assertFalse(p.m._requires_manual_auth_action(exc))
        for code in ("401", "403"):
            self.assertTrue(p.m._is_auth_rejection_error(RuntimeError("HTTP " + code)))
        self.assertTrue(p.m._is_rate_limit_error(RuntimeError("HTTP 429")))

    def test_pause_and_multiple_accounts(self):
        self.pool._is_on_cooldown.return_value = True
        self.assertEqual(p.check("99")[0], "unavailable")
        self.pool._is_on_cooldown.return_value = False
        self.accounts.append(self.capture)
        self.assertEqual(p.check("99")[0], "unavailable")
        self.client.assert_not_called()

    def test_rejections(self):
        request = self.client.return_value.private_request
        for message in ("challenge_required", "login_required", "429", "timeout"):
            request.side_effect = RuntimeError(message)
            self.assertNotEqual(p.check("99")[0], "offline")
        self.assertEqual(request.call_count, 4)
        self.assertEqual(self.pool.mark_auth_failed.call_count, 2)
        self.pool.mark_rate_limited.assert_called_once()
        self.pool.mark_cooldown.assert_called_once()

    def test_empty_is_not_offline(self):
        with self.assertRaises(ValueError):
            p.identify({"status":"ok"}, "99")
        self.assertIsNone(p.identify({"status":"ok","reel":None}, "99"))

    def test_recording_pause_expires(self):
        state = dict(capture_status="starting", capture_target="example", capture_started_at=100)
        with patch.object(p, "LOG_DIR") as root, patch.object(p.time, "time", return_value=110):
            root.glob.return_value = [Path("recording_test.lock")]
            self.assertTrue(p.recording_active(state, "example"))
            self.assertFalse(p.recording_active(state, "other"))
            state["capture_started_at"] = -p.RECORDING_LOCK_MAX_AGE_SECONDS
            self.assertFalse(p.recording_active(state, "example"))
        self.assertGreaterEqual(p.INTERVAL, 600)
