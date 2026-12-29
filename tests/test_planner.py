import math
import unittest

from compressor.media import MediaInfo
from compressor.planner import Settings, build_plan


def media(audio_sizes=(1_000_000,), size=20_000_000, duration=100.0, audio_codec="aac", sample_rate=48000):
    streams = [{"index": 0, "codec_type": "video", "codec_name": "h264", "width": 1920,
                "height": 1080, "pix_fmt": "yuv420p", "field_order": "progressive"}]
    packets = {0: size - sum(audio_sizes)}
    for index, audio_size in enumerate(audio_sizes, 1):
        streams.append({"index": index, "codec_type": "audio", "codec_name": audio_codec,
                        "sample_rate": str(sample_rate), "channels": 2, "channel_layout": "stereo",
                        "disposition": {"default": index == 1}})
        packets[index] = audio_size
    return MediaInfo("test.mkv", {}, duration, size, streams, "matroska,webm", packets, {}, True)


class PlannerTests(unittest.TestCase):
    def test_copy_audio_and_unchanged_video_codec(self):
        info = media()
        plan = build_plan(info, Settings(target_bytes=10_000_000))
        self.assertFalse(plan.errors)
        self.assertEqual(plan.video_codec, "h264")
        self.assertEqual(plan.audio_actions[0]["codec"], "copy")
        self.assertLessEqual(plan.estimated_bytes, plan.target_bytes)
        self.assertEqual(info.streams[0]["width"], 1920)

    def test_emergency_retains_default_audio(self):
        info = media((6_000_000, 6_000_000))
        info.audios[0]["disposition"]["default"] = False
        info.audios[1]["disposition"]["default"] = True
        plan = build_plan(info, Settings(target_bytes=5_000_000, audio_policy="auto"))
        self.assertFalse(plan.errors)
        self.assertEqual(plan.audio_actions[0]["codec"], "drop")
        self.assertNotEqual(plan.audio_actions[1]["codec"], "drop")
        self.assertEqual(plan.audio_actions[1]["index"], 2)
        self.assertLessEqual(plan.estimated_bytes, 5_000_000)

    def test_proportional_keeps_all_tracks_and_caps_audio(self):
        info = media((3_000_000, 1_000_000))
        plan = build_plan(info, Settings(target_bytes=5_000_000, audio_policy="proportional"))
        self.assertFalse(plan.errors)
        self.assertEqual(len(plan.audio_actions), 2)
        self.assertTrue(all(a["codec"] not in {"copy", "drop"} for a in plan.audio_actions))
        audio_bytes = sum(a["bitrate"] * 100 / 8 for a in plan.audio_actions)
        self.assertLessEqual(audio_bytes, 5_000_000 * (4_000_000 / info.size))

    def test_forced_copy_refuses_too_small_target(self):
        plan = build_plan(media(), Settings(target_bytes=500_000, audio_policy="copy"))
        self.assertTrue(plan.errors)
        self.assertEqual(plan.audio_actions[0]["codec"], "copy")

    def test_six_tracks_default_to_copy_even_if_they_do_not_fit(self):
        info = media((2_000_000,) * 6, audio_codec="pcm_f32le")
        plan = build_plan(info, Settings(target_bytes=5_000_000))
        self.assertTrue(plan.errors)
        self.assertEqual([a["codec"] for a in plan.audio_actions], ["copy"] * 6)

    def test_quality_audio_opt_in_is_independent_of_size_policy(self):
        info = media((10_000_000,), audio_codec="pcm_f32le")
        plan = build_plan(info, Settings(mode="quality", process_audio=True))
        self.assertFalse(plan.errors)
        self.assertNotIn(plan.audio_actions[0]["codec"], ("copy", "drop"))

    def test_quality_ignores_size_and_copies_audio(self):
        plan = build_plan(media(), Settings(mode="quality", target_bytes=1))
        self.assertFalse(plan.errors)
        self.assertIsNone(plan.target_bytes)
        self.assertEqual(plan.video_bitrate, 0)
        self.assertEqual(plan.audio_actions[0]["codec"], "copy")
        self.assertTrue(any("可能比原文件大" in note for note in plan.notes))

    def test_quality_audio_processing_never_drops_tracks(self):
        plan = build_plan(media((6_000_000, 6_000_000), audio_codec="pcm_f32le"),
                          Settings(mode="quality", process_audio=True, audio_policy="emergency"))
        self.assertFalse(plan.errors)
        self.assertTrue(all(a["codec"] != "drop" for a in plan.audio_actions))

    def test_unknown_audio_size_fails_instead_of_assuming_zero(self):
        info = media()
        info.exact_sizes = False
        info.packet_sizes = {}
        plan = build_plan(info, Settings())
        self.assertTrue(any("体积未知" in error for error in plan.errors))

    def test_attachment_budget_included(self):
        info = media(())
        info.streams.append({"index": 5, "codec_type": "attachment", "extradata_size": 900_000})
        plan = build_plan(info, Settings(target_bytes=1_000_000))
        self.assertFalse(plan.errors)
        self.assertEqual(plan.copy_indexes, [5])
        self.assertLess(plan.video_bitrate, 10_000)
        self.assertLessEqual(plan.estimated_bytes, 1_000_000)

    def test_dynamic_hdr_rejected(self):
        info = media()
        info.raw["video_frame_side_data"] = [{"side_data_type": "HDR Dynamic Metadata SMPTE2094-40 (HDR10+)"}]
        self.assertTrue(build_plan(info, Settings()).passthrough)
        self.assertTrue(any("动态" in e for e in build_plan(info, Settings(below_limit="encode")).errors))

    def test_static_hdr_requires_hevc(self):
        info = media()
        info.raw["video_frame_side_data"] = [{"side_data_type": "Mastering display metadata"}]
        self.assertTrue(build_plan(info, Settings(below_limit="encode")).errors)
        info.video["codec_name"] = "hevc"
        plan = build_plan(info, Settings(below_limit="encode"))
        self.assertFalse(plan.errors)
        self.assertTrue(any("x265" in n for n in plan.notes))

    def test_sample_rate_not_silently_converted_for_opus(self):
        info = media((18_000_000,), audio_codec="pcm_f32le", sample_rate=44100)
        plan = build_plan(info, Settings(target_bytes=2_000_000, audio_policy="emergency"))
        # At this budget AAC cannot fit; Opus could, but would resample 44.1 kHz.
        self.assertTrue(plan.errors)
        self.assertFalse(any(a["codec"] == "libopus" for a in plan.audio_actions))

    def test_invalid_numbers_are_rejected(self):
        for target in (0, -1, math.inf, math.nan):
            with self.subTest(target=target):
                self.assertTrue(build_plan(media(), Settings(target_bytes=target)).errors)
        info = media()
        info.duration = math.nan
        self.assertTrue(build_plan(info, Settings()).errors)

    def test_multiple_video_streams_are_budgeted_for_copy(self):
        info = media(())
        info.streams.append({"index": 2, "codec_type": "video", "codec_name": "h264", "width": 320, "height": 200})
        info.packet_sizes[2] = 800_000
        plan = build_plan(info, Settings(target_bytes=1_000_000))
        self.assertEqual(plan.copy_indexes, [2])
        self.assertLessEqual(plan.estimated_bytes, 1_000_000)


if __name__ == "__main__":
    unittest.main()
