"""Unit tests for the pure logic in Night Watch (no network, no audio, no
config.json needed). Run with:  python3 -m unittest discover tests"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import nws_pull  # noqa: E402
import scanner_capture as scap  # noqa: E402
import scanner_transcribe as st  # noqa: E402
from app import ALERT_LINE  # noqa: E402


def cfg_with(keywords=(), streets=(), quiet=()):
    return {"alerts": {"priority_keywords": list(keywords),
                       "near_streets": list(streets),
                       "quiet_hours": list(quiet)}}


class TestMatchAlerts(unittest.TestCase):
    def test_keyword_hits(self):
        cfg = cfg_with(keywords=["shots fired", "pursuit"])
        hits = st.match_alerts("Units responding, shots fired at the plaza", cfg)
        self.assertIn(("priority", "shots fired"), hits)

    def test_no_substring_false_positive(self):
        cfg = cfg_with(keywords=["armed"], streets=["main"])
        self.assertEqual(st.match_alerts("resident was alarmed by the noise", cfg), [])
        self.assertEqual(st.match_alerts("crews will maintain the perimeter", cfg), [])

    def test_word_boundary_still_matches_edges(self):
        cfg = cfg_with(keywords=["armed"], streets=["main"])
        self.assertEqual(len(st.match_alerts("suspect is armed, near Main and 5th", cfg)), 2)

    def test_multiword_survives_extra_whitespace(self):
        cfg = cfg_with(keywords=["structure fire"])
        self.assertEqual(len(st.match_alerts("reported structure  fire on the east side", cfg)), 1)

    def test_case_insensitive(self):
        cfg = cfg_with(streets=["wornall"])
        self.assertEqual(len(st.match_alerts("respond to WORNALL ROAD", cfg)), 1)


class TestCollapseRepeats(unittest.TestCase):
    def test_whisper_loop_collapses(self):
        text = "Pursuit, Summit. " * 12
        self.assertEqual(st.collapse_repeats(text.strip()), "Pursuit, Summit.")

    def test_double_statement_kept(self):
        # dispatchers really do say things twice; only 3+ repeats collapse
        text = "shots fired shots fired at 39th"
        self.assertEqual(st.collapse_repeats(text), text)

    def test_normal_text_untouched(self):
        text = "engine 30 respond to a structure fire at 12th and vine"
        self.assertEqual(st.collapse_repeats(text), text)

    def test_single_word_run(self):
        self.assertEqual(st.collapse_repeats("copy copy copy copy"), "copy")


class TestQuietHours(unittest.TestCase):
    def in_quiet_at(self, spans, hour):
        cfg = cfg_with(quiet=spans)
        real = st.datetime

        class Fake:
            @staticmethod
            def now():
                return real(2026, 1, 1, hour, 0)
        st.datetime = Fake
        try:
            return st.in_quiet_hours(cfg)
        finally:
            st.datetime = real

    def test_simple_span(self):
        self.assertTrue(self.in_quiet_at(["9-17"], 12))
        self.assertFalse(self.in_quiet_at(["9-17"], 18))

    def test_wraps_midnight(self):
        self.assertTrue(self.in_quiet_at(["23-6"], 2))
        self.assertTrue(self.in_quiet_at(["23-6"], 23))
        self.assertFalse(self.in_quiet_at(["23-6"], 12))

    def test_garbage_span_ignored(self):
        self.assertFalse(self.in_quiet_at(["not-hours", ""], 3))


class TestSegments(unittest.TestCase):
    def test_feed_of(self):
        self.assertEqual(st.feed_of("/x/spool/seg-23630-20260622-123539.wav"), "23630")
        self.assertEqual(st.feed_of("weird.wav"), "?")

    def test_seg_time_from_name(self):
        t = st.seg_time("/x/spool/seg-23630-20260622-123539.wav")
        self.assertEqual((t.year, t.month, t.day, t.hour, t.minute, t.second),
                         (2026, 6, 22, 12, 35, 39))


class TestAlertNoteFormat(unittest.TestCase):
    def test_new_separator_parses(self):
        line = "- **2026-08-22 21:14** [priority] **shots fired** _(feed 23630)_ -- Units responding"
        m = ALERT_LINE.match(line)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(3), "shots fired")
        self.assertEqual(m.group(4), "23630")

    def test_legacy_em_dash_still_parses(self):
        line = "- **2026-06-15 09:02** [nearby] **wornall** _(feed 36219)_ — medical call"
        m = ALERT_LINE.match(line)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(5), "medical call")

    def test_no_feed_tag(self):
        line = "- **2026-06-15 09:02** [nearby] **wornall** -- medical call"
        m = ALERT_LINE.match(line)
        self.assertIsNotNone(m)
        self.assertIsNone(m.group(4))


class TestAdFilter(unittest.TestCase):
    def test_ad_detected(self):
        self.assertTrue(st.looks_like_ad(
            "Download Mistplay today and use code SCANNER for a gift card"))

    def test_dispatch_not_ad(self):
        self.assertFalse(st.looks_like_ad("Engine 30, structure fire, 12th and Vine"))


class TestPlayerPage(unittest.TestCase):
    def test_hls_page(self):
        page = ('ListenPlayer.init("m", { feedId: 36219, relayUrl: "", '
                'hlsEnabled: true, '
                'hlsUrl: "https:\\/\\/hls-o1.broadcastify.com\\/s2\\/feed\\/36219\\/playlist.m3u8", '
                'sessionId: "x" });')
        self.assertEqual(scap.parse_player_page(page),
                         "https://hls-o1.broadcastify.com/s2/feed/36219/playlist.m3u8")

    def test_relay_page_wins_over_hls(self):
        page = ('relayUrl: "https:\\/\\/broadcastify.cdnstream1.com\\/36219", '
                'hlsUrl: "https:\\/\\/hls-o1.broadcastify.com\\/s2\\/feed\\/36219\\/playlist.m3u8"')
        self.assertEqual(scap.parse_player_page(page),
                         "https://broadcastify.cdnstream1.com/36219")

    def test_legacy_inline_url(self):
        page = 'var url = "https://audio12.broadcastify.com/36219.mp3";'
        self.assertEqual(scap.parse_player_page(page),
                         "https://audio12.broadcastify.com/36219.mp3")

    def test_miss_returns_empty(self):
        self.assertEqual(scap.parse_player_page("<html>nothing here</html>"), "")


class TestNws(unittest.TestCase):
    def test_severity_floor(self):
        self.assertTrue(nws_pull.meets("Extreme", "Severe"))
        self.assertTrue(nws_pull.meets("Severe", "Severe"))
        self.assertFalse(nws_pull.meets("Moderate", "Severe"))
        self.assertFalse(nws_pull.meets("Unknown", "Severe"))

    def test_simplify_defaults(self):
        out = nws_pull.simplify({"properties": {"event": "Tornado Warning",
                                                "severity": "Extreme"}, "geometry": None})
        self.assertEqual(out["event"], "Tornado Warning")
        self.assertEqual(out["severity"], "Extreme")
        self.assertIsNone(out["geometry"])

    def test_until_clause(self):
        self.assertIn("until", nws_pull.until_clause("2026-08-22T15:15:00-05:00"))
        self.assertEqual(nws_pull.until_clause(""), "")


class TestWindowRms(unittest.TestCase):
    def test_burst_beats_whole_file_average(self):
        # 30s of silence with a 1s loud burst: whole-file RMS would sit near
        # the gate; the windowed peak must clear it decisively.
        rate = 16000
        samples = [0] * (rate * 30)
        for i in range(rate):
            samples[rate * 10 + i] = 8000 if i % 2 else -8000
        peak = st._window_peak_rms(samples, rate)
        self.assertGreater(peak, st.SILENCE_RMS)
        whole = (sum(s * s for s in samples) / len(samples)) ** 0.5
        self.assertGreater(peak, whole)

    def test_silence_stays_silent(self):
        self.assertLess(st._window_peak_rms([0] * 16000, 16000), st.SILENCE_RMS)
        self.assertEqual(st._window_peak_rms([], 16000), 0.0)


if __name__ == "__main__":
    unittest.main()
