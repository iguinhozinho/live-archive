import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import live_archive.tasks as tasks


class RecordingIdentityTests(unittest.TestCase):
    def test_signed_urls_and_numeric_id_share_identity(self):
        first = tasks._recording_lock_path('example_creator', 'https://a.example/123.mpd?token=one')
        self.assertEqual(first, tasks._recording_lock_path('example_creator', 'https://b.example/123.mpd?token=two'))
        self.assertEqual(first, tasks._recording_lock_path('example_creator', '123'))

    def test_new_broadcast_can_start_while_old_broadcast_is_locked(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(tasks, 'LOG_DIR', Path(directory)):
            log = Mock()
            old = tasks._acquire_recording_lock('example_creator', log, '123')
            self.assertIsNotNone(old)
            self.assertIsNone(tasks._acquire_recording_lock('example_creator', log, '123'))
            new = tasks._acquire_recording_lock('example_creator', log, '456')
            self.assertIsNotNone(new)
            tasks._release_recording_lock(old)
            self.assertTrue(new.exists())

    def test_completed_broadcast_is_deduplicated_after_lock_release(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(tasks, 'LOG_DIR', Path(directory)):
            lock = tasks._acquire_recording_lock('example_creator', Mock(), '123')
            tasks._mark_recording_completed('example_creator', '123')
            tasks._release_recording_lock(lock)
            self.assertIsNone(tasks._acquire_recording_lock('example_creator', Mock(), '123'))
            self.assertIsNotNone(tasks._acquire_recording_lock('example_creator', Mock(), '456'))


if __name__ == '__main__':
    unittest.main()
