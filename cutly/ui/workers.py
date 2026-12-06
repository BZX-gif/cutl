"""Background workers: all heavy work (FFmpeg analysis/render) runs in
QThreads so the UI stays responsive — especially on 4 GB machines.
Each worker owns a cancel event; ``stop()`` requests cancellation and
the engine terminates FFmpeg cleanly.
"""
from __future__ import annotations

import threading

from PySide6.QtCore import QThread, Signal

from ..analysis import run_analysis
from ..errors import CutlyError
from ..hardware import detect_hardware
from ..media import extract_thumbnail, inspect_media
from ..paths import ensure_app_dirs
from ..render import render as engine_render
from ..speech import get_provider


class _BaseWorker(QThread):
    error = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.cancel_event = threading.Event()

    def stop(self):
        self.cancel_event.set()

    def _fail(self, exc: Exception):
        if isinstance(exc, CutlyError):
            self.error.emit(exc.user_message)
        else:
            self.error.emit(f"{type(exc).__name__}: {exc}")


class ImportWorker(_BaseWorker):
    """Probe media metadata + extract a small thumbnail."""
    done = Signal(object, str)  # MediaInfo, thumbnail path

    def __init__(self, ffmpeg, path, parent=None):
        super().__init__(parent)
        self.ffmpeg = ffmpeg
        self.path = path

    def run(self):
        try:
            info = inspect_media(self.path, ffmpeg=self.ffmpeg)
            dirs = ensure_app_dirs()
            safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in info.path)
            thumb = dirs["thumbs"] / f"{safe[-60:]}.jpg"
            at = min(1.0, info.duration * 0.1) if info.duration else 0.0
            try:
                extract_thumbnail(self.ffmpeg, info.path, thumb, at_seconds=at)
                thumb_path = str(thumb)
            except Exception:
                thumb_path = ""
            if not self.cancel_event.is_set():
                self.done.emit(info, thumb_path)
        except Exception as exc:
            self._fail(exc)


class AnalyzeWorker(_BaseWorker):
    progress = Signal(str, int, str)   # stage, pct, message
    done = Signal(object)              # run_analysis result dict

    def __init__(self, ffmpeg, media, profile, style_id, user_marks=(), parent=None):
        super().__init__(parent)
        self.ffmpeg = ffmpeg
        self.media = media
        self.profile = profile
        self.style_id = style_id
        self.user_marks = list(user_marks or [])

    def run(self):
        try:
            result = run_analysis(
                self.ffmpeg, self.media, self.profile, self.style_id,
                progress_cb=lambda s, p, m: self.progress.emit(s, p, m),
                cancel=self.cancel_event, user_marks=self.user_marks)
            if not self.cancel_event.is_set():
                self.done.emit(result)
        except Exception as exc:
            self._fail(exc)


class RenderWorker(_BaseWorker):
    progress = Signal(int, str)
    done = Signal(object)  # RenderResult

    def __init__(self, ffmpeg, request, profile, encoder_candidates, parent=None):
        super().__init__(parent)
        self.ffmpeg = ffmpeg
        self.request = request
        self.profile = profile
        self.encoder_candidates = encoder_candidates

    def run(self):
        try:
            result = engine_render(
                self.ffmpeg, self.request, self.profile,
                encoder_candidates=self.encoder_candidates,
                progress_cb=lambda p, m: self.progress.emit(p, m),
                cancel=self.cancel_event)
            if not self.cancel_event.is_set():
                self.done.emit(result)
        except Exception as exc:
            self._fail(exc)


class HardwareWorker(_BaseWorker):
    done = Signal(object)  # HardwareInfo

    def __init__(self, ffmpeg, *, test_encoders=False, parent=None):
        super().__init__(parent)
        self.ffmpeg = ffmpeg
        self.test_encoders = test_encoders

    def run(self):
        try:
            hw = detect_hardware(ffmpeg_path=self.ffmpeg, disk_path=".",
                                 test_encoders=self.test_encoders)
            self.done.emit(hw)
        except Exception as exc:
            self._fail(exc)


class TranscribeWorker(_BaseWorker):
    done = Signal(list)  # list[CaptionSegment]

    def __init__(self, provider_name, media_path, parent=None):
        super().__init__(parent)
        self.provider_name = provider_name
        self.media_path = media_path

    def run(self):
        try:
            provider = get_provider(self.provider_name)
            segments = provider.transcribe(self.media_path, cancel=self.cancel_event)
            if not self.cancel_event.is_set():
                self.done.emit(segments)
        except Exception as exc:
            self._fail(exc)
