# CUTLY — local-first automatic video editor

**Free. Offline. No account, no API key, no watermark, no uploads.**
Import a raw video → pick an editing style → press **Auto-Edit** → review the
suggested clips → export a finished MP4. All processing runs on *your* computer
via FFmpeg; your footage never leaves the machine.

CUTLY is built to run well on modest hardware (4 GB RAM dual-core laptops) and
to scale up sensibly on stronger machines through automatic hardware profiles.

---

## What genuinely works in v0.1.0

- **Hardware detection + 4 adaptive profiles** (Ultra Low-End → High Performance):
  CPU/RAM/GPU/disk probing, conservative FFmpeg thread budgets, proxy-resolution
  analysis. GPU encoders (NVENC / AMF / Quick Sync) are *test-encoded* before
  use and always fall back to CPU (`libx264`) with the fallback reported.
- **Import & inspection** via FFprobe (with an FFmpeg-output fallback when
  FFprobe is absent): duration, resolution (incl. rotation/vertical), FPS,
  codecs, audio presence — with clear errors for corrupt/unsupported files.
- **Automatic analysis**: streaming scene-cut detection (`scdet`, fallback
  `select+showinfo`) at proxy resolution + chunked audio loudness/silence
  analysis. Nothing is decoded into Python memory.
- **Deterministic scoring engine**: scene intensity + audio activity + duration
  fit, with repetition/inactivity penalties and user-mark boosts. Every clip
  carries a human-readable reason. Six styles: Gaming Highlights, Cinematic
  Montage, Clean Gameplay, Short-Form Vertical (9:16), Full-Length YouTube,
  Custom.
- **Workspace review**: remove/restore clips, reorder, trim start/end, add
  manual clips, background music (+ volume), original-audio volume, title/outro
  text overlays, aspect ratio + crop/pad fit, transitions (hard cuts or
  crossfade), editable SRT captions (burned in on export).
- **Rendering**: safe argv-only FFmpeg subprocesses, real progress from
  FFmpeg stats, cancellation (partial files deleted), disk-space pre-checks,
  output re-probed before success is reported. MP4/H.264 + AAC, `+faststart`.
  Multi-clip edits render via per-clip segment files (sequential, disk-based),
  which avoids a known FFmpeg `xfade` deadlock and keeps memory bounded.
- **Projects**: editable `.cutly.json` files + a SQLite index for recents,
  autosave crash recovery, settings persistence. Originals are never overwritten.
- **Optional local speech recognition**: manual SRT captions always work;
  Whisper is used only if *you* installed a local engine/model (never
  auto-downloaded, disabled by default on low-end profiles).
- **CLI parity**: the full engine is usable headless (`doctor`, `hardware`,
  `inspect`, `auto-edit`, `render`) — the GUI and CLI share one codebase.

### Honest limitations

- CUTLY detects **scene changes and audio activity**. It does **not** recognise
  kills/headshots/goals or any game event — loud audio is treated as a hint to
  review, never as proof of a highlight. Game-specific detectors are future
  optional modules.
- Clips are cut with FFmpeg `trim` filters (sample-accurate, but a clip near
  the end of a very long file costs decode-and-discard time). See
  [TROUBLESHOOTING.md](TROUBLESHOOTING.md).
- Live video preview needs QtMultimedia + system media libraries; without them
  the GUI shows a thumbnail instead (editing/export unaffected).
- Windows `.exe` packaging is scripted but was **not** built/tested on Windows
  from the Linux environment this release was developed in — see Packaging.

---

## Requirements

| Component | Needed for | Notes |
|---|---|---|
| Python 3.11+ | everything | Engine itself is stdlib-only |
| FFmpeg | all media work | `ffmpeg` on PATH, or `CUTLY_FFMPEG` env var, or bundled next to the app |
| FFprobe | best metadata | Optional — CUTLY falls back to parsing `ffmpeg -i` |
| PySide6 | desktop GUI only | `pip install PySide6` (CLI works without it) |
| GPU | nothing | CPU encoding always available; HW encode is a tested bonus |

## Install & launch

### Option A — launcher scripts (recommended)

```bash
# macOS / Linux
./run.sh                  # creates .venv, installs PySide6, launches GUI
./run.sh --cli doctor     # …or the CLI
```
```bat
:: Windows
run.bat
run.bat --cli doctor
```

