"""FFmpeg rendering: pure command construction + cancellable runner.

Safety rules enforced here:
* argv lists only — never a shell string, never ``shell=True``;
* user text (titles, caption paths) is escaped for FFmpeg's filter
  parser before it enters a filtergraph;
* the output path is validated (extension, folder, never == source);
* progress comes from FFmpeg's own ``-stats`` output (``time=``);
* a hardware encoder is attempted only when the caller says it was
  test-verified, and any failure falls back to libx264 (CPU) — the
  fallback is reported, never hidden;
* success is claimed only after the output file is re-probed and has
  a positive duration and a video stream.
"""
from __future__ import annotations

import re
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .errors import CancelledError, RenderError, ValidationError
from .ffutil import parse_ffmpeg_time, raise_if_cancelled, run_and_poll
from .hardware import Profile
from .media import inspect_media
from .paths import check_disk_space, ensure_app_dirs, validate_new_output_path
from .scoring import Clip

QUALITY_CRF = {"high": 16, "balanced": 20, "fast": 24}
_TIME_EQ_RE = re.compile(r"time=([0-9:.]+)")


@dataclass
class RenderRequest:
    source: str
    clips: list = field(default_factory=list)   # enabled clips, timeline order
    output_path: str = ""
    width: int = 1280
    height: int = 720
    fps: int = 30
    quality: str = "balanced"
    aspect_mode: str = "crop"       # crop | pad
    music_path: str = ""
    music_volume: float = 0.25      # 0..1 gain
    original_volume: float = 1.0    # 0..1 gain
    title_text: str = ""
    outro_text: str = ""
    transition_seconds: float = 0.0
    captions_srt: str = ""
    has_audio: bool = True
    threads: int = 0
    encoder: str = "libx264"        # resolved encoder for this attempt


@dataclass
class RenderResult:
    output_path: str
    duration: float
    size_bytes: int
    encoder_used: str
    fell_back: bool = False
    width: int = 0
    height: int = 0


# --------------------------------------------------------------------------
# Escaping + pure helpers (unit-tested without running FFmpeg)
# --------------------------------------------------------------------------
def escape_drawtext(text: str) -> str:
    """Escape user text for FFmpeg's drawtext filter parser."""
    t = " ".join(str(text or "").split())[:120]  # single line, bounded
    t = t.replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:").replace("%", "%%")
    return t


def escape_subtitles_path(path) -> str:
    """Escape a .srt path for the subtitles filter (incl. Windows drives)."""
    p = str(Path(path).resolve()).replace("\\", "/")
    p = p.replace("'", "\\'").replace(":", "\\:")
    return f"'{p}'"


def effective_transition(clips, requested: float) -> float:
    if len(clips) < 2 or requested <= 0:
        return 0.0
    shortest = min(c.duration for c in clips)
    t = min(float(requested), shortest * 0.45)
    return t if t >= 0.05 else 0.0


def expected_duration(clips, transition: float) -> float:
    total = sum(c.duration for c in clips)
    if len(clips) > 1 and transition > 0:
        total -= transition * (len(clips) - 1)
    return max(0.0, total)


def encoder_args(encoder: str, quality: str, profile: Profile) -> list:
    crf = QUALITY_CRF.get(quality, 20)
    if encoder == "libx264":
        if quality == "high":
            preset = "medium" if profile.id >= 3 else "fast"
        elif quality == "fast":
            preset = "veryfast" if profile.id <= 2 else "fast"
        else:
            preset = profile.render_preset
        return ["-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p"]
    if encoder == "h264_nvenc":
        preset = {"high": "p7", "balanced": "p4", "fast": "p1"}[quality]
        return ["-c:v", "h264_nvenc", "-preset", preset, "-rc", "vbr", "-cq", str(crf), "-b:v", "0"]
    if encoder == "h264_amf":
        q = {"high": "quality", "balanced": "balanced", "fast": "speed"}[quality]
        return ["-c:v", "h264_amf", "-quality", q, "-rc", "cqp",
                "-qp_i", str(crf), "-qp_p", str(crf)]
    if encoder == "h264_qsv":
        preset = {"high": "medium", "balanced": "medium", "fast": "fast"}[quality]
        return ["-c:v", "h264_qsv", "-preset", preset, "-global_quality", str(crf)]
    raise ValidationError(f"Unknown encoder '{encoder}'. Use libx264 or a detected hardware encoder.")


