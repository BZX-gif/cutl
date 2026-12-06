"""Optional local speech recognition + editable captions.

Basic editing NEVER requires speech processing.  Providers:

* ``ManualCaptionsProvider`` — reads/writes editable ``.srt`` files.
* ``WhisperLocalProvider`` — uses a locally installed ``whisper``
  executable or ``faster-whisper`` package *if present*.  It never
  downloads models automatically and explains the resource cost
  (hundreds of MB – GBs) before anything is installed.  Disabled by
  default on low-end profiles.

Captions produced here are plain SRT files the user can edit before
export (see ``write_srt`` / the workspace caption editor).
"""
from __future__ import annotations

import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

from .errors import SpeechUnavailableError, ValidationError
from .ffutil import raise_if_cancelled

_SRT_TIME_RE = re.compile(r"(\d+):(\d{2}):(\d{2}),(\d{3})")


@dataclass
class CaptionSegment:
    start: float
    end: float
    text: str

    def to_dict(self):
        return {"start": self.start, "end": self.end, "text": self.text}


def _srt_ts(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int(round((seconds - int(seconds)) * 1000))
    if ms == 1000:
        s += 1
        ms = 0
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _parse_srt_ts(text: str) -> float:
    m = _SRT_TIME_RE.search(text or "")
    if not m:
        raise ValidationError(f"Invalid caption timestamp: {text!r}")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4)) / 1000.0


def parse_srt(text: str) -> list:
    """Parse SRT content into CaptionSegments (tolerant of blank lines)."""
    blocks = re.split(r"\n\s*\n", text.strip()) if text.strip() else []
    segments = []
    for block in blocks:
        lines = [l for l in block.splitlines() if l.strip() != ""]
        if not lines:
            continue
        # drop numeric index line if present
        if lines[0].strip().isdigit():
            lines = lines[1:]
        if not lines or "-->" not in lines[0]:
            continue
        start_s, _, end_s = lines[0].partition("-->")
        try:
            start = _parse_srt_ts(start_s.strip())
            end = _parse_srt_ts(end_s.strip())
        except ValidationError:
            continue
        segments.append(CaptionSegment(start=start, end=end,
                                       text=" ".join(lines[1:]).strip()))
    return segments


def write_srt(segments, path) -> str:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    out = []
    for i, seg in enumerate(segments, 1):
        text = " ".join(str(seg.text or "").split())
        if not text:
            continue
        out.append(f"{i}\n{_srt_ts(seg.start)} --> {_srt_ts(seg.end)}\n{text}\n")
    p.write_text("\n".join(out), encoding="utf-8")
    return str(p)


class ManualCaptionsProvider:
    """Editable manual captions — always available, zero resources."""

    name = "manual"

    def load_srt(self, path) -> list:
        p = Path(path)
        if not p.is_file():
            raise ValidationError(f"Caption file not found: '{path}'.")
        return parse_srt(p.read_text(encoding="utf-8", errors="replace"))

    def save_srt(self, segments, path) -> str:
        return write_srt(segments, path)

    def transcribe(self, media_path, *, cancel: threading.Event | None = None):
        raise SpeechUnavailableError(
            "Manual captions don't transcribe audio. Type or paste captions "
            "in the caption editor, or import an .srt file — no model or "
            "internet needed.")


class WhisperLocalProvider:
    """Optional local Whisper via an installed CLI/package.  Never
    auto-downloads anything."""

    name = "whisper-local"
    RESOURCE_NOTE = (
        "Local speech recognition needs an installed Whisper engine plus a "
        "model file (roughly 75 MB for tiny.en up to ~3 GB for large models, "
        "plus RAM while running). CUTLY will never download these "
        "automatically. Install e.g. `pip install faster-whisper` or the "
        "`whisper` CLI yourself, place a model locally, then retry — or "
        "just use manual captions, which work on any machine.")

    def available(self) -> tuple:
        if shutil.which("whisper"):
            return True, f"whisper CLI at {shutil.which('whisper')}"
        try:
            import faster_whisper  # noqa: F401  (optional dependency)
            return True, "faster-whisper package installed"
        except Exception:
            return False, ""

    def transcribe(self, media_path, *, model: str = "tiny.en",
                   cancel: threading.Event | None = None) -> list:
        raise_if_cancelled(cancel)
        ok, where = self.available()
        if not ok:
            raise SpeechUnavailableError(
                "Local speech recognition is not installed on this machine. "
                + self.RESOURCE_NOTE)
        # faster-whisper path (in-process, local model only if cached)
        try:
            from faster_whisper import WhisperModel  # type: ignore

            model_obj = WhisperModel(model, device="cpu", compute_type="int8")
            segments, _info = model_obj.transcribe(str(media_path))
            out = []
            for seg in segments:
                raise_if_cancelled(cancel)
                out.append(CaptionSegment(start=float(seg.start), end=float(seg.end),
                                          text=seg.text.strip()))
            return out
        except ImportError:
            pass
        # whisper CLI path
        exe = shutil.which("whisper")
        if exe:
            out_dir = Path(media_path).with_suffix(".whisper-out")
            out_dir.mkdir(parents=True, exist_ok=True)
            res = subprocess.run(
                [exe, str(media_path), "--model", model, "--output_format", "srt",
                 "--output_dir", str(out_dir)],
                capture_output=True, text=True, timeout=3600)
            if res.returncode != 0:
                raise SpeechUnavailableError(
                    f"The local whisper command failed: {(res.stderr or '')[-300:]}")
            srt = out_dir / (Path(media_path).stem + ".srt")
            if not srt.is_file():
                raise SpeechUnavailableError("Whisper produced no caption file.")
            return parse_srt(srt.read_text(encoding="utf-8", errors="replace"))
        raise SpeechUnavailableError("Local speech recognition is not usable. " + self.RESOURCE_NOTE)


def get_provider(name: str = "manual"):
    if name == "manual":
        return ManualCaptionsProvider()
    if name in ("whisper", "whisper-local"):
        return WhisperLocalProvider()
    raise ValidationError(f"Unknown speech provider '{name}' (use 'manual' or 'whisper').")