### Option B — manual

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt   # PySide6 for the GUI
.venv/bin/python -m cutly                   # GUI
.venv/bin/python -m cutly --cli --help      # CLI
```

### FFmpeg

CUTLY shells out to a local FFmpeg (separate program, see Licenses).
Install one and ensure `ffmpeg` is on your PATH:

- **Windows:** `winget install Gyan.FFmpeg` (or download from ffmpeg.org and add `bin` to PATH)
- **macOS:** `brew install ffmpeg`
- **Linux:** `sudo apt install ffmpeg` (or your distro equivalent)

Alternatives CUTLY also finds, in order: `$CUTLY_FFMPEG`, PATH, `ffmpeg.exe`
next to the CUTLY executable, `./ffmpeg/bin/ffmpeg(.exe)`, and — if you
`pip install imageio-ffmpeg` — its bundled static binary. Verify with:

```bash
python -m cutly doctor
python -m cutly hardware            # add --test-encoders to probe NVENC/AMF/QSV for real
```

## CLI quickstart

```bash
python -m cutly inspect gameplay.mp4
python -m cutly auto-edit gameplay.mp4 --style gaming_highlights \
    --resolution 720p --music music.mp3 --music-volume 0.25 \
    --title "My Highlights" -o "highlights.mp4" --project-out highlights.cutly.json

python -m cutly auto-edit gameplay.mp4 --style vertical_short --dry-run   # print chosen clips only
python -m cutly render highlights.cutly.json -o final.mp4                # re-render a saved project
```

Styles: `gaming_highlights`, `cinematic`, `clean_gameplay`, `vertical_short`,
`youtube_full`, `custom`. Run `python -m cutly --cli --help` for all flags.

## Hardware profiles

Detection (OS, CPU model/cores/threads, total+available RAM, GPU where
detectable, free disk, FFmpeg encoder list) feeds one of four profiles.
Selection uses available RAM bands (≈4 GB→1, 8 GB→2, 16 GB→3, 32 GB+→4;
unknown RAM→conservative Profile 2). Users can override in Settings.

| | P1 Ultra Low-End (~4 GB) | P2 Low-End (~8 GB) | P3 Standard (~16 GB) | P4 High Perf. (32 GB+) |
|---|---|---|---|---|
| Analysis | 320px @ 2fps | 480px @ 4fps | 640px @ 6fps | 854px @ 10fps |
| FFmpeg threads | ≤2 | ≤4 | ≤8 | ≤16 |
| Jobs | 1 (sequential) | 1 | 1 | 1 |
| Default export cap | 720p | 1080p | 1080p | 2160p |
| HW encode pref. | CPU | CPU | if test-verified | if test-verified |
| Local speech | off (manual captions) | off | optional | optional |

Rendering is **always one job at a time** on every profile. A GPU alone never
causes overload: encoders must pass a real test encode, threads are capped by
both profile and logical CPUs (leaving headroom for the OS/UI), and every
failure falls back to CPU with a visible notice.

## How auto-edit decides (no magic, no fake AI)

1. **Scene cuts** — FFmpeg `scdet` at proxy resolution (score = % of blocks changed).
2. **Audio activity** — per-chunk `volumedetect` loudness + `silencedetect`
   ranges, mapped to a 0–1 activity score.
3. **Scoring** — weighted scene/audio/duration-fit per candidate segment,
   minus inactivity and repetition penalties, plus a user-mark boost.
   Each kept clip lists its reasons (e.g. *"scene change detected nearby;
   high audio activity"*). Styles tune weights, target length, padding,
   aspect and transitions.
4. **You review everything** in the Workspace before export. Nothing renders
   until you press Export.

## Projects & privacy

- A project is a human-readable `*.cutly.json` (source path, cached metadata,
  clips with scores/reasons, music/caption paths, output settings). Recents
  and the last-export pointer live in a small SQLite DB in the app-data folder
  (`%LOCALAPPDATA%\CUTLY`, `~/Library/Application Support/CUTLY`, or
  `$XDG_DATA_HOME/CUTLY`); no media binaries are ever stored there.
- An autosave (`recovery.json`) lets CUTLY offer crash recovery on next launch.
- **Privacy:** no accounts, no API keys, no analytics/telemetry, no uploads.
  Footage, audio, thumbnails and projects stay on your disk. Optional Whisper
  transcription uses a locally installed model only. The app's Settings page
  repeats this in full.

## Testing

```bash
python -m unittest discover -s tests -v        # 42 tests, stdlib only
python scripts/generate_samples.py samples_out # synthetic demo videos (lavfi, no footage needed)
```

Tests cover profile selection, scoring, project round-trips, FFmpeg command
generation/escaping, path safety, missing-dependency errors, scene/audio
analysis on generated samples, verified renders (single/multi-clip xfade,
vertical, no-audio+music), encoder CPU fallback, cancellation, source-file
immutability — plus an offscreen GUI smoke test (skipped automatically when
Qt system libraries are unavailable).

## Packaging (Windows executable)

Requires Windows + Python 3.11+ (PyInstaller cannot cross-compile):

```bat
build_windows.bat
:: manual equivalent:
py -m pip install pyinstaller PySide6
py -m PyInstaller --windowed --name CUTLY --collect-submodules cutly ^
    --hidden-import PySide6.QtMultimedia --hidden-import PySide6.QtMultimediaWidgets ^
    cutly_launcher.py
