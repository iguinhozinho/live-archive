import unittest

from live_archive.manifest_analyzer import analyze_mpd_text


class ManifestAnalyzerTests(unittest.TestCase):
    def test_summarizes_inherited_segment_timeline(self):
        mpd = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic"
  minimumUpdatePeriod="PT2S" timeShiftBufferDepth="PT30S"
  availabilityStartTime="2026-12-06T00:00:00Z" publishTime="2026-12-06T00:01:00Z">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <SegmentTemplate timescale="1000" startNumber="90">
        <SegmentTimeline>
          <S t="10000" d="2000" r="2" />
          <S d="2500" r="1" />
        </SegmentTimeline>
      </SegmentTemplate>
      <Representation id="video-720" bandwidth="1200000" width="1280" height="720" />
    </AdaptationSet>
  </Period>
</MPD>"""

        analysis = analyze_mpd_text(mpd)
        segment_info = analysis["best_video"]["segment_template"]

        self.assertEqual(analysis["minimum_update_period"], "PT2S")
        self.assertEqual(analysis["time_shift_buffer_depth"], "PT30S")
        self.assertEqual(analysis["availability_start_time"], "2026-12-06T00:00:00Z")
        self.assertEqual(analysis["publish_time"], "2026-12-06T00:01:00Z")
        self.assertEqual(segment_info["start_number"], 90)
        self.assertEqual(segment_info["timeline_entry_count"], 2)
        self.assertEqual(segment_info["timeline_segment_count"], 5)
        self.assertEqual(segment_info["timeline_start_seconds"], 10.0)
        self.assertEqual(segment_info["timeline_end_seconds"], 21.0)
        self.assertFalse(segment_info["timeline_has_negative_repeat"])

    def test_negative_repeat_is_reported_without_guessing_window_end(self):
        mpd = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <Representation id="video-live" bandwidth="500000" width="640" height="360">
        <SegmentTemplate timescale="1000" startNumber="12">
          <SegmentTimeline><S t="5000" d="2000" r="-1" /></SegmentTimeline>
        </SegmentTemplate>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""

        segment_info = analyze_mpd_text(mpd)["best_video"]["segment_template"]

        self.assertEqual(segment_info["timeline_start_seconds"], 5.0)
        self.assertEqual(segment_info["timeline_entry_count"], 1)
        self.assertIsNone(segment_info["timeline_segment_count"])
        self.assertIsNone(segment_info["timeline_end_seconds"])
        self.assertTrue(segment_info["timeline_has_negative_repeat"])

    def test_duration_only_template_is_reported_without_claiming_segment_count(self):
        mpd = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <SegmentTemplate timescale="2" duration="4" startNumber="7" />
      <Representation id="video-live" bandwidth="500000" width="640" height="360" />
    </AdaptationSet>
  </Period>
</MPD>"""

        segment_info = analyze_mpd_text(mpd)["best_video"]["segment_template"]

        self.assertEqual(segment_info["segment_duration_seconds"], 2.0)
        self.assertIsNone(segment_info["timeline_entry_count"])
        self.assertIsNone(segment_info["timeline_segment_count"])

    def test_representation_without_segment_template_is_unchanged(self):
        mpd = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic">
  <Period><AdaptationSet contentType="video" mimeType="video/mp4">
    <Representation id="video" bandwidth="500000" width="640" height="360" />
  </AdaptationSet></Period>
</MPD>"""

        analysis = analyze_mpd_text(mpd)

        self.assertIsNone(analysis["best_video"]["segment_template"])


if __name__ == "__main__":
    unittest.main()
