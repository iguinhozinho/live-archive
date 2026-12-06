import unittest
from pathlib import Path
from unittest.mock import patch

import live_archive.doctor as doctor
from live_archive.config import AUDIO_REPAIR_ENABLED
from live_archive.media_finalizer import _build_finalize_command


class AudioRepairPolicyTests(unittest.TestCase):
    def test_audio_is_preserved_by_default(self):
        self.assertFalse(AUDIO_REPAIR_ENABLED)
        command = _build_finalize_command(
            Path("capture.raw.mkv"),
            Path("capture.final.mkv"),
            repair_audio=False,
            audio_bitrate_kbps=128,
        )

        self.assertEqual(command[command.index("-c:a") + 1], "copy")
        self.assertNotIn("-af", command)

    def test_timestamp_repair_is_explicit_and_reencodes(self):
        command = _build_finalize_command(
            Path("capture.raw.mkv"),
            Path("capture.repaired.mkv"),
            repair_audio=True,
            audio_bitrate_kbps=160,
        )

        self.assertEqual(command[command.index("-c:a") + 1], "aac")
        self.assertEqual(command[command.index("-b:a") + 1], "160k")
        self.assertEqual(command[command.index("-af") + 1], "aresample=async=1:min_hard_comp=0.100:first_pts=0")

    def test_doctor_flags_nontransparent_audio_repair(self):
        with patch.object(doctor, "_warn") as warn:
            self.assertFalse(doctor._check_audio_repair_policy(True))
            warn.assert_called_once()

        with patch.object(doctor, "_ok") as ok:
            self.assertTrue(doctor._check_audio_repair_policy(False))
            ok.assert_called_once()


if __name__ == "__main__":
    unittest.main()
