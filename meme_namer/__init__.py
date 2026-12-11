"""Shared constants and process runtime helpers for meme-namer."""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

VERSION = "0.1.0"
DEFAULT_MODEL = "gemini-4-neon-low"
DEFAULT_EFFORT = "low"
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