def _scale_filter(req: RenderRequest) -> str:
    if req.aspect_mode == "pad":
        return (f"fps={req.fps},scale={req.width}:{req.height}:force_original_aspect_ratio=decrease,"
                f"pad={req.width}:{req.height}:(ow-iw)/2:(oh-ih)/2,setsar=1")
    # crop-fill (default): centre-crop to fill the frame, no bars
    return (f"fps={req.fps},scale={req.width}:{req.height}:force_original_aspect_ratio=increase,"
            f"crop={req.width}:{req.height},setsar=1")


def _video_chain(i: int, req: RenderRequest, clip: Clip) -> str:
    # NOTE: clipping uses trim/atrim filters, NOT input seeking (-ss before
    # -i).  Input seeking combined with a complex filtergraph triggers an
    # FFmpeg "Changing audio frame properties on the fly is not supported"
    # failure on AAC sources (verified empirically).  Trimming decodes and
    # discards unwanted frames — slower for very late clips in huge files,
    # but correct on every input.  All decoding streams; nothing is held
    # in RAM.
    return (f"[{i}:v]trim=start={clip.start:.3f}:end={clip.end:.3f},setpts=PTS-STARTPTS,"
            f"{_scale_filter(req)},setpts=PTS-STARTPTS[v{i}]")


def _audio_chain(i: int, req: RenderRequest, clip: Clip) -> str:
    return (f"[{i}:a]atrim=start={clip.start:.3f}:end={clip.end:.3f},asetpts=PTS-STARTPTS,"
            f"aresample=48000,aformat=sample_fmts=fltp,"
            f"volume={req.original_volume:.3f},asetpts=PTS-STARTPTS[a{i}]")


