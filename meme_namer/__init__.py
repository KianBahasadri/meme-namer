"""Shared constants and process runtime helpers for meme-namer."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

VERSION = "0.1.0"
DEFAULT_MODEL = "gemini-4-hydrogen-medium"
DEFAULT_EFFORT = "medium"
DEFAULT_WORKERS = 4
DEFAULT_DEDUPE_WORKERS = min(os.cpu_count() or 4, 32)
DEFAULT_BATCH_SIZE = 4
IGNORE_FILENAME = ".meme-namer-ignore"
DUPLICATES_DIRNAME = "_duplicates"
MAX_FILENAME_BYTES = 255
TARGET_STEM_BYTES = 240
AGY_DIRECT_MAX_BYTES = 15 * 1024 * 1024  # 15 MiB before generating temp preview
AGY_TIMEOUT_SECONDS = 240

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff", ".tif", ".avif", ".heic", ".heif", ".jfif"}
VIDEO_EXTS = {".mp4", ".webm", ".mov", ".mkv", ".qt", ".m4v", ".avi", ".flv", ".wmv"}
AUDIO_EXTS = {".mp3", ".opus", ".ogg", ".mpa", ".m4a", ".wav", ".flac", ".aac", ".wma", ".amr"}
DOC_EXTS = {".pdf"}
SUPPORTED_EXTS = IMAGE_EXTS | VIDEO_EXTS | AUDIO_EXTS | DOC_EXTS

AGY_NATIVE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp4", ".mp3", ".wav", ".pdf"}

UNIVERSAL_VIDEO_CODECS = {"h264"}
UNIVERSAL_PIX_FMTS = {"yuv420p", "yuvj420p"}
UNIVERSAL_VIDEO_AUDIO_CODECS = {"aac", None, ""}
UNPOPULAR_AUDIO_EXTS = {".opus", ".ogg", ".mpa", ".wma", ".amr"}
UNPOPULAR_IMAGE_EXTS = {".avif", ".heic", ".heif", ".bmp", ".tiff", ".tif", ".jfif"}

RE_BRACKET_ID = re.compile(r"\[([A-Za-z0-9_-]{8,25})\]")
RE_ILLEGAL_CHARS = re.compile(r'[/\\:*?"<>|\x00-\x1f\x7f]')
RE_WHITESPACE = re.compile(r"\s+")

STOP_EVENT = threading.Event()
_FFMPEG_THREADS: int | None = None


def get_ffmpeg_threads() -> int | None:
    return _FFMPEG_THREADS


def apply_process_throttling(
    nice_level: int | None,
    ionice_mode: str | None,
    ffmpeg_threads: int | None,
    workers: int,
) -> None:
    """Apply CPU nice, I/O priority, and ffmpeg thread cap (inherited by all child processes)."""
    global _FFMPEG_THREADS
    _FFMPEG_THREADS = ffmpeg_threads

    applied: list[str] = []
    if nice_level is not None:
        target_nice = max(0, min(19, nice_level))
        try:
            cur = os.nice(0)
            if target_nice > cur:
                os.nice(target_nice - cur)
            applied.append(f"nice={os.nice(0)}")
        except OSError as exc:
            print(f"[!] Could not set nice={target_nice}: {exc}", file=sys.stderr)

    if ionice_mode and ionice_mode != "none":
        if shutil.which("ionice"):
            cmd = ["ionice", "-p", str(os.getpid())]
            if ionice_mode == "idle":
                cmd += ["-c", "3"]
            elif ionice_mode == "best-effort":
                cmd += ["-c", "2", "-n", "7"]
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                applied.append(f"ionice={ionice_mode}")
            else:
                print(f"[!] Could not set ionice={ionice_mode}: {r.stderr.strip()}", file=sys.stderr)
        else:
            print(f"[!] ionice not found on PATH; skipping --ionice {ionice_mode}", file=sys.stderr)

    if ffmpeg_threads is not None:
        applied.append(f"ffmpeg_threads={ffmpeg_threads}")
    if applied:
        applied.append(f"workers={workers}")
        print(f"[throttle] {', '.join(applied)}")


def install_signal_handlers() -> None:
    def _handler(signum: int, _frame: Any) -> None:
        if not STOP_EVENT.is_set():
            STOP_EVENT.set()
            print("\n[!] Interrupt received — finishing in-flight tasks and saving cache...", file=sys.stderr)
        else:
            sys.exit(130)

    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)


def require_binaries(*names: str) -> None:
    missing = [n for n in names if shutil.which(n) is None]
    if missing:
        print(f"Error: required tool(s) not found on PATH: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)


class AgyFatalError(RuntimeError):
    """Unrecoverable agy failure (e.g. quota exhausted, auth/permission error) that should halt immediately."""


_FATAL_AGY_STATUSES = {"RESOURCE_EXHAUSTED", "UNAUTHENTICATED", "PERMISSION_DENIED"}
_RE_FATAL_AGY_TEXT = re.compile(
    r"RESOURCE_EXHAUSTED|Individual quota reached|quota exceeded|UNAUTHENTICATED|PERMISSION_DENIED|"
    r"not logged in|please log in|authentication required",
    re.IGNORECASE,
)


def raise_for_agy_error(returncode: int, stderr: str, stdout: str) -> None:
    """Inspect a failed `agy` invocation and raise AgyFatalError on quota/auth errors or RuntimeError otherwise."""
    raw = (stderr or stdout or "").strip()
    short_msg = ""
    is_fatal = False

    for line in raw.splitlines():
        if line.startswith("AGY_ERROR:"):
            try:
                err_obj = json.loads(line[len("AGY_ERROR:") :].strip())
                status = str(err_obj.get("status") or "").upper()
                short_msg = str(err_obj.get("short_error") or "").strip()
                if status in _FATAL_AGY_STATUSES or err_obj.get("error_code") in {401, 403, 429}:
                    is_fatal = True
            except Exception:
                pass
            break

    if not is_fatal and _RE_FATAL_AGY_TEXT.search(raw):
        is_fatal = True

    detail = short_msg or raw[:400]
    if is_fatal:
        raise AgyFatalError(f"agy exited {returncode}: {detail}")
    raise RuntimeError(f"agy exited {returncode}: {detail}")


def get_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME")
    root = Path(base) if base else Path.home() / ".cache"
    return root / "meme-namer"


def get_cache_db_path() -> Path:
    return get_cache_dir() / "cache.db"


def get_tmp_dir() -> Path:
    d = get_cache_dir() / "tmp"
    d.mkdir(parents=True, exist_ok=True)
    return d


def format_eta(seconds: float | None) -> str:
    """Format an ETA duration in seconds as a compact human-readable string."""
    if seconds is None or seconds < 0:
        return "--"
    sec = int(round(seconds))
    if sec < 60:
        return f"{sec}s"
    mins, s = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m {s:02d}s"
    hrs, m = divmod(mins, 60)
    return f"{hrs}h {m:02d}m"


class ProgressBar:
    """Thread-safe bottom-pinned TTY progress bar with scrolling status logs above it."""

    def __init__(self, total: int, label: str = "progress", stream: Any = None) -> None:
        self.total = max(0, total)
        self.done = 0
        self.label = label
        self._out = stream if stream is not None else sys.stdout
        self.is_tty = bool(getattr(self._out, "isatty", lambda: False)())
        self._use_color = self.is_tty and not os.environ.get("NO_COLOR")
        self._lock = threading.Lock()
        self._start = time.monotonic()
        self._last_render = 0.0
        self._shown = False
        self._closed = False
        self._eta_override: float | None = None

    def __enter__(self) -> ProgressBar:
        if self.is_tty and self.total > 0:
            with self._lock:
                self._render_locked(force=True)
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _clear_locked(self) -> None:
        if self.is_tty and self._shown:
            self._out.write("\r\033[2K")
            self._out.flush()
            self._shown = False

    def _compute_eta_locked(self) -> float | None:
        rem = max(0, self.total - self.done)
        if rem == 0:
            return 0.0
        if self._eta_override is not None:
            return max(0.0, self._eta_override)
        if self.done <= 0:
            return None
        elapsed = max(time.monotonic() - self._start, 0.001)
        return rem / (self.done / elapsed)

    def _format_line_locked(self) -> str:
        total = max(1, self.total)
        done = min(self.done, self.total)
        rem = max(0, self.total - done)
        pct = (done / total) * 100.0
        eta_str = format_eta(self._compute_eta_locked())

        cols = shutil.get_terminal_size((100, 24)).columns
        max_len = max(20, cols - 1)
        prefix = f"{self.label} "
        suffix = f" {pct:5.1f}% | {done:,} done · {rem:,} left | ETA {eta_str}"

        bar_space = max_len - len(prefix) - len(suffix) - 2
        if bar_space >= 8:
            bar_w = min(28, bar_space)
            filled = int(round(bar_w * (done / total)))
            filled_s = "█" * filled
            empty_s = "░" * (bar_w - filled)
            if self._use_color:
                return (
                    f"\033[1;36m{self.label}\033[0m "
                    f"[\033[32m{filled_s}\033[2m{empty_s}\033[0m]"
                    f" {pct:5.1f}% \033[2m|\033[0m {done:,} done \033[2m·\033[0m {rem:,} left "
                    f"\033[2m|\033[0m \033[1mETA {eta_str}\033[0m"
                )
            return f"{prefix}[{filled_s}{empty_s}]{suffix}"

        plain = f"{self.label}{suffix}"
        if len(plain) > max_len:
            plain = f"{self.label} {pct:4.0f}% {done:,}d/{rem:,}l ETA {eta_str}"[:max_len]
        return plain

    def _render_locked(self, force: bool = False) -> None:
        if not self.is_tty or self._closed or self.total <= 0:
            return
        now = time.monotonic()
        if not force and self.done < self.total and (now - self._last_render) < 0.08:
            return
        self._out.write("\r\033[2K" + self._format_line_locked())
        self._out.flush()
        self._shown = True
        self._last_render = now

    def log(self, message: str, stream: Any = None) -> None:
        """Print a message cleanly above the pinned progress bar."""
        target = stream if stream is not None else self._out
        with self._lock:
            self._clear_locked()
            print(message, file=target, flush=True)
            self._render_locked(force=True)

    def advance(
        self,
        n: int = 1,
        message: str | None = None,
        stream: Any = None,
        eta_override: float | None = None,
    ) -> None:
        """Advance progress by n, optionally printing a message above the bar atomically."""
        target = stream if stream is not None else self._out
        with self._lock:
            self.done = min(self.total, self.done + n)
            self._eta_override = eta_override
            if message is not None:
                self._clear_locked()
                print(message, file=target, flush=True)
                self._render_locked(force=True)
            else:
                self._render_locked(force=(self.done >= self.total))

    def close(self) -> None:
        """Clear the bottom progress bar cleanly."""
        with self._lock:
            if not self._closed:
                self._clear_locked()
                self._closed = True
