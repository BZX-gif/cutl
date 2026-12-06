"""Executable discovery, app directories, and safe-path helpers.

CUTLY never runs shell commands with unsanitised input: every FFmpeg
invocation is an argv list built here / in ``render.py``.  Paths coming
from the user are validated before use (existence, traversal, and the
"never overwrite the source footage" rule).
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from .errors import FFmpegNotFoundError, InsufficientSpaceError, ValidationError

APP_NAME = "CUTLY"


# --------------------------------------------------------------------------
# FFmpeg / FFprobe discovery
# --------------------------------------------------------------------------
def _bundled_candidates(name: str):
    """Places a bundled binary may live next to the app / frozen exe."""
    dirs = []
    if getattr(sys, "frozen", False):
        dirs.append(Path(sys.executable).resolve().parent)
    # <repo>/cutly/paths.py -> repo root, and repo/bin, repo/ffmpeg/bin
    here = Path(__file__).resolve()
    dirs.append(here.parent.parent)
    dirs.append(here.parent.parent / "bin")
    dirs.append(here.parent.parent / "ffmpeg" / "bin")
    exe = name + (".exe" if os.name == "nt" else "")
    for d in dirs:
        yield d / exe


def find_binary(name: str):
    """Return the path to ``ffmpeg``/``ffprobe`` or ``None``.

    Search order: ``CUTLY_FFMPEG``/``CUTLY_FFPROBE`` env var, PATH,
    bundled locations, then the optional ``imageio-ffmpeg`` package
    (which ships a static FFmpeg) and ``static-ffmpeg`` cache.
    """
    env_key = f"CUTLY_{name.upper()}"
    env_val = os.environ.get(env_key)
    if env_val:
        p = Path(env_val)
        if p.is_file():
            return str(p)
        # Bogus env path: ignore it and keep searching (PATH/bundled), so a
        # stale CUTLY_FFMPEG can never masquerade as a working FFmpeg.
    found = shutil.which(name)
    if found:
        return found
    for cand in _bundled_candidates(name):
        if cand.is_file():
            return str(cand)
    if name == "ffmpeg":
        try:  # optional convenience dependency, never required
            import imageio_ffmpeg  # type: ignore

            exe = imageio_ffmpeg.get_ffmpeg_exe()
            if exe and Path(exe).is_file():
                return exe
        except Exception:
            pass
    return None


def find_ffmpeg():
    return find_binary("ffmpeg")


def find_ffprobe():
    return find_binary("ffprobe")


def require_ffmpeg():
    """Return ffmpeg path or raise a clear, actionable error."""
    exe = find_ffmpeg()
    if not exe:
        raise FFmpegNotFoundError(
            "FFmpeg was not found, and CUTLY needs it for all video work. "
            "Install FFmpeg (https://ffmpeg.org/download.html) and make sure "
            "`ffmpeg` is on your PATH, or set the CUTLY_FFMPEG environment "
            "variable to the ffmpeg executable. CUTLY never uploads your "
            "video anywhere — FFmpeg runs locally on your machine."
        )
    return exe


def ffmpeg_version(ffmpeg: str) -> str:
    import subprocess

    try:
        out = subprocess.run(
            [ffmpeg, "-hide_banner", "-version"],
            capture_output=True, text=True, timeout=15,
        )
        first = (out.stdout or out.stderr).splitlines()
        return first[0].strip() if first else "unknown version"
    except Exception:
        return "unknown version"


# --------------------------------------------------------------------------
# App directories (per-user, overridable with CUTLY_HOME)
# --------------------------------------------------------------------------
def app_home() -> Path:
    override = os.environ.get("CUTLY_HOME")
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / APP_NAME


def ensure_app_dirs(home: Path | None = None) -> dict:
    home = home or app_home()
    dirs = {
        "home": home,
        "projects_db": home / "projects.db",
        "settings": home / "settings.json",
        "recovery": home / "recovery.json",
        "temp": home / "temp",
        "thumbs": home / "thumbs",
    }
    dirs["temp"].mkdir(parents=True, exist_ok=True)
    dirs["thumbs"].mkdir(parents=True, exist_ok=True)
    return dirs


# --------------------------------------------------------------------------
# Disk space + safe paths
# --------------------------------------------------------------------------
def free_disk_space_mb(path) -> float:
    p = Path(path)
    # disk_usage needs an existing ancestor on some platforms
    while not p.exists() and str(p) not in ("", "."):
        p = p.parent
    usage = shutil.disk_usage(str(p) if str(p) else ".")
    return usage.free / (1024 * 1024)


def check_disk_space(path, needed_mb: float, *, what: str = "this export") -> float:
    free = free_disk_space_mb(path)
    if free < needed_mb:
        raise InsufficientSpaceError(
            f"Not enough free disk space for {what}: needs about "
            f"{needed_mb:.0f} MB but only {free:.0f} MB is free on that drive. "
            "Free up space or choose a different output folder."
        )
    return free


def resolve_within(base, target) -> Path:
    """Resolve ``target`` and guarantee it stays inside ``base``."""
    base_r = Path(base).resolve()
    target_r = Path(target).resolve()
    if target_r != base_r and base_r not in target_r.parents:
        raise ValidationError(
            f"Refusing to use '{target}': it is outside the allowed folder "
            f"'{base}'. This protects your files from accidental path errors."
        )
    return target_r


def validate_new_output_path(source_path, output_path) -> Path:
    """Validate an export destination *before* any rendering starts.

    Rules: parent folder must exist (or be creatable by the caller),
    extension must be .mp4, and the output must never be the source
    file itself — CUTLY preserves original footage.
    """
    out = Path(output_path)
    if out.suffix.lower() != ".mp4":
        raise ValidationError(
            f"Output file must end in .mp4 (got '{output_path}'). "
            "CUTLY exports MP4/H.264 for maximum compatibility."
        )
    src = Path(source_path).resolve()
    try:
        out_r = out.resolve()
    except Exception as exc:  # pragma: no cover - exotic path errors
        raise ValidationError(f"Output path '{output_path}' is not usable: {exc}")
    if out_r == src:
        raise ValidationError(
            "The output file is the same as your source video. CUTLY never "
            "overwrites your original footage — choose a different output name."
        )
    if not out.parent.exists():
        raise ValidationError(
            f"Output folder '{out.parent}' does not exist. "
            "Create it first or pick an existing folder."
        )
    return out


def is_same_file(a, b) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except Exception:
        return False
