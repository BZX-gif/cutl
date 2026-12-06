"""CUTLY test suite — stdlib unittest (also collectable by pytest).

Pure-logic tests run anywhere.  Media tests generate tiny synthetic
videos with FFmpeg lavfi sources (no copyrighted footage) and are
skipped when no FFmpeg is available.

Run:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cutly import paths as cutly_paths
from cutly.analysis import analyze_audio, detect_scenes
from cutly.errors import (
    CancelledError, CutlyError, InsufficientSpaceError, ProjectError,
    SpeechUnavailableError, ValidationError,
)
from cutly.ffutil import run_and_poll, test_hw_encoder
from cutly.hardware import (
    PROFILES, HardwareInfo, profile_for_ram_mb, recommended_threads, select_profile,
)
from cutly.media import inspect_media
from cutly.paths import check_disk_space, find_ffmpeg, validate_new_output_path
from cutly.project import OutputSettings, Project, load_project, resolution_for, save_project
from cutly.render import (
    RenderRequest, build_assembly_command, build_command, build_segment_command,
    effective_transition, encoder_args, escape_drawtext, expected_duration, render,
)
from cutly.scoring import (
    AudioBucket, Clip, build_candidates, get_style, sanitize_clips,
    select_clips, validate_timestamp,
)
from cutly.speech import ManualCaptionsProvider, WhisperLocalProvider, parse_srt, write_srt, CaptionSegment

FFMPEG = find_ffmpeg()
requires_ffmpeg = unittest.skipUnless(FFMPEG, "FFmpeg not available in this environment")


def make_sample(ffmpeg, out_dir: Path) -> dict:
    """Tiny synthetic videos: scenes+pauses with audio, no-audio, vertical."""
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / "_parts"
    tmp.mkdir(exist_ok=True)

    def run(args, out):
        res = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y"] + args + [str(out)],
                             capture_output=True, text=True, timeout=300)
        assert res.returncode == 0, res.stderr[-500:]
        return out

    parts = []
    for i, (color, secs, hz) in enumerate([("red", 3, 440), ("blue", 3, None), ("green", 4, 880)]):
        tone = f"sine=frequency={hz}:duration={secs}" if hz else f"anullsrc=channel_layout=stereo:sample_rate=44100:d={secs}"
        parts.append(run([
            "-f", "lavfi", "-i", f"color=c={color}:s=640x360:r=30:d={secs}",
            "-f", "lavfi", "-i", tone,
            "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "veryfast",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest"], tmp / f"part{i}.mp4"))
    lst = tmp / "concat.txt"
    lst.write_text("".join(f"file '{p.resolve()}'\n" for p in parts), encoding="utf-8")
    with_audio = run(["-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy"],
                     out_dir / "with_audio.mp4")
    no_audio = run(["-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=4",
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"],
                   out_dir / "no_audio.mp4")
    vertical = run(["-f", "lavfi", "-i", "color=c=purple:s=270x480:r=30:d=4",
                    "-f", "lavfi", "-i", "sine=frequency=660:duration=4",
                    "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "veryfast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest"],
                   out_dir / "vertical.mp4")
    music = run(["-f", "lavfi", "-i", "sine=frequency=330:duration=20", "-c:a", "aac"],
                out_dir / "music.aac")
    return {"with_audio": str(with_audio), "no_audio": str(no_audio),
            "vertical": str(vertical), "music": str(music)}


# ======================================================================
# Pure logic tests (no FFmpeg needed)
# ======================================================================
class ProfileSelectionTests(unittest.TestCase):
    def test_ram_bands(self):
        self.assertEqual(profile_for_ram_mb(4000).id, 1)    # ~4 GB
        self.assertEqual(profile_for_ram_mb(8000).id, 2)    # ~8 GB
        self.assertEqual(profile_for_ram_mb(16000).id, 3)   # ~16 GB
        self.assertEqual(profile_for_ram_mb(32000).id, 4)   # ~32 GB

    def test_unknown_ram_is_conservative(self):
        self.assertEqual(select_profile(HardwareInfo()).id, 2)

    def test_override_wins_and_validates(self):
        hw = HardwareInfo(total_ram_mb=4000, available_ram_mb=4000)
        self.assertEqual(select_profile(hw, override=4).id, 4)
        with self.assertRaises(ValueError):
            select_profile(hw, override=9)

    def test_low_end_profile_is_sequential_and_capped(self):
        p1 = PROFILES[1]
        self.assertEqual(p1.max_concurrent_jobs, 1)
        self.assertLessEqual(p1.max_export_height, 720)
        self.assertFalse(p1.allow_speech)

    def test_threads_never_exceed_budget(self):
        hw = HardwareInfo(cpu_threads=32, cpu_cores=16)
        self.assertLessEqual(recommended_threads(PROFILES[1], hw), 2)
        self.assertGreaterEqual(recommended_threads(PROFILES[4], hw), 1)


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.style = get_style("gaming_highlights")
        self.buckets = [
            AudioBucket(0, 5, mean_db=-15, silent=False),
            AudioBucket(5, 10, mean_db=None, silent=True),
            AudioBucket(10, 15, mean_db=-18, silent=False),
        ]

    def test_candidates_from_cuts(self):
        cands = build_candidates(15, [5.0, 10.0], self.buckets, self.style)
        self.assertEqual([round(c.start) for c in cands], [0, 5, 10])
        silent = [c for c in cands if c.start == 5.0][0]
        self.assertTrue(silent.silent)
        self.assertEqual(silent.audio_score, 0.0)

    def test_silent_segment_penalised_user_mark_boosted(self):
        clips = select_clips(build_candidates(15, [5.0, 10.0], self.buckets, self.style),
                             self.style, 15, user_marks=[7.0])
        # user-marked silent segment must be selectable despite penalty
        self.assertTrue(any(c.start <= 7.0 <= c.end for c in clips))

    def test_selection_invariants(self):
        clips = select_clips(build_candidates(15, [5.0, 10.0], self.buckets, self.style),
                             self.style, 15)
        self.assertTrue(clips)
        for prev, cur in zip(clips, clips[1:]):
            self.assertLessEqual(prev.end, cur.start + 1e-9)  # non-overlapping, sorted
        for c in clips:
            self.assertGreaterEqual(c.start, 0.0)
            self.assertLessEqual(c.end, 15.0)
            self.assertTrue(c.reasons)  # every selection explains itself

    def test_validate_timestamp(self):
        self.assertEqual(validate_timestamp(5, 10), 5.0)
        with self.assertRaises(ValidationError):
            validate_timestamp(11, 10)
        with self.assertRaises(ValidationError):
            validate_timestamp("soon", 10)

    def test_sanitize_rejects_invalid_clip(self):
        with self.assertRaises(ValidationError):
            sanitize_clips([Clip(start=5, end=5)], 10)

    def test_all_styles_exist(self):
        for sid in ("gaming_highlights", "cinematic", "clean_gameplay",
                    "vertical_short", "youtube_full", "custom"):
            self.assertEqual(get_style(sid).id, sid)


class ProjectTests(unittest.TestCase):
    def test_save_and_reopen_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "proj.cutly.json"
            proj = Project(name="Test", source_path="/tmp/video.mp4", style_id="cinematic",
                           clips=[Clip(start=1, end=5, score=0.7, reasons=["x"])],
                           title_text="Hi", output=OutputSettings(width=1920, height=1080))
            save_project(proj, path)
            loaded = load_project(path)
            self.assertEqual(loaded.name, "Test")
            self.assertEqual(loaded.style_id, "cinematic")
            self.assertEqual(len(loaded.clips), 1)
            self.assertEqual(loaded.clips[0].end, 5)
            self.assertEqual(loaded.output.width, 1920)
            self.assertEqual(loaded.title_text, "Hi")

    def test_corrupt_project_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "bad.json"
            path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(ProjectError):
                load_project(path)

    def test_output_settings_validation(self):
        with self.assertRaises(ValidationError):
            OutputSettings(width=641, height=360).validate()  # odd width
        with self.assertRaises(ValidationError):
            OutputSettings(quality="ultra").validate()

    def test_resolution_for_aspects_even_and_capped(self):
        w, h = resolution_for("16:9", 720, None)
        self.assertEqual((w, h), (1280, 720))
        w, h = resolution_for("9:16", 720, None)
        self.assertEqual((w, h), (404, 720))
        self.assertEqual(w % 2, 0)
        self.assertEqual(h % 2, 0)


class CommandGenerationTests(unittest.TestCase):
    def _req(self, **kw):
        base = dict(source="in.mp4", clips=[Clip(start=1, end=6)],
                    output_path="out.mp4", width=1280, height=720, fps=30,
                    has_audio=True, threads=2)
        base.update(kw)
        return RenderRequest(**base)

    def test_command_is_argv_list_with_encoder(self):
        args = build_command(FFMPEG or "ffmpeg", self._req(), PROFILES[2])
        self.assertIsInstance(args, list)
        self.assertIn("libx264", args)
        self.assertIn("-filter_complex", args)
        self.assertNotIn("shell", args)

    def test_drawtext_escaping(self):
        esc = escape_drawtext("It's 100%: win!")
        self.assertIn("\\'", esc)
        self.assertIn("%%", esc)
        req = self._req(title_text="A:B")
        graph = " ".join(build_command("ffmpeg", req, PROFILES[2]))
        self.assertIn("A\\:B", graph)

    def test_xfade_offsets(self):
        clips = [Clip(start=0, end=2.6), Clip(start=6, end=9.6)]
        req = self._req(clips=clips, transition_seconds=0.6)
        t = effective_transition(clips, 0.6)
        self.assertAlmostEqual(t, 0.6)
        self.assertAlmostEqual(expected_duration(clips, t), 5.6)
        joined = " ".join(build_assembly_command("ffmpeg", req, ["s0.mp4", "s1.mp4"], PROFILES[2]))
        self.assertIn("xfade=transition=fade:duration=0.600:offset=2.000", joined)

    def test_transition_clamped_to_short_clip(self):
        clips = [Clip(start=0, end=1), Clip(start=2, end=9)]
        self.assertLess(effective_transition(clips, 5.0), 0.5)

    def test_encoder_args_shapes(self):
        self.assertIn("libx264", encoder_args("libx264", "balanced", PROFILES[2]))
        self.assertIn("h264_nvenc", encoder_args("h264_nvenc", "high", PROFILES[3]))
        self.assertIn("h264_amf", encoder_args("h264_amf", "fast", PROFILES[3]))
        self.assertIn("h264_qsv", encoder_args("h264_qsv", "balanced", PROFILES[3]))
        with self.assertRaises(ValidationError):
            encoder_args("h264_magic", "balanced", PROFILES[2])

    def test_segment_command_is_near_lossless_intermediate(self):
        args = build_segment_command("ffmpeg", self._req(), Clip(start=1, end=4), "seg.mp4", PROFILES[1])
        self.assertIn("12", args)  # crf 12
        self.assertIn("libx264", args)


class SpeechTests(unittest.TestCase):
    def test_srt_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "caps.srt"
            segs = [CaptionSegment(0.5, 2.0, "Hello world"), CaptionSegment(2.5, 4.0, "Second line")]
            write_srt(segs, path)
            loaded = parse_srt(path.read_text(encoding="utf-8"))
            self.assertEqual(len(loaded), 2)
            self.assertEqual(loaded[0].text, "Hello world")
            self.assertAlmostEqual(loaded[1].end, 4.0)

    def test_whisper_unavailable_is_honest(self):
        provider = WhisperLocalProvider()
        ok, _ = provider.available()
        if not ok:
            with self.assertRaises(SpeechUnavailableError):
                provider.transcribe("whatever.mp4")

    def test_manual_provider_needs_no_model(self):
        with self.assertRaises(SpeechUnavailableError):
            ManualCaptionsProvider().transcribe("whatever.mp4")


class PathSafetyTests(unittest.TestCase):
    def test_output_never_equals_source(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "video.mp4"
            src.write_bytes(b"x")
            with self.assertRaises(ValidationError):
                validate_new_output_path(src, src)

    def test_output_must_be_mp4_in_existing_folder(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "video.mp4"
            src.write_bytes(b"x")
            with self.assertRaises(ValidationError):
                validate_new_output_path(src, Path(td) / "out.mov")
            with self.assertRaises(ValidationError):
                validate_new_output_path(src, Path(td) / "missing" / "out.mp4")

    def test_insufficient_disk_space_detected(self):
        with self.assertRaises(InsufficientSpaceError):
            check_disk_space(tempfile.gettempdir(), 10 ** 12, what="test")

    def test_missing_ffmpeg_gives_clear_error(self):
        with mock.patch.dict(os.environ, {"CUTLY_FFMPEG": "/nonexistent/ffmpeg"}), \
                mock.patch.object(cutly_paths.shutil, "which", return_value=None), \
                mock.patch.object(cutly_paths, "_bundled_candidates", return_value=iter([])), \
                mock.patch.dict(sys.modules, {"imageio_ffmpeg": None}):
            with self.assertRaises(CutlyError):
                cutly_paths.require_ffmpeg()


# ======================================================================
# Media integration tests (need FFmpeg; samples are synthetic)
# ======================================================================
@requires_ffmpeg
class MediaIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.samples = make_sample(FFMPEG, Path(cls._tmp.name) / "samples")
        cls.profile = PROFILES[2]

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_inspect_with_audio(self):
        info = inspect_media(self.samples["with_audio"], ffmpeg=FFMPEG)
        self.assertAlmostEqual(info.duration, 10.0, delta=0.6)
        self.assertEqual((info.width, info.height), (640, 360))
        self.assertTrue(info.has_audio)
        self.assertGreater(info.fps, 0)

    def test_inspect_no_audio(self):
        info = inspect_media(self.samples["no_audio"], ffmpeg=FFMPEG)
        self.assertFalse(info.has_audio)

    def test_inspect_vertical(self):
        info = inspect_media(self.samples["vertical"], ffmpeg=FFMPEG)
        self.assertTrue(info.is_vertical)

    def test_corrupt_file_rejected(self):
        bad = Path(self._tmp.name) / "bad.mp4"
        bad.write_bytes(os.urandom(4096))
        with self.assertRaises(CutlyError):
            inspect_media(bad, ffmpeg=FFMPEG)

    def test_scene_detection_finds_cuts(self):
        info = inspect_media(self.samples["with_audio"], ffmpeg=FFMPEG)
        cuts, intensities = detect_scenes(FFMPEG, info.path, info, self.profile)
        self.assertTrue(any(abs(c - 3.0) < 0.75 for c in cuts), f"cuts={cuts}")
        self.assertTrue(any(abs(c - 6.0) < 0.75 for c in cuts), f"cuts={cuts}")
        self.assertTrue(all(0.0 <= v <= 1.0 for v in intensities.values()))

    def test_audio_analysis_finds_silence(self):
        info = inspect_media(self.samples["with_audio"], ffmpeg=FFMPEG)
        profile = replace(PROFILES[2], audio_chunk_seconds=2.0)
        buckets = analyze_audio(FFMPEG, info.path, info, profile)
        self.assertTrue(buckets)
        self.assertTrue(any(b.silent for b in buckets),
                        f"expected a silent bucket, got {buckets}")
        self.assertTrue(any(b.mean_db is not None and not b.silent for b in buckets))

    def _render(self, name, **kw):
        out = str(Path(self._tmp.name) / name)
        req = RenderRequest(output_path=out, threads=2, **kw)
        return render(FFMPEG, req, self.profile, progress_cb=lambda p, m: None), out

    def test_render_single_clip_verified(self):
        res, out = self._render("single.mp4", source=self.samples["with_audio"],
                                clips=[Clip(start=6.2, end=9.8)], width=640, height=360,
                                fps=30, has_audio=True)
        info = inspect_media(out, ffmpeg=FFMPEG)
        self.assertAlmostEqual(info.duration, 3.6, delta=0.6)
        self.assertTrue(info.has_audio)
        self.assertGreater(res.size_bytes, 0)

    def test_render_multi_clip_xfade_duration(self):
        clips = [Clip(start=0.2, end=2.8), Clip(start=6.2, end=9.8)]
        res, out = self._render("xfade.mp4", source=self.samples["with_audio"], clips=clips,
                                width=640, height=360, fps=30, has_audio=True,
                                transition_seconds=0.6)
        self.assertAlmostEqual(res.duration, 5.6, delta=0.7)

    def test_render_vertical_and_no_audio_music(self):
        res, out = self._render("vert.mp4", source=self.samples["with_audio"],
                                clips=[Clip(start=6.2, end=9.8)], width=404, height=720,
                                fps=30, has_audio=True)
        info = inspect_media(out, ffmpeg=FFMPEG)
        self.assertEqual((info.width, info.height), (404, 720))
        res2, out2 = self._render("nomus.mp4", source=self.samples["no_audio"],
                                  clips=[Clip(start=0.5, end=3.0)], width=640, height=360,
                                  fps=30, has_audio=False,
                                  music_path=self.samples["music"], music_volume=0.5)
        info2 = inspect_media(out2, ffmpeg=FFMPEG)
        self.assertTrue(info2.has_audio)  # music became the soundtrack
        self.assertAlmostEqual(info2.duration, 2.5, delta=0.6)

    def test_cancellation_pre_set_and_mid_run(self):
        # Pre-cancelled: deterministic immediate CancelledError, no file.
        out = str(Path(self._tmp.name) / "cancelled.mp4")
        req = RenderRequest(source=self.samples["with_audio"], clips=[Clip(start=0, end=3)],
                            output_path=out, width=640, height=360, fps=30, has_audio=True)
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(CancelledError):
            render(FFMPEG, req, self.profile, cancel=cancel)
        self.assertFalse(Path(out).exists())
        # Mid-run: cancel a long encode via the shared runner.
        cancel2 = threading.Event()
        timer = threading.Timer(0.5, cancel2.set)
        timer.start()
        args = [FFMPEG, "-hide_banner", "-f", "lavfi", "-i",
                "testsrc2=s=1280x720:r=30:d=30", "-c:v", "libx264", "-preset", "ultrafast",
                "-f", "null", "-"]
        with self.assertRaises(CancelledError):
            run_and_poll(args, cancel=cancel2)
        timer.cancel()

    def test_hw_encoder_fallback_to_cpu(self):
        if test_hw_encoder(FFMPEG, "h264_nvenc", timeout_s=15):
            self.skipTest("NVENC genuinely works here; nothing to fall back from")
        out = str(Path(self._tmp.name) / "fallback.mp4")
        req = RenderRequest(source=self.samples["with_audio"], clips=[Clip(start=6.2, end=8.2)],
                            output_path=out, width=640, height=360, fps=30, has_audio=True,
                            encoder="h264_nvenc")
        res = render(FFMPEG, req, self.profile, encoder_candidates=["h264_nvenc", "libx264"],
                     progress_cb=lambda p, m: None)
        self.assertEqual(res.encoder_used, "libx264")
        self.assertTrue(res.fell_back)
        self.assertTrue(Path(out).is_file())

    def test_source_file_unchanged_by_render(self):
        src = Path(self.samples["with_audio"])
        before = src.stat().st_mtime_ns, src.stat().st_size
        self._render("unchanged.mp4", source=str(src), clips=[Clip(start=0.2, end=2.0)],
                     width=640, height=360, fps=30, has_audio=True)
        after = src.stat().st_mtime_ns, src.stat().st_size
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
