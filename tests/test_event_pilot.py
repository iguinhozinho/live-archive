import contextlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from live_archive.fbns_listener import delivery, listener as l, media, observer, pilot, signals


class PilotTests(unittest.TestCase):
    def test_realtime_configuration(self):
        import io
        env = {"REALTIME_FORWARD_LIVE": "true", "REALTIME_THREAD": "123"}
        parse = observer.options
        self.assertFalse(parse([], {}, ["example"]).forward_live)
        self.assertTrue(parse(["--check"], env, ["example"]).forward_live)
        self.assertFalse(parse(["--no-forward-live"], env, ["example"]).forward_live)
        self.assertFalse(parse(["--thread", "456"], env, ["example"]).forward_live)
        for bad in ("", "https://example.org", "not-an-id"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parse([], dict(env, REALTIME_THREAD=bad), ["example"])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse([], env, ["example", "other"])

    def test_local_recording_does_not_claim_upload(self):
        from live_archive import tasks

        self.enterContext(patch.dict("os.environ", LOCAL_RECORDING_ONLY="true"))
        self.enterContext(patch.object(tasks, "LOG_DIR", self.path.parent))
        for name, result in (("get_notification_manifest_url", "mock"), ("check_disk_space", True),
                             ("download_live", "clip.mkv"), ("build_recording_quality_report", Mock(suspicious=False, issues=[]))):
            self.enterContext(patch.object(tasks, name, return_value=result))
        with patch.object(tasks, "_upload_with_retries") as upload, patch.object(tasks, "_update_capture_state") as state:
            self.assertTrue(tasks._run_live_pipeline("example", Mock(), False, "123", trigger_source="fbns"))
            upload.assert_not_called()
            self.assertEqual(state.call_args.kwargs["capture_status"], "saved_locally")
        marker = tasks._recording_lock_path("example", "123").with_suffix(".completed.json")
        self.assertEqual(set(json.loads(marker.read_text())), {"saved_locally_at"})

    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "state.json"
        self.enterContext(patch.object(l, "AUTH_STATE_FILE", self.path))
        self.enterContext(patch.object(l, "HEARTBEAT_FILE", self.path.with_name("status.json")))
        self.path.write_text(json.dumps({"cookies": {"sessionid": "123:synthetic"}}))

    def test_cookie_restore_preserves_file_and_supplies_complete_authorization(self):
        original = self.path.read_bytes()
        with patch.object(l, "resolve_notification_session", return_value=(self.path, "test")), patch.object(
            l.Client, "_send_private_request", side_effect=AssertionError("unexpected HTTP")
        ):
            client, _ = pilot.restore("direct_v2/inbox/")
        self.assertEqual(client.authorization_data["sessionid"], client.sessionid)
        self.assertEqual(client.user_id, 123)
        self.assertTrue(client.authorization_data["should_use_header_over_cookies"])
        self.assertEqual(self.path.read_bytes(), original)
        client.authorization_data["ds_user_id"] = "999"
        with self.assertRaises(ValueError):
            pilot.bind_session(client)

    def test_real_fbns_callback_after_disconnect(self):
        seen = []
        with patch.object(l, "_on_push", side_effect=seen.append):
            for i in range(2):
                client = l._make_client(self.path, {}, "fp", "owner", "observer")
                client.fbns.dispatch_fbns_message({"fbpushnotif": {"c": str(i)}})
                client.fbns_disconnect()
                self.assertIsNone(client.fbns)
        self.assertEqual(seen, [{"c": "0"}, {"c": "1"}])

    def test_compact(self):
        event = {"c": "live_broadcast", "t": "creator", "ig": "instagram://live?reel_id=22&broadcast_id=456",
                 "s": "22", "message_id": "987", "thread_id": "777"}
        self.assertEqual(signals.match(event, ["creator"]), "creator")
        self.assertEqual(signals.broadcast(event), "456")
        event["ig"] = "instagram://live?reel_id=22"
        self.assertIsNone(signals.broadcast(event))
        self.assertIsNone(signals.match(event, ["creat"]))

    def test_channel_parser_on_library_sync(self):
        client = l.Client()
        rows = []
        client.realtime_on("message", lambda item: rows.append(observer.describe("message", item, "99", ["creator"])))
        for thread in ("99", "98"):
            client.realtime.dispatch_message_sync([{"data": [{
                "path": f"/direct_v2/threads/{thread}/items/122", "op": "add",
                "value": json.dumps({"item_type": "live_share", "item_id": "122",
                                     "link": "https://instagram.com/creator/live/?broadcast_id=456"})
            }]}])
        self.assertEqual([r["target"] for r in rows], [True, False])
        self.assertNotIn("instagram.com", json.dumps(rows))
        self.assertTrue(rows[0]["has_broadcast_id"])

    def test_channel_signal_is_bound_to_fresh_item(self):
        msg = dict(path="/direct_v2/threads/99/items/123", op="add", item_id="123",
                   timestamp=1700000000000000, text="Live https://instagram.com/creator/live/?broadcast_id=456")
        def extract(thread="99", **changes):
            return observer.channel_signal({"message": dict(msg, **changes)}, thread, ["creator"], 1700000005)
        self.assertEqual(extract(), dict(event="LIVE_START", target="creator", live_identifier="456"))
        inbox = dict(msg, path=msg["path"].replace("/threads/", "/inbox/threads/"))
        self.assertEqual(observer.channel_signal(inbox, "99", ["creator"], 1700000005, "thread_update"),
                         dict(event="LIVE_START", target="creator", live_identifier="456"))
        self.assertIsNone(observer.channel_signal(inbox, "98", ["creator"], 1700000005, "thread_update"))
        self.assertIsNone(extract("98"))
        self.assertIsNone(extract(""))
        for change in (dict(op="replace"), dict(timestamp=1600000000), dict(item_id="9"),
                       dict(broadcast_id="999"), dict(broadcast_status="ended"),
                       dict(text="https://instagram.com/other/live/?broadcast_id=456"),
                       dict(text="https://instagram.com/creator/live/")):
            self.assertIsNone(extract(**change))

    def test_one_sync_across_disconnects_and_no_idle_http(self):
        client = l.Client()
        client.realtime_on = Mock(wraps=client.realtime_on)
        client.realtime_connect = Mock()
        client.realtime_read_once = Mock()
        client.private_request = Mock()
        rt = client.realtime_connect.return_value
        rt.direct_subscribe.return_value = {"seq_id": 8, "snapshot_at_ms": 50}
        client.realtime_read_once.side_effect = [TimeoutError(), ConnectionError(), TimeoutError(), KeyboardInterrupt()]
        with patch.object(observer.time, "sleep"), self.assertRaises(KeyboardInterrupt):
            observer.observe(client, "")
        rt.direct_subscribe.assert_called_once_with(amount=1)
        rt.iris_subscribe.assert_called_once_with(seq_id=8, snapshot_at_ms=50)
        client.private_request.assert_not_called()
        self.assertEqual(client.realtime_on.call_count, 10)

    def test_transport_reconnect_is_capped_and_does_not_resync(self):
        client = l.Client()
        client.realtime_on = Mock(wraps=client.realtime_on)
        client.realtime_connect = Mock()
        client.realtime_read_once = Mock(side_effect=[ConnectionError()] * 6 + [KeyboardInterrupt()])
        rt = client.realtime_connect.return_value
        rt.direct_subscribe.return_value = {"seq_id": 8, "snapshot_at_ms": 50}
        with patch.object(observer.time, "sleep") as sleep, self.assertRaises(KeyboardInterrupt):
            observer.observe(client, "", attempts=None)
        rt.direct_subscribe.assert_called_once_with(amount=1)
        rt.iris_subscribe.assert_called_with(seq_id=8, snapshot_at_ms=50)
        self.assertEqual(client.realtime_connect.call_count, 7)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [10,20,40,80,160,300])

    def test_sync_http_rejection_stops_without_retry(self):
        from requests import HTTPError
        client = l.Client()
        client.realtime_on = Mock(wraps=client.realtime_on)
        client.realtime_connect = Mock()
        client.realtime_connect.return_value.direct_subscribe.side_effect = HTTPError(response=Mock(status_code=400))
        with patch.object(observer.time, "sleep") as sleep, self.assertRaises(HTTPError):
            observer.observe(client, "", attempts=None)
        client.realtime_connect.assert_called_once()
        sleep.assert_not_called()

    def test_realtime_rejection(self):
        client = Mock()
        client.realtime_connect.side_effect = ConnectionError("Realtime MQTT connect failed: 5")
        with self.assertRaises(ConnectionError):
            observer.observe(client, "")
        client.realtime_connect.assert_called_once()

    def test_single_http_never_retries(self):
        client = Mock()
        client.authorization = "synthetic"
        pilot.single_http(client, {"push/register/"})
        client._send_private_request.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            client.private_request("push/register/")
        with self.assertRaises(RuntimeError):
            client.private_request("push/register/")
        client._send_private_request.assert_called_once_with("push/register/", headers={"Authorization": "synthetic"})

    def test_uncertain_registration_is_not_repeated(self):
        source = self.path.with_name("session.json")
        source.write_text(json.dumps({"uuids": dict(phone_id="a", uuid="b", android_device_id="c")}))
        self.path.unlink()
        client = Mock()
        fb = client.fbns_connect.return_value
        fb.auth.to_settings.return_value = {"device_id": "synthetic"}
        fb.register_token.return_value = "synthetic"
        fb.register_push_token.side_effect = TimeoutError()
        with patch.object(pilot, "exclusive", return_value=contextlib.nullcontext()), patch.object(
            pilot, "restore", return_value=(client, {})
        ), patch.object(l, "resolve_notification_session", return_value=(source, "notify")):
            with self.assertRaises(TimeoutError):
                pilot.provision()
            self.assertEqual(json.loads(self.path.read_text())["stage"], "http_uncertain")
            with self.assertRaises(FileExistsError):
                pilot.provision()
        fb.register_push_token.assert_called_once()

    def test_durable_replay_and_different_broadcasts(self):
        event = dict(event="LIVE_START", target="creator", live_identifier="123")
        with patch.object(delivery, "flush", side_effect=OSError()), self.assertRaises(OSError):
            delivery.submit(self.path, event)
        with delivery.db(self.path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM signals WHERE sent IS NULL").fetchone()[0], 1)
        enqueue = Mock(side_effect=[ConnectionError(), None, None])
        with self.assertRaises(ConnectionError):
            delivery.accept(self.path, event, enqueue)
        delivery.accept(self.path, event, enqueue)
        delivery.accept(self.path, event, enqueue)
        delivery.accept(self.path, dict(event, live_identifier="124"), enqueue)
        self.assertEqual(enqueue.call_count, 3)
        with self.assertRaises(ValueError):
            delivery.accept(self.path, dict(event, live_identifier="https://localhost/x.mpd"), enqueue)

    def test_destinations(self):
        url = "https://live.cdninstagram.com/123.mpd"
        with patch.object(media.socket, "getaddrinfo") as dns, patch.object(media.requests, "Session") as session:
            for bad in ("http://x.cdninstagram.com/a.mpd", url.replace(".com", ".com.evil"),
                        url.replace("live.", "a@live."), "https://www.instagram.com/creator/live/"):
                self.assertIsNone(media.checked_manifest(bad))
            dns.assert_not_called()
            dns.return_value = [(0, 0, 0, "", ("127.0.0.1", 443))]
            self.assertIsNone(media.checked_manifest(url))
            session.assert_not_called()
            dns.return_value = [(0, 0, 0, "", ("1.1.1.1", 443))]
            get = session.return_value.__enter__.return_value.get
            response = get.return_value.__enter__.return_value
            response.status_code = 302
            self.assertIsNone(media.checked_manifest(url))
            self.assertFalse(get.call_args.kwargs["allow_redirects"])
            response.status_code = 200
            self.assertEqual(media.checked_manifest(url), url)

    def test_health_requires_recent_delivery_confirmation(self):
        from live_archive import fbns_status
        with patch.object(fbns_status, "HEARTBEAT_PATH", self.path):
            for status, confirmed, age, expected in (
                ("connected", False, 1, False), ("authenticated", False, 1, False),
                ("connected", True, 180, False), ("connected", True, 1, True),
            ):
                self.path.write_text(json.dumps(dict(status=status,
                    timestamp=(fbns_status.time.time()-age)*1000,
                    details={"push_registration_confirmed": confirmed})))
                self.assertEqual(fbns_status.read_fbns_health()["active"], expected)
            self.path.with_name("realtime.json").write_text(json.dumps({
                "status": "sync_failed", "details": {"http_status": 400, "body": "private"}}))
            self.assertEqual(fbns_status.realtime_summary(), "Direct: falha na sincronização (HTTP 400)")

    def test_status_updates_do_not_start_capture(self):
        event = {"t": "creator", "broadcast_id": "123"}
        for kind in ("live_broadcast_ended", "ig_live_broadcast_status_subscribe", "live_broadcast_preview"):
            self.assertIsNone(signals.match(dict(event, c=kind), ["creator"]))
            self.assertIsNone(signals.match(dict(event, c="live_broadcast", collapseKey=kind), ["creator"]))
        self.assertEqual(signals.match(dict(event, c="ig_live_broadcast_start_notification_type"),
                                       ["creator"]), "creator")
