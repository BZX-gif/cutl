#!/usr/bin/env python3
"""Generate small synthetic sample videos with FFmpeg lavfi sources.

No copyrighted footage needed: colour/test patterns + sine tones.
Samples cover: scene changes + silence pauses (with audio), no-audio,
and vertical 9:16.  Usage:

    python scripts/generate_samples.py [output_dir]
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cutly.paths import require_ffmpeg  # noqa: E402


def run(ffmpeg, args, out: Path):
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"] + args + [str(out)]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if res.returncode != 0:
        raise SystemExit(f"Failed to create {out.name}:\n{res.stderr[-800:]}")
    print(f"created {out} ({out.stat().st_size/1024:.0f} KiB)")


def main(out_dir: str = "samples_out"):
    ffmpeg = require_ffmpeg()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / "_parts"
    tmp.mkdir(exist_ok=True)

    # --- with-audio: 3 visual scenes, loud / silent / loud sections ---
    parts = []
    specs = [
        # (color, seconds, tone_hz or None for silence)
        ("red", 3, 440),
        ("blue", 3, None),        # long silent pause
        ("green", 4, 880),
    ]
    for i, (color, secs, hz) in enumerate(specs):
        p = tmp / f"part{i}.mp4"
        tone = (f"sine=frequency={hz}:duration={secs}" if hz
                else f"anullsrc=channel_layout=stereo:sample_rate=44100:d={secs}")
        run(ffmpeg, [
            "-f", "lavfi", "-i", f"color=c={color}:s=640x360:r=30:d={secs}",
            "-f", "lavfi", "-i", tone,
            "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "veryfast",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
        ], p)
        parts.append(p)
    concat_list = tmp / "concat.txt"
    concat_list.write_text("".join(f"file '{p.resolve()}'\n" for p in parts), encoding="utf-8")
    run(ffmpeg, ["-f", "concat", "-safe", "0", "-i", str(concat_list),
                 "-c", "copy"], out / "with_audio_scenes.mp4")

    # --- no-audio sample ---
    run(ffmpeg, [
        "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=4",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
    ], out / "no_audio.mp4")

    # --- vertical 9:16 sample with audio ---
    run(ffmpeg, [
        "-f", "lavfi", "-i", "color=c=purple:s=270x480:r=30:d=4",
        "-f", "lavfi", "-i", "sine=frequency=660:duration=4",
        "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "veryfast",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
    ], out / "vertical.mp4")

    # --- tiny music file (sine melody-ish) for background-music tests ---
    run(ffmpeg, [
        "-f", "lavfi", "-i", "sine=frequency=330:duration=20",
        "-c:a", "aac",
    ], out / "music_tone.aac")

    print(f"\nSamples ready in {out}/  (parts in {tmp}/ can be deleted)")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "samples_out")
