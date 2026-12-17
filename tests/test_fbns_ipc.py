import asyncio
import tempfile
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from live_archive import ipc_server
from live_archive.fbns_listener import listener


class FbnsIpcTests(unittest.IsolatedAsyncioTestCase):
    async def test_push_reaches_capture_queue_without_logging_payload(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "socket"
        self.enterContext(patch.multiple(ipc_server, TARGETS=["example_creator"], SOCKET_PATH=path))
        notification = {
            "collapse_key": "live_broadcast",
            "title": "example_creator",
            "body": "private-notification-text",
            "broadcast_id": "123456789",
        }
        with patch.multiple(
            listener, TARGETS=["example_creator"], TARGET_ALIASES=[],
            STRICT_TARGET_MATCH=True, SOCKET_PATH=path,
        ), patch.object(listener.socket, "AF_UNIX", 1, create=True), patch.object(
            listener.socket, "socket"
        ) as socket_factory, patch.object(
            listener, "write_heartbeat"
        ):
            socket_factory.return_value.__enter__.return_value.recv.return_value = b"1"
            listener._on_push(notification)
            transport = socket_factory.return_value.__enter__.return_value
            transport.sendall.assert_called_once()
            payload = transport.sendall.call_args.args[0]

        reader = asyncio.StreamReader()
        reader.feed_data(payload)
        reader.feed_eof()
        writer = MagicMock(wait_closed=AsyncMock())
        with patch.object(ipc_server, "_enqueue_download") as enqueue, self.assertLogs(
            "ipc_server", level="INFO"
        ) as logs:
            await ipc_server.handle_client(reader, writer)

        enqueue.assert_called_once_with(
            "example_creator", live_identifier="123456789", trigger_source="fbns"
        )
        self.assertNotIn(notification["body"], "\n".join(logs.output))
        writer.close.assert_called_once()

    def test_channel_link_requires_exact_target_and_never_forwards_player_url(self):
        link = "https://www.instagram.com/example_creator/live/"
        with patch.multiple(listener, TARGETS=["example_creator"], STRICT_TARGET_MATCH=True), patch.object(
            listener, "_send_live_trigger"
        ) as send:
            for invalid in ("hello", link + "?broadcast_id=bad", link.replace("creator", "other"),
                            link.replace(".com/", ".com.invalid/")):
                listener._on_push({"collapse_key": "channel", "body": invalid})
            listener._on_push({"collapse_key": "direct", "body": link})
            send.assert_not_called()
            for suffix, expected in (("", None), ("?broadcast_id=123456789", "123456789")):
                listener._on_push({"collapse_key": "channel", "body": link + suffix})
                send.assert_called_once()
                self.assertEqual(listener._extract_live_identifier(send.call_args.args[0]), expected)
                send.reset_mock()
