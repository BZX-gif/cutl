"""Command-line front-end — the same engine as the desktop UI.

Examples:
  python -m cutly doctor
  python -m cutly hardware
  python -m cutly inspect video.mp4
  python -m cutly auto-edit video.mp4 --style gaming_highlights -o out.mp4
  python -m cutly render project.cutly.json -o out.mp4
Exit code is non-zero on any failure, with the user-facing error printed.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
from pathlib import Path

from . import __version__
from .analysis import run_analysis
from .errors import CutlyError
from .hardware import detect_hardware, recommended_threads, select_profile
from .media import format_duration, inspect_media
from .paths import ensure_app_dirs, find_ffmpeg, find_ffprobe, require_ffmpeg
from .project import OutputSettings, Project, load_project, resolution_for, save_project
from .render import RenderRequest, render
from .scoring import STYLES, get_style
from .settings import load_settings


def _progress(stage: str, pct: int, msg: str):
    print(f"[{stage}] {pct:3d}% {msg}", file=sys.stderr, flush=True)


def _render_progress(pct: int, msg: str):
    print(f"[render] {pct:3d}% {msg}", file=sys.stderr, flush=True)


def _resolve_profile(args, ffmpeg):
    settings = load_settings()
    hw = detect_hardware(ffmpeg_path=ffmpeg, disk_path=".",
                         test_encoders=bool(getattr(args, "test_encoders", False)))
    override = getattr(args, "profile", None)
    if override is None:
        override = settings.profile_override
    profile = select_profile(hw, override)
    return hw, profile, settings


def cmd_doctor(args) -> int:
    ffmpeg = find_ffmpeg()
    ffprobe = find_ffprobe()
    print(f"CUTLY {__version__}")
    print(f"FFmpeg:  {ffmpeg or 'NOT FOUND'}")
    print(f"FFprobe: {ffprobe or 'not found (FFmpeg fallback will be used)'}")
    dirs = ensure_app_dirs()
    print(f"App data: {dirs['home']}")
    if not ffmpeg:
        print("\nFFmpeg is required. Install it from https://ffmpeg.org/download.html "
              "and ensure `ffmpeg` is on PATH, or set CUTLY_FFMPEG.")
        return 2
    from .paths import ffmpeg_version
    print(f"Version: {ffmpeg_version(ffmpeg)}")
    return 0


def cmd_hardware(args) -> int:
    ffmpeg = find_ffmpeg()
    hw, profile, _ = _resolve_profile(args, ffmpeg)
    for line in hw.summary_lines():
        print(line)
    print(f"\nSelected profile: {profile.id} — {profile.name}")
    print(f"  {profile.description}")
    print(f"  FFmpeg threads (safe budget): {recommended_threads(profile, hw)}")
    print(f"  Analysis: {profile.analysis_width}px @ {profile.analysis_fps:g} fps, "
          f"audio chunks {profile.audio_chunk_seconds:g}s")
    print(f"  Max export height (default): {profile.max_export_height}p · "
          f"HW encode preferred: {'yes' if profile.prefer_hw_encode else 'no'} · "
          f"Local speech allowed: {'yes' if profile.allow_speech else 'no (use manual captions)'}")
    return 0


def cmd_inspect(args) -> int:
    ffmpeg = require_ffmpeg()
    info = inspect_media(args.file, ffmpeg=ffmpeg)
    print(f"File:        {info.path}")
    print(f"Duration:    {format_duration(info.duration)} ({info.duration:.2f}s)")
    print(f"Resolution:  {info.display_width}x{info.display_height}"
          + (" (rotated)" if info.rotation else "") + f"  [stored {info.width}x{info.height}]")
    print(f"FPS:         {info.fps:g}")
    print(f"Video codec: {info.video_codec or 'unknown'}")
    print(f"Audio:       {info.audio_codec if info.has_audio else 'none'}")
    print(f"Size:        {info.file_size_mb:.1f} MB")
    print(f"Bitrate:     {(info.bitrate_bps or 0)//1000} kbps" if info.bitrate_bps else "Bitrate:     unknown")
    print(f"Probed with: {info.probe_source}")
    return 0


def _encoder_candidates(pref: str, hw, profile):
    if pref == "cpu":
        return ["libx264"]
    working = hw.working_hw_encoders() if hw else []
    # order: nvenc, qsv, amf preference is arbitrary; keep stable order
    ordered = [e for e in ("h264_nvenc", "h264_qsv", "h264_amf") if e in working]
    if pref == "hw":
        return ordered + ["libx264"]
    # auto: only prefer HW when profile allows and encoder was test-verified
    if profile.prefer_hw_encode and ordered:
        return ordered + ["libx264"]
    return ["libx264"]


def _do_auto_edit(args, project_dict_mode=False) -> int:
    ffmpeg = require_ffmpeg()
    hw, profile, settings = _resolve_profile(args, ffmpeg)
    threads = recommended_threads(profile, hw, settings.thread_limit or None)
    info = inspect_media(args.file, ffmpeg=ffmpeg)
    print(f"Source: {Path(args.file).name} · {format_duration(info.duration)} · "
          f"{info.display_width}x{info.display_height} · profile {profile.id} ({profile.name})",
          file=sys.stderr)
    style = get_style(args.style)
    cancel = threading.Event()
    result = run_analysis(ffmpeg, info, profile, args.style,
                          progress_cb=_progress, cancel=cancel,
                          user_marks=args.mark or [])
    clips = result["clips"]
    aspect = args.aspect or style.aspect
    w, h = resolution_for(aspect, profile.max_export_height, info)
    if args.resolution == "720p":
        w, h = resolution_for(aspect, 720, info)
    elif args.resolution == "1080p":
        if 1080 > profile.max_export_height and args.resolution == "1080p" and not args.profile:
            print(f"Note: profile {profile.id} caps default height at "
                  f"{profile.max_export_height}p; using 1080p because you asked explicitly.",
                  file=sys.stderr)
        w, h = resolution_for(aspect, 1080, info)
    output = OutputSettings(width=w, height=h, fps=args.fps or settings.default_fps,
                            quality=args.quality, aspect_mode=args.fit,
                            encoder=args.encoder)
    proj = Project(
        name=f"{Path(args.file).stem} — {style.name}",
        source_path=str(Path(args.file).resolve()), media=info,
        style_id=args.style, clips=clips,
        music_path=str(Path(args.music).resolve()) if args.music else "",
        music_volume=args.music_volume, original_volume=args.original_volume,
        title_text=args.title or "", outro_text=args.outro or "",
        output=output, profile_id=profile.id,
        analysis={"scene_cuts": result["scene_cuts"], "buckets": result["buckets"]},
    )
    print("\nSelected clips:", file=sys.stderr)
    for i, c in enumerate(clips, 1):
        print(f"  {i}. {format_duration(c.start)}–{format_duration(c.end)} "
              f"({c.duration:.1f}s, score {c.score:.2f}) — {'; '.join(c.reasons)}",
              file=sys.stderr)
    if args.project_out:
        save_project(proj, args.project_out)
        print(f"Project saved: {args.project_out}", file=sys.stderr)
    if args.dry_run:
        print(json.dumps({"clips": [c.to_dict() for c in clips],
                          "scene_cuts": result["scene_cuts"]}, indent=2))
        return 0
    out_path = args.output
    if not out_path:
        print("No --output given; use --dry-run or -o out.mp4. Project saved if requested.",
              file=sys.stderr)
        return 0
    req = RenderRequest(
        source=proj.source_path, clips=proj.enabled_clips(), output_path=str(Path(out_path).resolve()),
        width=output.width, height=output.height, fps=output.fps,
        quality=output.quality, aspect_mode=output.aspect_mode,
        music_path=proj.music_path, music_volume=proj.music_volume,
        original_volume=proj.original_volume, title_text=proj.title_text,
        outro_text=proj.outro_text,
        transition_seconds=(proj.transition_override if proj.transition_override >= 0
                            else style.transition_seconds),
        captions_srt=proj.captions_srt, has_audio=info.has_audio, threads=threads)
    candidates = _encoder_candidates(output.encoder, hw, profile)
    res = render(ffmpeg, req, profile, encoder_candidates=candidates,
                 progress_cb=_render_progress, cancel=cancel)
    proj.last_export_path = res.output_path
    if args.project_out:
        save_project(proj, args.project_out)
    print(f"\nDone: {res.output_path} ({res.size_bytes/(1024*1024):.1f} MB, "
          f"{format_duration(res.duration)}, encoder {res.encoder_used}"
          + (" (fell back from hardware)" if res.fell_back else "") + ")")
    return 0


def cmd_render(args) -> int:
    ffmpeg = require_ffmpeg()
    proj = load_project(args.project)
    proj.validate_for_render()
    hw, profile, settings = _resolve_profile(args, ffmpeg)
    style = get_style(proj.style_id)
    threads = recommended_threads(profile, hw, settings.thread_limit or None)
    out_path = args.output or proj.last_export_path or str(
        Path(proj.source_path).with_name(Path(proj.source_path).stem + " CUTLY edit.mp4"))
    req = RenderRequest(
        source=proj.source_path, clips=proj.enabled_clips(),
        output_path=str(Path(out_path).resolve()),
        width=proj.output.width, height=proj.output.height, fps=proj.output.fps,
        quality=proj.output.quality, aspect_mode=proj.output.aspect_mode,
        music_path=proj.music_path, music_volume=proj.music_volume,
        original_volume=proj.original_volume, title_text=proj.title_text,
        outro_text=proj.outro_text,
        transition_seconds=(proj.transition_override if proj.transition_override >= 0
                            else style.transition_seconds),
        captions_srt=proj.captions_srt,
        has_audio=proj.media.has_audio if proj.media else True, threads=threads)
    candidates = _encoder_candidates(proj.output.encoder, hw, profile)
    res = render(ffmpeg, req, profile, encoder_candidates=candidates,
                 progress_cb=_render_progress, cancel=threading.Event())
    proj.last_export_path = res.output_path
    save_project(proj, args.project)
    print(f"Done: {res.output_path} ({res.size_bytes/(1024*1024):.1f} MB, "
          f"{format_duration(res.duration)}, encoder {res.encoder_used})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cutly", description="CUTLY — local-first automatic video editor")
    p.add_argument("--version", action="version", version=f"CUTLY {__version__}")
    sub = p.add_subparsers(dest="command")

    sub.add_parser("doctor", help="Check FFmpeg and app folders")
    hw_p = sub.add_parser("hardware", help="Show detected hardware + selected profile")
    hw_p.add_argument("--profile", type=int, choices=[1, 2, 3, 4], default=None,
                      help="Preview a specific profile (1-4)")
    hw_p.add_argument("--test-encoders", action="store_true",
                      help="Actually test NVENC/AMF/QSV with a tiny encode")

    insp = sub.add_parser("inspect", help="Show media metadata for a video file")
    insp.add_argument("file")

    ae = sub.add_parser("auto-edit", help="Analyse a video and render an automatic edit")
    ae.add_argument("file")
    ae.add_argument("-o", "--output", default="", help="Output .mp4 path")
    ae.add_argument("--style", default="gaming_highlights", choices=sorted(STYLES.keys()))
    ae.add_argument("--resolution", default="720p", choices=["720p", "1080p"],
                    help="Output height cap (default 720p)")
    ae.add_argument("--aspect", default="", choices=["", "16:9", "9:16", "source"])
    ae.add_argument("--fps", type=int, default=0)
    ae.add_argument("--quality", default="balanced", choices=["high", "balanced", "fast"])
    ae.add_argument("--fit", default="crop", choices=["crop", "pad"],
                    help="crop = fill frame (centre crop); pad = fit with bars")
    ae.add_argument("--encoder", default="auto", choices=["auto", "cpu", "hw"])
    ae.add_argument("--music", default="", help="Background music file (local)")
    ae.add_argument("--music-volume", type=float, default=0.25)
    ae.add_argument("--original-volume", type=float, default=1.0)
    ae.add_argument("--title", default="")
    ae.add_argument("--outro", default="")
    ae.add_argument("--mark", action="append", type=float, default=None,
                    help="User-marked highlight timestamp in seconds (repeatable)")
    ae.add_argument("--profile", type=int, choices=[1, 2, 3, 4], default=None)
    ae.add_argument("--test-encoders", action="store_true")
    ae.add_argument("--project-out", default="", help="Save the .cutly.json project here")
    ae.add_argument("--dry-run", action="store_true",
                    help="Analyse + print clips JSON without rendering")
    ae.set_defaults(func=cmd_auto_edit)

    r = sub.add_parser("render", help="Render a saved CUTLY project")
    r.add_argument("project")
    r.add_argument("-o", "--output", default="")
    r.add_argument("--profile", type=int, choices=[1, 2, 3, 4], default=None)
    r.add_argument("--test-encoders", action="store_true")
    r.set_defaults(func=cmd_render)
    return p


def cmd_auto_edit(args) -> int:
    return _do_auto_edit(args)


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    if args.command == "doctor":
        return cmd_doctor(args)
    if args.command == "hardware":
        return cmd_hardware(args)
    if args.command == "inspect":
        try:
            return cmd_inspect(args)
        except CutlyError as exc:
            print(f"Error: {exc.user_message}", file=sys.stderr)
            return 1
    try:
        return args.func(args)
    except CutlyError as exc:
        print(f"Error: {exc.user_message}", file=sys.stderr)
        if exc.detail:
            print(f"Details: {exc.detail}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
