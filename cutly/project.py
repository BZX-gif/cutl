"""Project model + storage.

Layout: a human-editable ``.cutly.json`` project file (JSON, versioned)
plus a tiny SQLite index in the app-data folder for recents/last-export.
No video binaries ever enter the database.  An autosave ``recovery.json``
lets CUTLY offer crash recovery on the next launch.
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .errors import ProjectError, ValidationError
from .media import MediaInfo
from .paths import ensure_app_dirs
from .scoring import Clip, get_style, sanitize_clips

PROJECT_FORMAT_VERSION = 1


@dataclass
class OutputSettings:
    width: int = 1280
    height: int = 720
    fps: int = 30
    quality: str = "balanced"      # high | balanced | fast
    aspect_mode: str = "crop"      # crop (fill) | pad (fit + bars)
    encoder: str = "auto"          # auto | cpu | hw

    def to_dict(self):
        return {"width": self.width, "height": self.height, "fps": self.fps,
                "quality": self.quality, "aspect_mode": self.aspect_mode,
                "encoder": self.encoder}

    @classmethod
    def from_dict(cls, d: dict):
        d = d or {}
        return cls(
            width=int(d.get("width", 1280)), height=int(d.get("height", 720)),
            fps=int(d.get("fps", 30)), quality=str(d.get("quality", "balanced")),
            aspect_mode=str(d.get("aspect_mode", "crop")),
            encoder=str(d.get("encoder", "auto")),
        )

    def validate(self):
        if self.width <= 0 or self.height <= 0:
            raise ValidationError("Output width/height must be positive.")
        if self.width % 2 or self.height % 2:
            raise ValidationError("Output width/height must be even (H.264 requirement).")
        if self.fps <= 0 or self.fps > 240:
            raise ValidationError(f"Unsupported frame rate: {self.fps}.")
        if self.quality not in ("high", "balanced", "fast"):
            raise ValidationError(f"Unknown quality preset '{self.quality}'.")
        if self.aspect_mode not in ("crop", "pad"):
            raise ValidationError(f"Unknown aspect mode '{self.aspect_mode}'.")
        if self.encoder not in ("auto", "cpu", "hw"):
            raise ValidationError(f"Unknown encoder preference '{self.encoder}'.")
        return self


def resolution_for(aspect: str, max_height: int, source: MediaInfo | None) -> tuple:
    """Pick an even (W,H) for an aspect target, capped by profile height."""
    max_height = int(max_height)
    if aspect == "9:16":
        h = max_height
        w = int(round(h * 9 / 16))
    elif aspect == "source" and source is not None:
        w, h = source.display_width, source.display_height
        if h > max_height:
            scale = max_height / h
            w, h = int(w * scale), max_height
    else:  # 16:9 default
        h = max_height
        w = int(round(h * 16 / 9))
    w -= w % 2
    h -= h % 2
    return max(2, w), max(2, h)


@dataclass
class Project:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    name: str = "Untitled CUTLY project"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    source_path: str = ""
    media: MediaInfo | None = None
    style_id: str = "gaming_highlights"
    clips: list = field(default_factory=list)
    music_path: str = ""
    music_volume: float = 0.25        # 0..1 relative
    original_volume: float = 1.0      # 0..1 relative
    title_text: str = ""
    outro_text: str = ""
    captions_srt: str = ""            # path to editable .srt, burned in when set
    transition_override: float = -1.0  # -1 = use style default; else seconds (0 = hard cuts)
    output: OutputSettings = field(default_factory=OutputSettings)
    profile_id: int = 2
    analysis: dict = field(default_factory=dict)  # cached scene cuts / buckets summary
    last_export_path: str = ""

    # -- derived -------------------------------------------------------
    @property
    def duration(self) -> float:
        return self.media.duration if self.media else 0.0

    def enabled_clips(self) -> list:
        return [c for c in self.clips if c.enabled]

    def total_clip_seconds(self) -> float:
        return sum(c.duration for c in self.enabled_clips())

    def touch(self):
        self.updated_at = time.time()

    # -- (de)serialisation ---------------------------------------------
    def to_dict(self) -> dict:
        return {
            "format_version": PROJECT_FORMAT_VERSION,
            "id": self.id, "name": self.name,
            "created_at": self.created_at, "updated_at": self.updated_at,
            "source_path": self.source_path,
            "media": self.media.to_dict() if self.media else None,
            "style_id": self.style_id,
            "clips": [c.to_dict() for c in self.clips],
            "music_path": self.music_path,
            "music_volume": self.music_volume,
            "original_volume": self.original_volume,
            "title_text": self.title_text, "outro_text": self.outro_text,
            "captions_srt": self.captions_srt,
            "transition_override": self.transition_override,
            "output": self.output.to_dict(),
            "profile_id": self.profile_id,
            "analysis": self.analysis,
            "last_export_path": self.last_export_path,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Project":
        if int(d.get("format_version", 0)) > PROJECT_FORMAT_VERSION:
            raise ProjectError(
                "This project was saved by a newer CUTLY version. "
                "Update CUTLY to open it.")
        media = MediaInfo.from_dict(d["media"]) if d.get("media") else None
        style_id = d.get("style_id", "custom")
        get_style(style_id)  # validate early with a clear message
        proj = cls(
            id=d.get("id") or uuid.uuid4().hex,
            name=d.get("name") or "Untitled CUTLY project",
            created_at=float(d.get("created_at", time.time())),
            updated_at=float(d.get("updated_at", time.time())),
            source_path=d.get("source_path", ""),
            media=media, style_id=style_id,
            clips=[Clip.from_dict(c) for c in d.get("clips", []) or []],
            music_path=d.get("music_path", ""),
            music_volume=float(d.get("music_volume", 0.25)),
            original_volume=float(d.get("original_volume", 1.0)),
            title_text=d.get("title_text", ""), outro_text=d.get("outro_text", ""),
            captions_srt=d.get("captions_srt", ""),
            transition_override=float(d.get("transition_override", -1.0)),
            output=OutputSettings.from_dict(d.get("output")),
            profile_id=int(d.get("profile_id", 2)),
            analysis=d.get("analysis", {}) or {},
            last_export_path=d.get("last_export_path", ""),
        )
        if media and proj.clips:
            proj.clips = sanitize_clips(proj.clips, media.duration, sort=False)
        return proj

    def validate_for_render(self):
        if not self.source_path or not Path(self.source_path).is_file():
            raise ProjectError(
                f"Source video not found: '{self.source_path}'. "
                "Re-import the video before exporting.")
        enabled = self.enabled_clips()
        if not enabled:
            raise ValidationError(
                "No clips are enabled. Enable or add at least one clip before exporting.")
        if self.media:
            self.clips = sanitize_clips(self.clips, self.media.duration, sort=False)
        self.output.validate()
        if not (0.0 <= self.music_volume <= 1.0):
            raise ValidationError("Music volume must be between 0 and 1.")
        if not (0.0 <= self.original_volume <= 1.0):
            raise ValidationError("Original audio volume must be between 0 and 1.")
        if self.music_path and not Path(self.music_path).is_file():
            raise ValidationError(
                f"Music file not found: '{self.music_path}'. "
                "Remove it or choose another file.")
        if self.transition_override != -1.0 and not (0.0 <= self.transition_override <= 5.0):
            raise ValidationError("Transition must be between 0 and 5 seconds (or style default).")
        if self.captions_srt and not Path(self.captions_srt).is_file():
            raise ValidationError(
                f"Caption file not found: '{self.captions_srt}'. "
                "Remove it or fix the path before exporting.")
        return True


def _atomic_write_json(path: Path, payload: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        raise ProjectError(f"Could not save project to '{path}': {exc}")


def save_project(project: Project, path) -> str:
    project.touch()
    p = Path(path)
    _atomic_write_json(p, project.to_dict())
    try:
        ProjectStore().register(str(p.resolve()), project)
    except Exception:
        pass  # index is a convenience; the JSON file is the source of truth
    return str(p)


def load_project(path) -> Project:
    p = Path(path)
    if not p.is_file():
        raise ProjectError(f"Project file not found: '{path}'.")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ProjectError(f"Project file '{p.name}' is unreadable/corrupt: {exc}")
    if not isinstance(data, dict):
        raise ProjectError(f"Project file '{p.name}' has an unexpected format.")
    return Project.from_dict(data)


# --------------------------------------------------------------------------
# SQLite index: recents + last export (no media binaries stored here)
# --------------------------------------------------------------------------
class ProjectStore:
    def __init__(self, db_path=None):
        dirs = ensure_app_dirs()
        self.db_path = Path(db_path) if db_path else dirs["projects_db"]
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._connect() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY, name TEXT, path TEXT UNIQUE,
                    source_path TEXT, style_id TEXT,
                    created_at REAL, updated_at REAL, last_export_path TEXT)""")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY, value TEXT)""")

    def register(self, project_path: str, project: Project):
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO projects(id,name,path,source_path,style_id,created_at,updated_at,last_export_path) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET name=excluded.name,"
                "source_path=excluded.source_path,style_id=excluded.style_id,"
                "updated_at=excluded.updated_at,last_export_path=excluded.last_export_path",
                (project.id, project.name, project_path, project.source_path,
                 project.style_id, project.created_at, project.updated_at,
                 project.last_export_path or ""))

    def list_recent(self, limit: int = 10):
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM projects ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["exists"] = Path(d["path"]).is_file()
                out.append(d)
            return out

    def set_meta(self, key: str, value: str):
        with self._connect() as conn:
            conn.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def get_meta(self, key: str, default: str = ""):
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row["value"] if row else default


# --------------------------------------------------------------------------
# Crash recovery autosave
# --------------------------------------------------------------------------
def save_recovery(project: Project):
    dirs = ensure_app_dirs()
    _atomic_write_json(dirs["recovery"], project.to_dict())


def load_recovery() -> Project | None:
    dirs = ensure_app_dirs()
    p = dirs["recovery"]
    if not p.is_file():
        return None
    try:
        return load_project(str(p))
    except Exception:
        return None


def clear_recovery():
    dirs = ensure_app_dirs()
    try:
        dirs["recovery"].unlink(missing_ok=True)
    except Exception:
        pass
