# CUTLY troubleshooting

Start with the built-in checker — it reports FFmpeg discovery and app folders:

```bash
python -m cutly doctor
python -m cutly hardware                    # detected profile
python -m cutly hardware --test-encoders    # really test NVENC/AMF/Quick Sync
```

## "FFmpeg not found"

CUTLY needs FFmpeg for all media work (it runs locally as a subprocess; your
video is never uploaded). Fixes, in order CUTLY searches:

1. `CUTLY_FFMPEG` environment variable pointing at the `ffmpeg` executable.
2. `ffmpeg` on your `PATH` — Windows: `winget install Gyan.FFmpeg`; macOS:
   `brew install ffmpeg`; Linux: `sudo apt install ffmpeg`. After installing,
   open a **new** terminal so PATH updates apply.
3. `ffmpeg(.exe)` next to the CUTLY executable/app, or in `./ffmpeg/bin/`.
4. Optional: `pip install imageio-ffmpeg` (bundles a static FFmpeg binary).

## FFprobe not found — is that OK?

Yes. CUTLY prefers FFprobe for metadata, but if only FFmpeg is present it
parses `ffmpeg -i` output instead (duration, streams, FPS, codecs). Installing
FFprobe too (it ships with FFmpeg) gives slightly richer metadata (rotation
side-data, exact bitrates).

## Analysis/rendering is slow on a long video

Clips are cut with FFmpeg `trim` filters for frame accuracy. A clip near the
end of a 2-hour file therefore costs decode-and-discard time. Tips:

- Stay on the automatic profile for your RAM (Settings → Profile).
- Use lower output resolution / **Fastest** quality for drafts.
- GPU encoding helps only if the encoder passes CUTLY's test encode
  (`hardware --test-encoders`); otherwise CPU encoding is used.
- Multi-clip exports render clip segments sequentially to disk first — check
  free disk space (CUTLY pre-checks and refuses with a clear message).

## "Hardware encoder failed — fell back to CPU"

Normal and safe: CUTLY only *prefers* a hardware encoder after a successful
test encode, and any render failure retries with `libx264` (CPU). The export
summary tells you which encoder was actually used. If your GPU encoder is
genuinely broken (driver issues), choose **CPU only** in Export settings.

## Title/outro text fails to render

Text overlays use FFmpeg's `drawtext`, which needs a font from your system.
Minimal/headless systems without fonts can fail the export. Workaround:
clear the Title/Outro fields, or install a font package (e.g. `fonts-dejavu`
on Linux). The error message includes the FFmpeg log path.

## Captions don't burn in

Burn-in uses FFmpeg's `subtitles` filter (libass). Check your build supports
it: `ffmpeg -hide_banner -filters | findstr subtitles` (Windows) /
`... | grep subtitles` (macOS/Linux). If absent, use a full GPL build of
FFmpeg (e.g. Gyan essentials/gpl builds include libass). Captions must be a
valid `.srt`; edit them with Workspace → *Edit captions* before exporting.

## Preview shows a thumbnail instead of video

Live playback needs QtMultimedia plus system media/GL libraries (commonly
missing in minimal Linux containers). Editing, analysis and export are
unaffected — the workspace shows the extracted thumbnail and exact clip times.

## "Not enough free disk space"

Exports need roughly the output size plus headroom (CUTLY estimates and
checks before starting). Free space, pick another output folder (Settings →
Default export folder), or export at 720p. Multi-clip edits also use
temporary segment files — same disk.

## Import errors: corrupt / unsupported file

CUTLY validates extension, non-zero size, and that FFmpeg finds a real video
stream with positive duration. Re-export the file as MP4 (H.264 + AAC) from
your recorder/editor if it fails; audio-only files and images can't be
auto-edited. The original file is never modified — CUTLY refuses to export
over the source path.

## Wrong profile selected / app feels heavy

Settings → Hardware profile: leave **Automatic** unless your machine is
unusual. Lower profiles cap threads, use proxy-resolution analysis, keep one
job at a time, and disable speech recognition. You can also set a CPU thread
limit there.

## Still stuck?

1. Run `python -m cutly doctor` and note the FFmpeg path/version.
2. Note the exact error text (CUTLY errors are written to be actionable) and,
   for render failures, the log path printed in the message.
3. Check `python -m cutly hardware --test-encoders` output if encoding is involved.
