"""Small shared helpers for driving FFmpeg subprocesses.

All invocations are argv lists (never ``shell=True``).  Long-running
commands stream stderr to a temp log file that the caller polls, which
keeps progress reporting and cancellation identical on every platform.
"""
from __future__ import annotations

import re
import subprocess
import threading
import time

from .errors import CancelledError

_TIME_RE = re.compile(r"(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")


def parse_ffmpeg_time(text: str):
    """Parse an ``HH:MM:SS.xx`` FFmpeg timestamp to seconds, or None."""
    m = _TIME_RE.search(text or "")
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def raise_if_cancelled(cancel: threading.Event | None):
    if cancel is not None and cancel.is_set():
        raise CancelledError("Operation cancelled by the user.")


def terminate_process(proc: subprocess.Popen, grace: float = 3.0):
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except Exception:
        return
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:
            pass


def run_and_poll(args, *, cancel=None, on_log_line=None, log_path=None,
                 timeout_s=None, env=None):
    """Run a command, streaming stderr lines to ``on_log_line``.

    Returns ``(returncode, stderr_text_tail)``.  Raises ``CancelledError``
    if ``cancel`` is set (process is terminated first).  Stderr is captured
    incrementally so multi-hour renders never buffer unboundedly in RAM:
    only the tail (last ~200 KB) is retained in memory; the full log goes
    to ``log_path`` when given.
    """
    raise_if_cancelled(cancel)
    proc = subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=env,
    )
    tail_chunks: list[bytes] = []
    tail_size = 0
    log_fh = open(log_path, "ab") if log_path else None
    started = time.monotonic()

    def _reader():
        nonlocal tail_size
        try:
            while True:
                chunk = proc.stderr.read1(8192) if hasattr(proc.stderr, "read1") else proc.stderr.read(8192)
                if not chunk:
                    break
                if log_fh:
                    log_fh.write(chunk)
                tail_chunks.append(chunk)
                tail_size += len(chunk)
                while tail_size > 200_000 and len(tail_chunks) > 1:
                    tail_size -= len(tail_chunks.pop(0))
                if on_log_line:
                    for line in chunk.decode("utf-8", "replace").replace("\r", "\n").splitlines():
                        if line.strip():
                            try:
                                on_log_line(line)
                            except Exception:
                                pass
        except Exception:
            pass

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    try:
        while True:
            if cancel is not None and cancel.is_set():
                terminate_process(proc)
                raise CancelledError("Operation cancelled by the user.")
            if timeout_s is not None and (time.monotonic() - started) > timeout_s:
                terminate_process(proc)
                raise TimeoutError(f"Command timed out after {timeout_s:.0f}s: {args[0]}")
            try:
                rc = proc.wait(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        reader.join(timeout=2)
        if log_fh:
            log_fh.close()
    text = b"".join(tail_chunks).decode("utf-8", "replace")
    return proc.returncode if proc.returncode is not None else rc, text


def list_ffmpeg_encoders(ffmpeg: str) -> set:
    """Return the set of encoder names this FFmpeg build advertises."""
    try:
        out = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=20,
        )
        names = set()
        for line in (out.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and len(parts[0]) == 6:
                names.add(parts[1])
        return names
    except Exception:
        return set()


def test_hw_encoder(ffmpeg: str, encoder: str, timeout_s: float = 25.0) -> bool:
    """Actually try encoding a tiny test frame with ``encoder``.

    Merely *listing* an encoder (e.g. ``h264_nvenc`` in a static build)
    does not mean a GPU/driver is present.  This probe is the honest
    check: success means the hardware encoder really works here.
    """
    args = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc=duration=0.5:size=320x240:rate=10",
        "-c:v", encoder, "-f", "null", "-",
    ]
    try:
        rc, _ = run_and_poll(args, timeout_s=timeout_s)
        return rc == 0
    except Exception:
        return False
