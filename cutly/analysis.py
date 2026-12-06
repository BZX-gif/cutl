"""Low-memory analysis: scene detection + audio activity.

Both passes *stream* through FFmpeg at reduced resolution / in small
chunks.  No video is decoded into Python memory and no large frame
buffers are held — timestamps and loudness numbers are all that come
back.  Work is sequential (one job at a time) and cancellable.
"""
from __future__ import annotations

import re
import threading

from .errors import AnalysisError, CancelledError
from .ffutil import parse_ffmpeg_time, raise_if_cancelled, run_and_poll
from .hardware import Profile
from .media import MediaInfo
from .scoring import AudioBucket, build_candidates, get_style, select_clips

_SHOWINFO_RE = re.compile(r"pts_time:\s*([0-9]+(?:\.[0-9]+)?)")
_SCD_TIME_RE = re.compile(r"lavfi\.scd\.time:\s*([0-9]+(?:\.[0-9]+)?)")
_SCD_SCORE_RE = re.compile(r"lavfi\.scd\.score:\s*([0-9]+(?:\.[0-9]+)?)")
_SILENCE_START_RE = re.compile(r"silence_start:\s*([0-9]+(?:\.[0-9]+)?)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([0-9]+(?:\.[0-9]+)?)\s*\|?\s*silence_duration:\s*([0-9.]+)")
_MEAN_VOL_RE = re.compile(r"mean_volume:\s*(-?[0-9.]+)\s*dB")
_MAX_VOL_RE = re.compile(r"max_volume:\s*(-?[0-9.]+)\s*dB")
_STATS_TIME_RE = re.compile(r"time=([0-9:.]+)")

# scdet reports the % of macroblocks that changed.  A full-frame hard cut
# scores ~15-100 depending on content; we collect everything >= 1 and
# treat >= _SCDET_MIN_SCORE as a real boundary.  Intensity 0..1 is the
# score normalised by 20 (documented heuristic — see scoring.py).
_SCDET_MIN_SCORE = 3.0


def _scene_progress(progress_cb, media, t, last_pct):
    if progress_cb and media.duration > 0:
        pct = int(min(99, max(0.0, t) / media.duration * 100))
        if pct != last_pct[0]:
            last_pct[0] = pct
            progress_cb("scene", pct, f"Scanning scenes… {t:.0f}s / {media.duration:.0f}s")


def _detect_scenes_scdet(ffmpeg, source, media, profile, progress_cb, cancel):
    """Primary detector: FFmpeg `scdet` filter (FFmpeg >= 5.1).  Returns
    (cuts, intensities) or None when the filter is unavailable."""
    vf = (f"fps={profile.analysis_fps:g},"
          f"scale={profile.analysis_width}:-2,"
          f"scdet=threshold=1.0")
    args = [ffmpeg, "-hide_banner", "-i", str(source),
            "-vf", vf, "-an", "-f", "null", "-"]
    found: dict = {}
    last_pct = [-1]

    def _on_line(line: str):
        tm = _SCD_TIME_RE.search(line)
        sm = _SCD_SCORE_RE.search(line)
        if tm and sm:
            t = round(float(tm.group(1)), 3)
            score = float(sm.group(1))
            if t > 0.05:
                found[t] = max(found.get(t, 0.0), score)
            _scene_progress(progress_cb, media, t, last_pct)
        elif "time=" in line:
            m = _STATS_TIME_RE.search(line)
            if m:
                t = parse_ffmpeg_time(m.group(1))
                if t is not None:
                    _scene_progress(progress_cb, media, t, last_pct)

    rc, tail = run_and_poll(args, cancel=cancel, on_log_line=_on_line)
    if rc != 0:
        if "scdet" in (tail or "") or "No such filter" in (tail or ""):
            return None  # filter missing in this FFmpeg build -> fallback
        raise AnalysisError(
            "Scene analysis failed — FFmpeg could not decode this file. "
            "The video may be corrupt or use an unsupported codec. "
            f"Technical detail: {(tail or '')[-300:].strip()}")
    cuts = sorted(t for t, s in found.items() if s >= _SCDET_MIN_SCORE)
    intensities = {t: max(0.0, min(1.0, found[t] / 20.0)) for t in cuts}
    return cuts, intensities


def _detect_scenes_select(ffmpeg, source, media, profile, progress_cb, cancel, threshold):
    """Fallback detector for older FFmpeg builds without `scdet`:
    select='gt(scene,T)' + showinfo timestamps."""
    vf = (f"fps={profile.analysis_fps:g},"
          f"scale={profile.analysis_width}:-2,"
          f"select='gt(scene,{threshold:g})',showinfo")
    args = [ffmpeg, "-hide_banner", "-i", str(source),
            "-vf", vf, "-an", "-f", "null", "-"]
    cuts: list = []
    last_pct = [-1]

    def _on_line(line: str):
        if "showinfo" in line and "pts_time" in line:
            m = _SHOWINFO_RE.search(line)
            if m:
                t = float(m.group(1))
                if t > 0.05:
                    cuts.append(round(t, 3))
                _scene_progress(progress_cb, media, t, last_pct)

    rc, tail = run_and_poll(args, cancel=cancel, on_log_line=_on_line)
    if rc != 0 and not cuts:
        raise AnalysisError(
            "Scene analysis failed — FFmpeg could not decode this file. "
            "The video may be corrupt or use an unsupported codec. "
            f"Technical detail: {(tail or '')[-300:].strip()}")
    uniq = sorted(set(cuts))
    return uniq, {t: 0.55 for t in uniq}


