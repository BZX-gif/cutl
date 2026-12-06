"""Persisted user settings (JSON in the app-data folder).

``profile_override=None`` means "automatic" (chosen from detected
hardware).  Thread limit ``0`` means "use the profile's safe budget".
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .paths import ensure_app_dirs


@dataclass
class Settings:
    profile_override: int | None = None     # None = automatic
    thread_limit: int = 0                    # 0 = auto (profile budget)
    temp_dir: str = ""                       # "" = app default
    export_dir: str = ""                     # "" = source folder / Videos
    default_resolution: str = "720p"         # 720p | 1080p | source-ish (capped by profile)
    default_fps: int = 30
    monitor_performance: bool = True
    privacy_acknowledged: bool = False

    def to_dict(self):
        return vars(self).copy()

    @classmethod
    def from_dict(cls, d: dict):
        d = d or {}
        valid = {k: d[k] for k in cls.__dataclass_fields__ if k in d}
        return cls(**valid)

    def validate(self):
        if self.profile_override is not None and self.profile_override not in (1, 2, 3, 4):
            self.profile_override = None
        if self.default_fps not in (24, 25, 30, 50, 60):
            self.default_fps = 30
        if self.default_resolution not in ("720p", "1080p"):
            self.default_resolution = "720p"
        if self.thread_limit < 0:
            self.thread_limit = 0
        return self


def load_settings() -> Settings:
    dirs = ensure_app_dirs()
    p = dirs["settings"]
    if not p.is_file():
        return Settings()
    try:
        return Settings.from_dict(json.loads(p.read_text(encoding="utf-8"))).validate()
    except Exception:
        return Settings()  # corrupt settings must never brick the app


def save_settings(settings: Settings):
    dirs = ensure_app_dirs()
    p = dirs["settings"]
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(settings.to_dict(), indent=2), encoding="utf-8")
    tmp.replace(p)
