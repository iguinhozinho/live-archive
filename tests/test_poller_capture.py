import unittest
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

import live_archive.broadcast_audit as broadcast_audit
import live_archive.main as main
import live_archive.monitor as monitor
import live_archive.notifier as notifier
import live_archive.operational_state as operational_state
import live_archive.recovery as recovery


class PollerCaptureTests(unittest.TestCase):
    def test_push_only_never_falls_back_to_periodic_checks(self):
        for active in (False, True):
            with self.subTest(active=active), patch.multiple(
                main, FBNS_ONLY=True, TARGETS=["creator"],
                ensure_directories=lambda: None, create_lock=lambda: None,
                remove_lock=lambda: None, is_already_running=lambda: False,
                validate_runtime_configuration=lambda: [],
                get_fbns_health=lambda: {"active": active},
                _handle_fbns_status=lambda _: active,
            ), patch.object(operational_state, "update_runtime_state"), patch.object(
                main, "run_daily_health_check"
            ) as health, patch.object(main, "check_external_live_signal") as external, patch.object(
                monitor, "is_user_live"
            ) as poll:
                main.main()
                health.assert_not_called()
                external.assert_not_called()
                poll.assert_not_called()

    def test_enqueue_and_alert_failure_do_not_stop_next_target(self):
        with patch.multiple(
            main, TARGETS=["first", "second"], AUTO_RECOVERY_UPLOADS=False,
            FALLBACK_POLL_JITTER_MAX=0, ensure_directories=lambda: None,
            create_lock=lambda: None, remove_lock=lambda: None,
            is_already_running=lambda: False, validate_runtime_configuration=lambda: [],
            _handle_runtime_configuration_issues=lambda _: False,
            get_fbns_health=lambda: {}, _handle_fbns_status=lambda _: False,
            run_daily_health_check=lambda: None, check_external_live_signal=lambda _: None,
            _handle_account_availability=lambda _: None,
        ), patch.object(operational_state, "update_runtime_state") as state, patch.object(
            broadcast_audit, "save_broadcast_id"
        ), patch.object(
            monitor, "is_user_live", return_value=monitor.LiveCheckResult(True, "123", "live")
        ), patch.object(notifier, "notify_exception", side_effect=OSError) as notify, patch.object(
            main, "enqueue_live_task", side_effect=[ConnectionError, None]
        ) as enqueue:
            main.main()

        self.assertEqual(enqueue.call_args_list, [
            call("first", live_identifier="123", trigger_source="polling"),
            call("second", live_identifier="123", trigger_source="polling"),
        ])
        notify.assert_called_once()
        state.assert_any_call(
            last_dispatch_failure_at=ANY,
            last_dispatch_failure_target="first",
            last_dispatch_failure_reason="ConnectionError",
        )

    def test_external_signal_dispatch_precedes_audit(self):
        signal = SimpleNamespace(provider="test", identifier="123")
        events = []

        def fail_audit(*args):
            events.append("audit")
            raise OSError

        with patch.multiple(
            main, TARGETS=["creator"], AUTO_RECOVERY_UPLOADS=False,
            ensure_directories=lambda: None, create_lock=lambda: None,
            remove_lock=lambda: None, is_already_running=lambda: False,
            validate_runtime_configuration=lambda: [],
            _handle_runtime_configuration_issues=lambda _: False,
            get_fbns_health=lambda: {}, _handle_fbns_status=lambda _: False,
            run_daily_health_check=lambda: None,
            check_external_live_signal=lambda _: signal,
        ), patch.object(operational_state, "update_runtime_state"), patch.object(
            broadcast_audit, "save_broadcast_id", side_effect=fail_audit
        ), patch.object(main, "enqueue_live_task", side_effect=lambda *a, **kw: events.append("queue")) as queue:
            main.main()

        self.assertEqual(events, ["queue", "audit"])
        queue.assert_called_once_with("creator", live_identifier="123", trigger_source="external:test")

    def test_live_is_queued_despite_telemetry_and_audit_failures(self):
        settings = dict(
            TARGETS=["creator"], AUTO_RECOVERY_UPLOADS=True,
            FALLBACK_POLL_JITTER_MAX=0,
        )
        with patch.multiple(main, **settings), patch.multiple(
            main,
            ensure_directories=lambda: None,
            is_already_running=lambda: False,
            create_lock=lambda: None,
            remove_lock=lambda: None,
            validate_runtime_configuration=lambda: [],
            _handle_runtime_configuration_issues=lambda _: False,
            get_fbns_health=lambda: {},
            run_daily_health_check=lambda: None,
            check_external_live_signal=lambda _: None,
        ), patch.object(recovery, "upload_pending_recordings", side_effect=OSError) as recover, patch.object(
            main, "_handle_fbns_status", side_effect=OSError
        ), patch.object(
            operational_state, "update_runtime_state", side_effect=OSError
        ), patch.object(
            monitor, "is_user_live", return_value=monitor.LiveCheckResult(True, "123", "live")
        ), patch.object(main, "_handle_account_availability", side_effect=OSError), patch.object(
            broadcast_audit, "save_broadcast_id", side_effect=OSError
        ), patch.object(main, "enqueue_live_task") as enqueue:
            order = Mock()
            order.attach_mock(enqueue, "enqueue")
            order.attach_mock(recover, "recover")
            main.main()

        self.assertEqual(order.mock_calls, [
            call.enqueue("creator", live_identifier="123", trigger_source="polling"),
            call.recover(notify=False),
        ])