def detect_scenes(ffmpeg: str, source: str, media: MediaInfo, profile: Profile,
                  *, progress_cb=None, cancel: threading.Event | None = None,
                  threshold: float | None = None) -> tuple:
    """Return (scene-cut timestamps, {timestamp: intensity 0..1}).

    Streaming single pass at proxy resolution; cancellable.  Uses the
    ``scdet`` filter when available, else the classic
    ``select+showinfo`` method."""
    raise_if_cancelled(cancel)
    thr = profile.scene_threshold if threshold is None else threshold
    result = _detect_scenes_scdet(ffmpeg, source, media, profile, progress_cb, cancel)
    if result is None:
        result = _detect_scenes_select(ffmpeg, source, media, profile,
                                       progress_cb, cancel, thr)
    cuts, intensities = result
    if progress_cb:
        progress_cb("scene", 100, f"Scene scan done: {len(cuts)} cuts found")
    return cuts, intensities


def _silence_ranges(ffmpeg, source, media, cancel) -> list:
    """One streaming silencedetect pass -> [(start,end), ...] silent ranges."""
    args = [ffmpeg, "-hide_banner", "-i", str(source),
            "-af", "silencedetect=noise=-42dB:d=0.6", "-f", "null", "-"]
    ranges = []
    pending = [None]

    def _on_line(line: str):
        m = _SILENCE_START_RE.search(line)
        if m:
            pending[0] = float(m.group(1))
            return
        m = _SILENCE_END_RE.search(line)
        if m and pending[0] is not None:
            ranges.append((pending[0], float(m.group(1))))
            pending[0] = None

    rc, _ = run_and_poll(args, cancel=cancel, on_log_line=_on_line)
    if pending[0] is not None:  # silence running to EOF
        ranges.append((pending[0], float(media.duration)))
    return ranges


def analyze_audio(ffmpeg: str, source: str, media: MediaInfo, profile: Profile,
                  *, progress_cb=None, cancel: threading.Event | None = None) -> list:
    """Per-chunk loudness buckets + silence flags.  Sequential chunks,
    each decoded independently — bounded memory on any machine."""
    raise_if_cancelled(cancel)
    if not media.has_audio:
        if progress_cb:
            progress_cb("audio", 100, "No audio stream — skipping audio analysis")
        return []
    duration = float(media.duration)
    chunk = float(profile.audio_chunk_seconds)
    silent_ranges = _silence_ranges(ffmpeg, source, media, cancel)

    def _is_silent(a, b):
        for s, e in silent_ranges:
            if min(b, e) - max(a, s) > (b - a) * 0.8:
                return True
        return False

    buckets: list = []
    n_chunks = max(1, int(-(-duration // chunk)))  # ceil
    start = 0.0
    idx = 0
    while start < duration:
        raise_if_cancelled(cancel)
        end = min(duration, start + chunk)
        args = [ffmpeg, "-hide_banner", "-ss", f"{start:.3f}", "-t", f"{end-start:.3f}",
                "-i", str(source), "-af", "volumedetect", "-f", "null", "-"]
        mean_db = max_db = None
        captured = {}

        def _on_line(line: str, _cap=captured):
            m = _MEAN_VOL_RE.search(line)
            if m:
                try:
                    _cap["mean"] = float(m.group(1))
                except ValueError:
                    pass
            m = _MAX_VOL_RE.search(line)
            if m:
                try:
                    _cap["max"] = float(m.group(1))
                except ValueError:
                    pass

        rc, _ = run_and_poll(args, cancel=cancel, on_log_line=_on_line)
        mean_db = captured.get("mean")
        max_db = captured.get("max")
        # volumedetect prints -inf for digital silence
        silent = _is_silent(start, end) or mean_db is None or mean_db < -60
        if mean_db is not None and mean_db < -90:
            mean_db = None
        buckets.append(AudioBucket(start=round(start, 3), end=round(end, 3),
                                   mean_db=mean_db, max_db=max_db, silent=bool(silent)))
        idx += 1
        if progress_cb:
            pct = int(idx / n_chunks * 100) if n_chunks else 100
            progress_cb("audio", min(100, pct),
                        f"Analysing audio… {end:.0f}s / {duration:.0f}s")
        start = end
    if progress_cb:
        progress_cb("audio", 100, "Audio analysis done")
    return buckets


def run_analysis(ffmpeg: str, media: MediaInfo, profile: Profile, style_id: str,
                 *, progress_cb=None, cancel: threading.Event | None = None,
                 user_marks=()) -> dict:
    """Full pipeline: scenes -> audio -> candidates -> scored clips.

    Returns a dict with ``clips``, ``scene_cuts`` and serialisable
    ``buckets`` (for caching inside the project file)."""
    style = get_style(style_id)
    cuts, intensities = detect_scenes(ffmpeg, media.path, media, profile,
                                      progress_cb=progress_cb, cancel=cancel,
                                      threshold=style_scene_threshold(style, profile))
    buckets = analyze_audio(ffmpeg, media.path, media, profile,
                            progress_cb=progress_cb, cancel=cancel)
    candidates = build_candidates(media.duration, cuts, buckets, style,
                                  scene_intensities=intensities)
    clips = select_clips(candidates, style, media.duration, user_marks=user_marks)
    return {
        "clips": clips,
        "scene_cuts": cuts,
        "buckets": [{"start": b.start, "end": b.end, "mean_db": b.mean_db,
                     "max_db": b.max_db, "silent": b.silent} for b in buckets],
        "candidates": len(candidates),
    }


def style_scene_threshold(style, profile: Profile) -> float:
    # Style intent nudges the detector threshold, bounded to sane values.
    return max(0.15, min(0.8, profile.scene_threshold))