dist\CUTLY\CUTLY.exe --cli doctor
```

FFmpeg is intentionally **not** bundled by the script (small download, clean
licensing): copy `ffmpeg.exe`/`ffprobe.exe` next to `CUTLY.exe`, put FFmpeg on
PATH, or set `CUTLY_FFMPEG`. (This script was authored, not executed, during
Linux development — please report Windows build issues.)

## Architecture

```
cutly/
  hardware.py   detection + 4 profiles + thread budgets + encoder testing
  paths.py      ffmpeg/ffprobe discovery, app dirs, disk + path safety
  media.py      ffprobe inspect (+ ffmpeg fallback), thumbnails
  analysis.py   streaming scene detection + chunked audio analysis
  scoring.py    styles, candidates, deterministic scoring, clip model
  project.py    .cutly.json model, SQLite recents index, crash recovery
  render.py     pure FFmpeg argv builders (direct + segment/assembly), runner
  speech.py     manual SRT captions + optional local Whisper provider
  settings.py   persisted user settings
  cli.py        headless front-end (same engine)
  ui/           PySide6 desktop app (workers keep UI responsive)
tests/          unittest suite (synthetic lavfi samples, no footage needed)
scripts/        sample-video generator
```

Design rules throughout: argv lists only (never a shell string), user text
escaped for FFmpeg's filter parser, bounded memory (streaming/disk-based),
one render job at a time, cancellation everywhere, and success only after
the output file is re-probed.

## Deployment: desktop app vs website

CUTLY ships as two separate products — don't deploy the desktop app to Vercel:

- **CUTLY Desktop** (this repo's `cutly/` package) is a PySide6 GUI + FFmpeg
  application. It runs on the user's own machine and is distributed as a
  Windows executable through **GitHub Releases** (see *Packaging* above).
  Vercel cannot host it: there is no HTTP server, and Vercel's
  `PYTHON_ENTRYPOINT_NOT_FOUND` simply means it mistook this Python desktop
  project for a Python web app.
- **CUTLY Website** (`website/`) is a plain static HTML/CSS site with download
  links to GitHub Releases. Deploy it on Vercel with Framework = **None/Other**
  — either keep the Root Directory at the repo root (the root `vercel.json`
  serves `website/` statically) or set Root Directory to `website`. See
  [`website/README.md`](website/README.md).

## Troubleshooting

See [TROUBLESHOOTING.md](TROUBLESHOOTING.md). Quick check first:
`python -m cutly doctor`.

## Licenses

- CUTLY itself: MIT (see [LICENSE](LICENSE)).
- FFmpeg: separate GPL/LGPL program invoked as a subprocess — CUTLY does not
  link its libraries. Use a build appropriate for your distribution
  (e.g. LGPL essentials builds) and see https://ffmpeg.org/legal.html.
- PySide6/Qt: LGPLv3 (dynamically linked). Optional `imageio-ffmpeg`
  redistributes static FFmpeg builds under their terms.