def build_filtergraph(req: RenderRequest, transition: float, *, segment_mode: bool = False) -> tuple:
    """Returns (filtergraph, video_label, audio_label_or_None).

    Direct mode trims/scaled from the source inputs.  Segment mode
    (multi-clip assembly) expects pre-rendered segment files: inputs
    are only normalised (fps, timestamps, audio format/volume) — no
    trimming, no seeking.  This avoids a verified FFmpeg deadlock:
    ``xfade`` over the same file opened multiple times with trim
    filters can hang forever, while xfade over distinct segment
    files is the standard, reliable pattern."""
    n = len(req.clips)
    if segment_mode:
        parts = [f"[{i}:v]fps={req.fps},setpts=PTS-STARTPTS[v{i}]" for i in range(n)]
        if req.has_audio:
            parts += [
                f"[{i}:a]aresample=48000,aformat=sample_fmts=fltp,"
                f"volume={req.original_volume:.3f},asetpts=PTS-STARTPTS[a{i}]"
                for i in range(n)
            ]
    else:
        parts = [_video_chain(i, req, req.clips[i]) for i in range(n)]
        if req.has_audio:
            parts += [_audio_chain(i, req, req.clips[i]) for i in range(n)]

    # --- video join ---
    if n == 1:
        joined_v = "v0"
    elif transition > 0:
        prev = "v0"
        acc = req.clips[0].duration
        for k in range(1, n):
            offset = max(0.0, acc - transition)
            label = f"vx{k}"
            parts.append(f"[{prev}][v{k}]xfade=transition=fade:duration={transition:.3f}:offset={offset:.3f}[{label}]")
            prev = label
            acc += req.clips[k].duration - transition
        joined_v = prev
    else:
        inputs = "".join(f"[v{i}]" for i in range(n))
        parts.append(f"{inputs}concat=n={n}:v=1:a=0[vcat]")
        joined_v = "vcat"

    # --- overlays on joined video ---
    total = expected_duration(req.clips, transition)
    overlays = []
    if req.title_text.strip():
        dur = max(0.5, min(4.0, total * 0.25)) if total > 0 else 3.0
        fs = max(20, req.height // 14)
        overlays.append(
            f"drawtext=text='{escape_drawtext(req.title_text)}':fontcolor=white:fontsize={fs}:"
            f"x=(w-text_w)/2:y=h*0.07:box=1:boxcolor=black@0.4:boxborderw=12:"
            f"enable='between(t,0,{dur:.2f})'")
    if req.outro_text.strip() and total > 1.0:
        dur = min(3.0, total * 0.3)
        fs = max(18, req.height // 18)
        overlays.append(
            f"drawtext=text='{escape_drawtext(req.outro_text)}':fontcolor=white:fontsize={fs}:"
            f"x=(w-text_w)/2:y=h*0.82:box=1:boxcolor=black@0.4:boxborderw=12:"
            f"enable='between(t,{max(0.0, total - dur):.2f},{total:.2f})'")
    if req.captions_srt:
        overlays.append(f"subtitles={escape_subtitles_path(req.captions_srt)}")
    overlays.append("format=yuv420p")
    parts.append(f"[{joined_v}]{','.join(overlays)}[vout]")

    # --- audio join / music mix ---
    audio_label = None
    music_idx = n if req.music_path else None
    if req.has_audio:
        if n == 1:
            joined_a = "a0"
        elif transition > 0:
            prev = "a0"
            for k in range(1, n):
                label = f"ax{k}"
                parts.append(f"[{prev}][a{k}]acrossfade=d={transition:.3f}[{label}]")
                prev = label
            joined_a = prev
        else:
            inputs = "".join(f"[a{i}]" for i in range(n))
            parts.append(f"{inputs}concat=n={n}:v=0:a=1[acat]")
            joined_a = "acat"
        if req.music_path:
            parts.append(
                f"[{music_idx}:a]aresample=48000,aformat=sample_fmts=fltp,"
                f"volume={req.music_volume:.3f},asetpts=PTS-STARTPTS[mus]")
            parts.append(f"[{joined_a}][mus]amix=inputs=2:duration=first:weights='1 1':normalize=0,"
                         f"alimiter=limit=0.95[aout]")
            audio_label = "aout"
        else:
            parts.append(f"[{joined_a}]anull[aout]")
            audio_label = "aout"
    elif req.music_path:
        parts.append(
            f"[{music_idx}:a]aresample=48000,aformat=sample_fmts=fltp,"
            f"volume={req.music_volume:.3f},asetpts=PTS-STARTPTS[aout]")
        audio_label = "aout"
    return ";".join(parts), "vout", audio_label


def build_command(ffmpeg: str, req: RenderRequest, profile: Profile) -> list:
    """Pure argv construction.  No shell, no string concatenation of
    unsanitised input into a command line."""
    if not req.clips:
        raise ValidationError("Cannot render: no clips selected.")
    if req.width % 2 or req.height % 2:
        raise ValidationError("Output width/height must be even.")
    transition = effective_transition(req.clips, req.transition_seconds)
    args = [ffmpeg, "-hide_banner", "-stats"]
    for _c in req.clips:  # one input per clip; trim/atrim filters do the clipping
        args += ["-i", str(req.source)]
    if req.music_path:
        args += ["-stream_loop", "-1", "-i", str(req.music_path)]
    graph, vlabel, alabel = build_filtergraph(req, transition)
    args += ["-filter_complex", graph, "-map", f"[{vlabel}]"]
    if alabel:
        args += ["-map", f"[{alabel}]"]
    args += encoder_args(req.encoder, req.quality, profile)
    if alabel:
        args += ["-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2"]
    else:
        args += ["-an"]
    if req.music_path and not req.has_audio:
        # Music-only soundtrack: the looped music input is infinite, so
        # bound the recording to the video length (otherwise FFmpeg
        # would encode forever waiting for the audio to end).
        total = expected_duration(req.clips, transition)
        args += ["-t", f"{total:.3f}"]
    if req.threads and req.threads > 0:
        args += ["-threads", str(int(req.threads))]
    args += ["-max_muxing_queue_size", "2048", "-movflags", "+faststart",
             "-y", str(req.output_path)]
    return args


def build_segment_command(ffmpeg: str, req: RenderRequest, clip: Clip,
                          out_path, profile: Profile) -> list:
    """Stage A (multi-clip only): render one clip to a near-lossless
    intermediate segment.  Simple single-input command — no complex
    graph, so no xfade/seek pitfalls.  Sequential, disk-based."""
    vf = (f"trim=start={clip.start:.3f}:end={clip.end:.3f},setpts=PTS-STARTPTS,"
          f"{_scale_filter(req)},format=yuv420p")
    args = [ffmpeg, "-hide_banner", "-stats", "-i", str(req.source), "-vf", vf]
    if req.has_audio:
        af = (f"atrim=start={clip.start:.3f}:end={clip.end:.3f},asetpts=PTS-STARTPTS,"
              f"aresample=48000,aformat=sample_fmts=fltp")
        args += ["-af", af, "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
    else:
        args += ["-an"]
    preset = "veryfast" if profile.id <= 2 else profile.render_preset
    args += ["-c:v", "libx264", "-preset", preset, "-crf", "12", "-pix_fmt", "yuv420p"]
    if req.threads and req.threads > 0:
        args += ["-threads", str(int(req.threads))]
    args += ["-y", str(out_path)]
    return args


def build_assembly_command(ffmpeg: str, req: RenderRequest, segments: list,
                           profile: Profile) -> list:
    """Stage B (multi-clip only): join segment files with transitions /
    hard cuts, overlays, captions and music; final quality encode."""
    if req.width % 2 or req.height % 2:
        raise ValidationError("Output width/height must be even.")
    transition = effective_transition(req.clips, req.transition_seconds)
    args = [ffmpeg, "-hide_banner", "-stats"]
    for seg in segments:
        args += ["-i", str(seg)]
    if req.music_path:
        args += ["-stream_loop", "-1", "-i", str(req.music_path)]
    graph, vlabel, alabel = build_filtergraph(req, transition, segment_mode=True)
    args += ["-filter_complex", graph, "-map", f"[{vlabel}]"]
    if alabel:
        args += ["-map", f"[{alabel}]"]
    args += encoder_args(req.encoder, req.quality, profile)
    if alabel:
        args += ["-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2"]
    else:
        args += ["-an"]
    if req.music_path and not req.has_audio:
        total = expected_duration(req.clips, transition)
        args += ["-t", f"{total:.3f}"]
    if req.threads and req.threads > 0:
        args += ["-threads", str(int(req.threads))]
    args += ["-max_muxing_queue_size", "2048", "-movflags", "+faststart",
             "-y", str(req.output_path)]
    return args


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------
def _estimate_output_mb(req: RenderRequest, transition: float) -> float:
    total = expected_duration(req.clips, transition)
    pixels = req.width * req.height
    mb_per_sec = 2.0 * (pixels / (1280 * 720))  # ~16 Mbps at 720p — generous headroom
    return max(200.0, total * mb_per_sec * 1.5)


def _remove_partial(path):
    try:
        p = Path(path)
        if p.is_file():
            p.unlink()
    except Exception:
        pass


def render(ffmpeg: str, req: RenderRequest, profile: Profile, *,
           encoder_candidates: list | None = None,
           progress_cb=None, cancel: threading.Event | None = None,
           temp_dir: str | None = None) -> RenderResult:
    """Render with encoder fallback.  ``progress_cb(pct:int, msg:str)``.

    Raises CancelledError (partial output deleted) or RenderError with
    the FFmpeg tail — success is only returned after re-probing the
    finished file.
    """
    raise_if_cancelled(cancel)
    if not req.clips:
        raise ValidationError("No clips to render. Add or enable at least one clip.")
    validate_new_output_path(req.source, req.output_path)
    transition = effective_transition(req.clips, req.transition_seconds)
    total = expected_duration(req.clips, transition)
    out = Path(req.output_path)
    check_disk_space(out.parent, _estimate_output_mb(req, transition),
                     what="this export (with safety headroom)")
    dirs = ensure_app_dirs()
    work_temp = Path(temp_dir) if temp_dir else dirs["temp"]
    work_temp.mkdir(parents=True, exist_ok=True)
    log_path = work_temp / f"render-{uuid.uuid4().hex[:8]}.log"

    candidates = list(encoder_candidates) if encoder_candidates else [req.encoder or "libx264"]
    if "libx264" not in candidates:
        candidates.append("libx264")  # CPU fallback is always available

    def _run(args, *, total_seconds, lo, hi, label, log):
        """Run one FFmpeg command, mapping its time= progress into [lo,hi]."""
        state = {"last": -1}

        def _on_line(line: str):
            if "time=" in line and progress_cb:
                m = _TIME_EQ_RE.search(line)
                if m:
                    t = parse_ffmpeg_time(m.group(1))
                    if t is not None and total_seconds > 0:
                        frac = min(1.0, t / total_seconds)
                        pct = int(lo + frac * (hi - lo))
                        if pct != state["last"]:
                            state["last"] = pct
                            progress_cb(pct, f"{label}… {pct}%")

        return run_and_poll(args, cancel=cancel, on_log_line=_on_line, log_path=str(log))

    def _verify(encoder, attempt, tail):
        if out.is_file() and out.stat().st_size > 0:
            try:
                info = inspect_media(out, ffmpeg=ffmpeg)
            except Exception as exc:
                return None, f"\nOutput verification failed: {exc}"
            if info.duration > 0 and info.width > 0:
                if progress_cb:
                    progress_cb(100, "Render complete — output verified")
                return RenderResult(
                    output_path=str(out), duration=info.duration,
                    size_bytes=out.stat().st_size, encoder_used=encoder,
                    fell_back=(attempt > 0), width=info.width, height=info.height), ""
            return None, "\nOutput verified as empty/invalid."
        return None, tail

    last_tail = ""
    if len(req.clips) == 1:
        # Direct single-command render (proven path, one encode).
        for attempt, encoder in enumerate(candidates):
            raise_if_cancelled(cancel)
            attempt_req = RenderRequest(**{**vars(req), "encoder": encoder})
            args = build_command(ffmpeg, attempt_req, profile)
            if progress_cb:
                progress_cb(0, f"Rendering with {encoder}…")
            try:
                rc, tail = _run(args, total_seconds=total, lo=0, hi=99,
                                label=f"Rendering with {encoder}", log=log_path)
            except CancelledError:
                _remove_partial(out)
                raise
            last_tail = tail or ""
            if rc == 0:
                result, note = _verify(encoder, attempt, last_tail)
                if result:
                    return result
                last_tail += note
            _remove_partial(out)
            if attempt < len(candidates) - 1 and progress_cb:
                progress_cb(0, f"{encoder} failed — falling back to {candidates[attempt + 1]}…")
    else:
        # Two-stage render: per-clip segments (disk-based, sequential),
        # then assembly.  Avoids the xfade+same-file deadlock and keeps
        # memory bounded on low-end machines.
        import shutil as _shutil

        seg_dir = work_temp / f"segments-{uuid.uuid4().hex[:8]}"
        seg_dir.mkdir(parents=True, exist_ok=True)
        segments = []
        try:
            sum_durs = sum(c.duration for c in req.clips) or 1.0
            done_dur = 0.0
            for idx, clip in enumerate(req.clips):
                raise_if_cancelled(cancel)
                seg = seg_dir / f"seg{idx:03d}.mp4"
                args = build_segment_command(ffmpeg, req, clip, seg, profile)
                if progress_cb:
                    pct0 = int(40 * done_dur / sum_durs)
                    progress_cb(pct0, f"Preparing clip {idx + 1}/{len(req.clips)}…")
                lo = 40 * done_dur / sum_durs
                hi = 40 * (done_dur + clip.duration) / sum_durs
                rc, tail = _run(args, total_seconds=clip.duration, lo=lo, hi=hi,
                                label=f"Preparing clip {idx + 1}/{len(req.clips)}",
                                log=log_path)
                if rc != 0 or not seg.is_file() or seg.stat().st_size == 0:
                    detail = " ".join((tail or "").split())[-400:]
                    raise RenderError(
                        f"Export failed while preparing clip {idx + 1} "
                        f"({clip.start:.1f}s–{clip.end:.1f}s). Your source video "
                        f"is untouched. Log: {log_path}. Technical detail: {detail}")
                segments.append(seg)
                done_dur += clip.duration
            for attempt, encoder in enumerate(candidates):
                raise_if_cancelled(cancel)
                attempt_req = RenderRequest(**{**vars(req), "encoder": encoder})
                args = build_assembly_command(ffmpeg, attempt_req, segments, profile)
                if progress_cb:
                    progress_cb(40, f"Assembling with {encoder}…")
                rc, tail = _run(args, total_seconds=total, lo=40, hi=99,
                                label=f"Assembling with {encoder}", log=log_path)
                last_tail = tail or ""
                if rc == 0:
                    result, note = _verify(encoder, attempt, last_tail)
                    if result:
                        return result
                    last_tail += note
                _remove_partial(out)
                if attempt < len(candidates) - 1 and progress_cb:
                    progress_cb(40, f"{encoder} failed — falling back to {candidates[attempt + 1]}…")
        except CancelledError:
            _remove_partial(out)
            raise
        finally:
            _shutil.rmtree(seg_dir, ignore_errors=True)
    detail = " ".join((last_tail or "").split())[-600:]
    raise RenderError(
        "Export failed — FFmpeg could not finish the render. Your source "
        "video is untouched. Try the CPU encoder, a lower resolution, or "
        f"check the log at {log_path}. Technical detail: {detail}")
