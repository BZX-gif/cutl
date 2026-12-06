"""Media inspection via FFprobe, with an FFmpeg fallback.

Preferred path is ``ffprobe -show_format -show_streams -of json``.
When FFprobe is unavailable (e.g. only a static FFmpeg binary was
installed) CUTLY parses ``ffmpeg -i`` output instead — same user-facing
``MediaInfo``, slightly less detail (notably rotation side-data).
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .errors import CorruptMediaError, UnsupportedMediaError, ValidationError
from .paths import find_ffprobe

SUPPORTED_EXTENSIONS = {
    ".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v",
    ".mpg", ".mpeg", ".wmv", ".ts", ".m2ts", ".flv", ".3gp",
}

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
_BITRATE_RE = re.compile(r"bitrate:\s*(\d+)\s*kb/s")
# Stream lines look like (order of [id]/(lang) varies across FFmpeg versions):
#   Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x..), yuv420p, 640x360, 30 fps, 30 tbr
_STREAM_PREFIX = r"Stream #\d+:\d+(?:\[[^\]]*\])?(?:\([^)]*\))?(?:\[[^\]]*\])?:"
_VIDEO_RE = re.compile(
    _STREAM_PREFIX + r"\s*Video:\s*([^,]+),\s*([^,]+),\s*(\d+)x(\d+)"
    r"(?:.*?,\s*([\d.]+)\s*fps)?(?:.*?,\s*([\d.]+)\s*tbr)?"
)
_AUDIO_RE = re.compile(
    _STREAM_PREFIX + r"\s*Audio:\s*([^,]+),\s*(\d+)\s*Hz"
)
_ROTATION_RE = re.compile(r"rotation\s*:\s*(-?\d+)", re.IGNORECASE)


@dataclass
class StreamInfo:
    index: int = 0
    codec_type: str = ""       # video / audio / subtitle / other
    codec_name: str = ""
    width: int = 0
    height: int = 0
    avg_frame_rate: float = 0.0
    duration: float | None = None
    bitrate: int | None = None
    channels: int | None = None
    sample_rate: int | None = None
    rotation: int = 0


@dataclass
class MediaInfo:
    path: str = ""
    file_size_bytes: int = 0
    duration: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    video_codec: str = ""
    audio_codec: str = ""
    has_audio: bool = False
    bitrate_bps: int | None = None
    rotation: int = 0
    format_name: str = ""
    streams: list = field(default_factory=list)
    probe_source: str = "ffprobe"   # or "ffmpeg"

    @property
    def display_width(self) -> int:
        return self.height if self.rotation in (90, 270, -90, -270) and self.height else self.width

    @property
    def display_height(self) -> int:
        return self.width if self.rotation in (90, 270, -90, -270) and self.width else self.height

    @property
    def is_vertical(self) -> bool:
        return self.display_height > self.display_width > 0

    @property
    def file_size_mb(self) -> float:
        return self.file_size_bytes / (1024 * 1024)

    def to_dict(self) -> dict:
        return {
            "path": self.path, "file_size_bytes": self.file_size_bytes,
            "duration": self.duration, "width": self.width, "height": self.height,
            "fps": self.fps, "video_codec": self.video_codec,
            "audio_codec": self.audio_codec, "has_audio": self.has_audio,
            "bitrate_bps": self.bitrate_bps, "rotation": self.rotation,
            "format_name": self.format_name, "probe_source": self.probe_source,
            "streams": [vars(s) for s in self.streams],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "MediaInfo":
        d = dict(d or {})
        streams = [StreamInfo(**s) for s in d.pop("streams", []) or []]
        obj = cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})
        obj.streams = streams
        return obj


def validate_media_file(path) -> Path:
    """Cheap pre-flight checks before probing.  Raises actionable errors."""
    p = Path(path)
    if not p.exists():
        raise ValidationError(f"File not found: '{path}'. Choose an existing video file.")
    if not p.is_file():
        raise ValidationError(f"'{path}' is not a file. Please choose a video file.")
    if p.suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise UnsupportedMediaError(
            f"Unsupported file type '{p.suffix or '(no extension)'}'. "
            f"CUTLY imports: {', '.join(sorted(SUPPORTED_EXTENSIONS))}."
        )
    if p.stat().st_size == 0:
        raise CorruptMediaError(f"'{p.name}' is empty (0 bytes) — the file is corrupt or incomplete.")
    return p


def _fps_from_ratio(value) -> float:
    try:
        if isinstance(value, str) and "/" in value:
            num, den = value.split("/", 1)
            den_f = float(den)
            return float(num) / den_f if den_f else 0.0
        return float(value or 0)
    except Exception:
        return 0.0


def _probe_ffprobe(ffprobe: str, path: Path) -> MediaInfo | None:
    try:
        out = subprocess.run(
            [ffprobe, "-hide_banner", "-loglevel", "error",
             "-show_format", "-show_streams", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60,
        )
    except Exception:
        return None
    if out.returncode != 0 or not (out.stdout or "").strip():
        return None
    try:
        data = json.loads(out.stdout)
    except Exception:
        return None
    fmt = data.get("format", {}) or {}
    streams = []
    video = audio = None
    for i, s in enumerate(data.get("streams", []) or []):
        rot = 0
        tags = s.get("tags", {}) or {}
        if "rotate" in tags:
            try:
                rot = int(tags["rotate"])
            except Exception:
                rot = 0
        for side in s.get("side_data_list", []) or []:
            if "rotation" in side:
                try:
                    rot = int(side["rotation"])
                except Exception:
                    pass
        st = StreamInfo(
            index=int(s.get("index", i)),
            codec_type=s.get("codec_type", ""),
            codec_name=s.get("codec_name", ""),
            width=int(s.get("width", 0) or 0),
            height=int(s.get("height", 0) or 0),
            avg_frame_rate=_fps_from_ratio(s.get("avg_frame_rate")),
            duration=float(s["duration"]) if s.get("duration") else None,
            bitrate=int(s["bit_rate"]) if s.get("bit_rate") else None,
            channels=int(s["channels"]) if s.get("channels") else None,
            sample_rate=int(s["sample_rate"]) if s.get("sample_rate") else None,
            rotation=rot,
        )
        streams.append(st)
        if st.codec_type == "video" and video is None:
            video = st
        elif st.codec_type == "audio" and audio is None:
            audio = st
    if video is None:
        return None
    fps = video.avg_frame_rate or 0.0
    duration = float(fmt.get("duration", 0) or 0) or (video.duration or 0.0)
    return MediaInfo(
        path=str(path), file_size_bytes=path.stat().st_size,
        duration=duration, width=video.width, height=video.height, fps=fps,
        video_codec=video.codec_name,
        audio_codec=audio.codec_name if audio else "",
        has_audio=audio is not None,
        bitrate_bps=int(fmt["bit_rate"]) if fmt.get("bit_rate") else None,
        rotation=video.rotation, format_name=fmt.get("format_name", ""),
        streams=streams, probe_source="ffprobe",
    )


def _probe_ffmpeg_fallback(ffmpeg: str, path: Path) -> MediaInfo:
    out = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path)],
        capture_output=True, text=True, timeout=60,
    )
    text = (out.stderr or "") + (out.stdout or "")
    m = _DURATION_RE.search(text)
    if not m:
        raise CorruptMediaError(
            f"CUTLY could not read '{path.name}'. The file may be corrupt, "
            "incomplete, or in a format FFmpeg cannot decode. Try re-exporting "
            "it as MP4 (H.264) from your recorder/editor."
        )
    duration = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    streams = []
    video = audio = None
    for idx, line in enumerate(text.splitlines()):
        vm = _VIDEO_RE.search(line)
        if vm and video is None:
            fps_txt = vm.group(5) or vm.group(6) or "0"
            try:
                fps = float(fps_txt)
            except Exception:
                fps = 0.0
            # "30 fps" sometimes appears as tbr only; prefer the fps group
            video = StreamInfo(
                index=idx, codec_type="video",
                codec_name=vm.group(1).strip().split(" (")[0].strip(),
                width=int(vm.group(3)), height=int(vm.group(4)), avg_frame_rate=fps,
            )
            streams.append(video)
            continue
        am = _AUDIO_RE.search(line)
        if am and audio is None:
            ch = 2 if "stereo" in line else (1 if "mono" in line else None)
            audio = StreamInfo(
                index=idx, codec_type="audio", codec_name=am.group(1).strip(),
                sample_rate=int(am.group(2)), channels=ch,
            )
            streams.append(audio)
    if video is None or video.width == 0:
        raise UnsupportedMediaError(
            f"'{path.name}' contains no readable video stream. "
            "CUTLY needs a video file (MP4/MOV/MKV/WebM…) — audio-only files "
            "and images cannot be auto-edited."
        )
    # sanity: fps sometimes captured as tbr like 12000/1001 handled by regex miss -> 0; derive 30 fallback marker
    if video.avg_frame_rate == 0:
        fps_match = re.search(r"([\d.]+)\s*fps", text)
        if fps_match:
            try:
                video.avg_frame_rate = float(fps_match.group(1))
            except Exception:
                pass
    bm = _BITRATE_RE.search(text)
    bitrate = int(bm.group(1)) * 1000 if bm else None
    rm = _ROTATION_RE.search(text)
    rotation = int(rm.group(1)) if rm else 0
    if video:
        video.rotation = rotation
    return MediaInfo(
        path=str(path), file_size_bytes=path.stat().st_size,
        duration=duration, width=video.width, height=video.height,
        fps=video.avg_frame_rate, video_codec=video.codec_name,
        audio_codec=audio.codec_name if audio else "",
        has_audio=audio is not None, bitrate_bps=bitrate,
        rotation=rotation, format_name="", streams=streams,
        probe_source="ffmpeg",
    )


def inspect_media(path, *, ffmpeg: str, ffprobe: str | None = None) -> MediaInfo:
    """Validate + probe a media file.  Raises CutlyError subclasses with
    user-facing messages on any problem."""
    p = validate_media_file(path)
    probe_exe = ffprobe if ffprobe is not None else find_ffprobe()
    info = None
    if probe_exe:
        info = _probe_ffprobe(probe_exe, p)
    if info is None:
        info = _probe_ffmpeg_fallback(ffmpeg, p)
    if info.duration <= 0:
        raise CorruptMediaError(
            f"'{p.name}' reports a duration of zero — it is likely corrupt or "
            "still being recorded. Re-export/copy the file and try again."
        )
    if info.width <= 0 or info.height <= 0:
        raise UnsupportedMediaError(f"'{p.name}' has no usable video dimensions.")
    return info


def extract_thumbnail(ffmpeg: str, source, out_path, at_seconds: float = 1.0, width: int = 480) -> str:
    """Extract one small JPEG frame (disk-based; never holds video in RAM)."""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    args = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, at_seconds):.3f}", "-i", str(source),
        "-frames:v", "1", "-vf", f"scale={width}:-2", "-y", str(out),
    ]
    res = subprocess.run(args, capture_output=True, text=True, timeout=60)
    if res.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        raise CorruptMediaError(
            f"Could not extract a preview frame from '{Path(source).name}'. "
            "The file may be corrupt (see technical details in the log)."
        )
    return str(out)


def format_duration(seconds: float) -> str:
    seconds = max(0.0, float(seconds or 0))
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    if h:
        return f"{h}:{m:02d}:{s:05.2f}".rstrip("0").rstrip(".")
    return f"{m}:{s:05.2f}".rstrip("0").rstrip(".") if s != int(s) else f"{m}:{int(s):02d}"
