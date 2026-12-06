"""Hardware detection and adaptive processing profiles.

CUTLY must run well on a 4 GB RAM dual-core laptop *and* use a modern
32 GB workstation sensibly.  Detection is best-effort across platforms
and always falls back safely: unknown RAM -> conservative profile,
unknown GPU -> CPU encoding, failed encoder test -> CPU encoder.

Profiles are starting points, not guarantees; the user can override
the selected profile in Settings at any time.
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
from dataclasses import dataclass, field

from .ffutil import list_ffmpeg_encoders, test_hw_encoder
from .paths import free_disk_space_mb

# FFmpeg encoder name -> human label
HW_ENCODERS = {
    "h264_nvenc": "NVIDIA NVENC",
    "h264_amf": "AMD AMF",
    "h264_qsv": "Intel Quick Sync",
}


@dataclass
class HardwareInfo:
    os_name: str = platform.system() or "unknown"
    os_version: str = platform.release() or ""
    arch: str = platform.machine() or "unknown"
    cpu_model: str = "unknown"
    cpu_cores: int = 0          # physical where detectable, else logical
    cpu_threads: int = 0        # logical processors
    total_ram_mb: float | None = None
    available_ram_mb: float | None = None
    gpus: list = field(default_factory=list)
    disk_free_mb: float | None = None
    disk_path: str = ""
    ffmpeg_path: str | None = None
    encoders_listed: dict = field(default_factory=dict)   # name -> bool (advertised by ffmpeg build)
    encoders_working: dict = field(default_factory=dict)  # name -> bool (test-encoded OK); empty = not tested

    def working_hw_encoders(self):
        return [e for e, ok in self.encoders_working.items() if ok]

    def summary_lines(self):
        ram = f"{self.total_ram_mb:.0f} MB total" if self.total_ram_mb else "unknown RAM"
        avail = f", {self.available_ram_mb:.0f} MB available" if self.available_ram_mb else ""
        gpu = ", ".join(self.gpus) if self.gpus else "no GPU detected (CPU processing)"
        lines = [
            f"OS: {self.os_name} {self.os_version} ({self.arch})",
            f"CPU: {self.cpu_model} — {self.cpu_cores} cores / {self.cpu_threads} threads",
            f"RAM: {ram}{avail}",
            f"GPU: {gpu}",
        ]
        if self.disk_free_mb is not None:
            lines.append(f"Free disk ({self.disk_path or 'here'}): {self.disk_free_mb:.0f} MB")
        for enc, label in HW_ENCODERS.items():
            if self.encoders_listed.get(enc):
                state = "tested OK" if self.encoders_working.get(enc) else (
                    "tested: NOT usable" if enc in self.encoders_working else "listed by FFmpeg, untested")
                lines.append(f"Encoder {label} ({enc}): {state}")
        return lines


@dataclass(frozen=True)
class Profile:
    id: int
    name: str
    description: str
    min_ram_mb: float          # selection is based on available/total RAM bands below
    max_ffmpeg_threads: int
    analysis_width: int        # px width for low-res scene analysis
    analysis_fps: float        # frame sampling for scene detection
    audio_chunk_seconds: float
    max_concurrent_jobs: int   # analysis/render jobs — rendering is always 1
    max_export_height: int     # highest default export height offered
    allow_speech: bool         # optional local transcription permitted by default
    prefer_hw_encode: bool
    proxy_previews: bool
    render_preset: str         # libx264 preset ceiling for balanced quality
    scene_threshold: float     # default FFmpeg scene threshold


PROFILES = {
    1: Profile(
        id=1, name="Ultra Low-End",
        description="~4 GB RAM: sequential, disk-based, no heavy models, 720p exports.",
        min_ram_mb=0, max_ffmpeg_threads=2, analysis_width=320, analysis_fps=2.0,
        audio_chunk_seconds=10.0, max_concurrent_jobs=1, max_export_height=720,
        allow_speech=False, prefer_hw_encode=False, proxy_previews=True,
        render_preset="veryfast", scene_threshold=0.45,
    ),
    2: Profile(
        id=2, name="Low-End",
        description="~8 GB RAM: lightweight analysis, small batches, 720p / selected 1080p.",
        min_ram_mb=0, max_ffmpeg_threads=4, analysis_width=480, analysis_fps=4.0,
        audio_chunk_seconds=10.0, max_concurrent_jobs=1, max_export_height=1080,
        allow_speech=False, prefer_hw_encode=False, proxy_previews=True,
        render_preset="veryfast", scene_threshold=0.4,
    ),
    3: Profile(
        id=3, name="Standard",
        description="~16 GB RAM: detailed analysis, optional local speech, 1080p, HW encode if tested.",
        min_ram_mb=0, max_ffmpeg_threads=8, analysis_width=640, analysis_fps=6.0,
        audio_chunk_seconds=5.0, max_concurrent_jobs=1, max_export_height=1080,
        allow_speech=True, prefer_hw_encode=True, proxy_previews=False,
        render_preset="fast", scene_threshold=0.35,
    ),
    4: Profile(
        id=4, name="High Performance",
        description="32 GB RAM+: detailed analysis, advanced local models, GPU encode, higher quality.",
        min_ram_mb=0, max_ffmpeg_threads=16, analysis_width=854, analysis_fps=10.0,
        audio_chunk_seconds=5.0, max_concurrent_jobs=1, max_export_height=2160,
        allow_speech=True, prefer_hw_encode=True, proxy_previews=False,
        render_preset="medium", scene_threshold=0.3,
    ),
}


def profile_bands():
    """RAM bands (MB) -> profile id.  Based on *available* RAM when known,
    else total RAM.  Deliberately conservative at the boundaries."""
    return [(6144, 1), (12288, 2), (24576, 3), (float("inf"), 4)]


def select_profile(hw: HardwareInfo, override: int | None = None) -> Profile:
    if override is not None:
        if override not in PROFILES:
            raise ValueError(f"Unknown profile id {override}; expected 1-4")
        return PROFILES[override]
    ram = hw.available_ram_mb or hw.total_ram_mb
    if ram is None:
        # Unknown memory: assume modest hardware rather than overloading.
        return PROFILES[2]
    for ceiling, pid in profile_bands():
        if ram <= ceiling:
            return PROFILES[pid]
    return PROFILES[4]


def profile_for_ram_mb(ram_mb):
    """Pure helper (unit-testable without touching the real machine)."""
    hw = HardwareInfo(total_ram_mb=ram_mb, available_ram_mb=ram_mb)
    return select_profile(hw)


# --------------------------------------------------------------------------
# Detection pieces (all best-effort; failure => safe fallback)
# --------------------------------------------------------------------------
def _cpu_model() -> str:
    try:
        if sys_platform() == "windows":
            out = subprocess.run(
                ["wmic", "cpu", "get", "name"], capture_output=True, text=True, timeout=10)
            lines = [l.strip() for l in (out.stdout or "").splitlines() if l.strip() and "Name" not in l]
            if lines:
                return lines[0]
        elif sys_platform() == "darwin":
            out = subprocess.run(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                capture_output=True, text=True, timeout=10)
            if out.stdout.strip():
                return out.stdout.strip()
        else:
            try:
                with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if line.lower().startswith("model name"):
                            return line.split(":", 1)[1].strip()
            except OSError:
                pass
    except Exception:
        pass
    return platform.processor() or "unknown"


def sys_platform() -> str:
    return platform.system().lower()


def _cpu_counts():
    threads = os.cpu_count() or 0
    cores = threads
    try:
        if sys_platform() == "linux":
            # logical CPUs are usually listed; physical cores from cpuinfo
            seen = set()
            with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith("processor"):
                        seen.add(line.strip())
            if seen:
                threads = len(seen)
            out = subprocess.run(["nproc"], capture_output=True, text=True, timeout=5)
            if out.stdout.strip().isdigit():
                cores = int(out.stdout.strip()) or threads
        elif sys_platform() == "windows":
            out = subprocess.run(
                ["wmic", "cpu", "get", "NumberOfCores"], capture_output=True, text=True, timeout=10)
            for tok in (out.stdout or "").split():
                if tok.isdigit():
                    cores = int(tok)
                    break
    except Exception:
        pass
    return max(cores, 1), max(threads, cores, 1)


def _ram_mb():
    total = avail = None
    # psutil if the user installed it (optional, never required)
    try:
        import psutil  # type: ignore

        vm = psutil.virtual_memory()
        return vm.total / (1024 * 1024), vm.available / (1024 * 1024)
    except Exception:
        pass
    try:
        if sys_platform() == "windows":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            ms = MS()
            ms.dwLength = ctypes.sizeof(MS)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):  # type: ignore[attr-defined]
                return ms.ullTotalPhys / (1024 * 1024), ms.ullAvailPhys / (1024 * 1024)
        elif sys_platform() == "darwin":
            def _sysctl(key):
                out = subprocess.run(["sysctl", "-n", key], capture_output=True, text=True, timeout=10)
                return out.stdout.strip()
            total_b = int(_sysctl("hw.memsize") or 0) or None
            page = int(_sysctl("hw.pagesize") or 4096)
            free_pages = int(_sysctl("vm.page_free_count") or 0)
            spec_pages = int(_sysctl("vm.page_speculative_count") or 0)
            if total_b:
                total = total_b / (1024 * 1024)
                avail = (free_pages + spec_pages) * page / (1024 * 1024)
                return total, avail
        else:
            page = os.sysconf("SC_PAGE_SIZE")
            total = os.sysconf("SC_PHYS_PAGES") * page / (1024 * 1024)
            try:
                avail = os.sysconf("SC_AVPHYS_PAGES") * page / (1024 * 1024)
            except Exception:
                avail = None
            return total, avail
    except Exception:
        pass
    return total, avail


def _detect_gpus() -> list:
    gpus = []
    # NVIDIA
    if shutil.which("nvidia-smi"):
        try:
            out = subprocess.run(
                ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                capture_output=True, text=True, timeout=15)
            gpus += [l.strip() for l in (out.stdout or "").splitlines() if l.strip()]
        except Exception:
            pass
    # Linux lspci
    if not gpus and shutil.which("lspci"):
        try:
            out = subprocess.run(["lspci"], capture_output=True, text=True, timeout=15)
            for line in (out.stdout or "").splitlines():
                if "VGA compatible controller" in line or "3D controller" in line:
                    name = line.split(":", 2)[-1].strip()
                    if name:
                        gpus.append(name)
        except Exception:
            pass
    # macOS
    if not gpus and sys_platform() == "darwin" and shutil.which("system_profiler"):
        try:
            out = subprocess.run(
                ["system_profiler", "SPDisplaysDataType"], capture_output=True, text=True, timeout=30)
            for line in (out.stdout or "").splitlines():
                m = re.search(r"Chipset Model:\s*(.+)", line)
                if m:
                    gpus.append(m.group(1).strip())
        except Exception:
            pass
    # Windows: PowerShell/WMI is slow; use wmic video controller (best effort)
    if not gpus and sys_platform() == "windows":
        try:
            out = subprocess.run(
                ["wmic", "path", "win32_VideoController", "get", "name"],
                capture_output=True, text=True, timeout=20)
            for line in (out.stdout or "").splitlines():
                s = line.strip()
                if s and "Name" not in s:
                    gpus.append(s)
        except Exception:
            pass
    return gpus


def detect_hardware(ffmpeg_path=None, disk_path=None, *, test_encoders=False) -> HardwareInfo:
    """Detect hardware.  Never raises for a missing GPU — falls back to CPU."""
    cores, threads = _cpu_counts()
    total_ram, avail_ram = _ram_mb()
    hw = HardwareInfo(
        cpu_model=_cpu_model(),
        cpu_cores=cores,
        cpu_threads=threads,
        total_ram_mb=total_ram,
        available_ram_mb=avail_ram,
        gpus=_detect_gpus(),
        ffmpeg_path=ffmpeg_path,
    )
    if disk_path:
        try:
            hw.disk_free_mb = free_disk_space_mb(disk_path)
            hw.disk_path = str(disk_path)
        except Exception:
            pass
    if ffmpeg_path:
        listed = list_ffmpeg_encoders(ffmpeg_path)
        hw.encoders_listed = {e: (e in listed) for e in HW_ENCODERS}
        if test_encoders:
            for enc in HW_ENCODERS:
                if hw.encoders_listed.get(enc):
                    hw.encoders_working[enc] = test_hw_encoder(ffmpeg_path, enc)
    return hw


def recommended_threads(profile: Profile, hw: HardwareInfo, user_limit: int | None = None) -> int:
    """Conservative FFmpeg thread count: never exceed profile cap, never
    starve the OS/UI (leave at least one logical CPU free when possible)."""
    cap = profile.max_ffmpeg_threads
    logical = hw.cpu_threads or (os.cpu_count() or 2)
    budget = max(1, logical - 1) if logical > 2 else logical
    n = min(cap, budget)
    if user_limit is not None and user_limit > 0:
        n = min(n, user_limit)
    return max(1, n)
