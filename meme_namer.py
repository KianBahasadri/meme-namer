#!/usr/bin/env python3
"""meme-namer: Multimodal meme renamer, codec normalizer, and deduplicator powered by Antigravity (agy).

Single-file Python CLI with zero third-party dependencies (stdlib + agy + ffmpeg/ffprobe).
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import fnmatch
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

VERSION = "0.1.0"
DEFAULT_MODEL = "gemini-4-neon-low"
DEFAULT_EFFORT = "low"
DEFAULT_WORKERS = 4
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

# Regexes for identifying scraped / gibberish / auto-generated filenames
_RE_BRACKET_ID = re.compile(r"\[([A-Za-z0-9_-]{8,25})\]")
_RE_SCRAPER_VIDEO_BY = re.compile(
    r"^(?:(?:video|photo|reel|clip|post|story)\s+by\s+\S+|(?:video|photo|reel|clip|image|audio|snip)\s*\d*)(?:\s*\[[^\]]+\])?$",
    re.IGNORECASE,
)
_RE_URL_LIKE = re.compile(r"(?:https?[：:]|t\.co[⧸/]|www\.|youtu\.be|instagram\.com|tiktok\.com|redd\.it)", re.IGNORECASE)
_RE_HEX_OR_UUID = re.compile(r"^[0-9a-f]{8,}$|^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.IGNORECASE)
_RE_PURE_DIGITS = re.compile(r"^[\d_\-.() ]+$")
_RE_CAMERA_DEFAULT = re.compile(
    r"^(?:img|vid|pxl|dsc|dsci|mvimg|rpreplay|screenshot|screen[_ -]?recording|recording|"
    r"whatsapp[_ -]?(?:image|video)|snapinsta|ssstik|saveinsta|snaptik|tikmate|savett|"
    r"tiktok|instagram|reddit|twitter|x|yt5s|cobalt|downloader|download|image|video|clip|"
    r"file|untitled|attachment|media|meme|photo|pic|tmp|temp|trim|copy)"
    r"(?:[\s_\-.()]*[\da-fA-F_-]+)*$",
    re.IGNORECASE,
)
_RE_REDDIT_SHORT_ID = re.compile(r"^[a-z0-9]{6,14}$")
_RE_SNOWFLAKE_TRAILER = re.compile(r"\[\d{14,22}\]\s*$")
_RE_GENERIC_REPOST_ACCOUNT = re.compile(
    r"^(?:no context memes|chaotic memes|realestmemes|merica memed|philosophy memes|"
    r"tech bro memes|memes i found|daily dose|shitpostbot|out of context)\b",
    re.IGNORECASE,
)
_RE_ILLEGAL_CHARS = re.compile(r'[/\\:*?"<>|\x00-\x1f\x7f]')
_RE_WHITESPACE = re.compile(r"\s+")

_STOP_EVENT = threading.Event()
_FFMPEG_THREADS: int | None = None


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
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True)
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


def _install_signal_handlers() -> None:
    def _handler(signum: int, _frame: Any) -> None:
        if not _STOP_EVENT.is_set():
            _STOP_EVENT.set()
            print("\n[!] Interrupt received — finishing in-flight tasks and saving cache...", file=sys.stderr)
        else:
            sys.exit(130)

    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)


# ---------------------------------------------------------------------------
# Paths, Ignore Rules & Classification
# ---------------------------------------------------------------------------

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


def media_class(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in AUDIO_EXTS:
        return "audio"
    if ext in DOC_EXTS:
        return "doc"
    return "other"


def is_animated_webp(path: Path) -> bool:
    if path.suffix.lower() != ".webp":
        return False
    try:
        with path.open("rb") as fh:
            head = fh.read(64)
        return b"ANIM" in head
    except OSError:
        return False


def is_lossless_webp(path: Path) -> bool:
    if path.suffix.lower() != ".webp":
        return False
    try:
        with path.open("rb") as fh:
            head = fh.read(32)
        return b"VP8L" in head
    except OSError:
        return False


def is_animated_image(path: Path) -> bool:
    ext = path.suffix.lower()
    if ext == ".gif":
        # Quick check: GIFs with >1 Graphic Control Extension / image descriptor are animated
        try:
            data = path.read_bytes()
            return data.count(b"\x21\xf9\x04") > 1
        except OSError:
            return True
    if ext == ".webp":
        return is_animated_webp(path)
    return False


def load_ignore_patterns(target_dir: Path) -> list[str]:
    ignore_file = target_dir / IGNORE_FILENAME
    if not ignore_file.is_file():
        return []
    patterns: list[str] = []
    for raw in ignore_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)
    return patterns


def is_ignored(path: Path, target_dir: Path, patterns: list[str]) -> bool:
    name = path.name
    if name.startswith(".") or name.lower() == "desktop.ini" or ".part" in name.lower():
        return True
    try:
        rel = path.relative_to(target_dir).as_posix()
    except ValueError:
        rel = name
    parts = Path(rel).parts
    if any(p.startswith(".") or p == DUPLICATES_DIRNAME for p in parts[:-1]):
        return True
    for pat in patterns:
        neg = False
        p = pat
        if p.startswith("!"):
            neg = True
            p = p[1:]
        matched = False
        if p.endswith("/"):
            dir_pat = p.rstrip("/")
            matched = any(fnmatch.fnmatch(part, dir_pat) for part in parts[:-1]) or rel.startswith(dir_pat + "/")
        elif "/" in p:
            matched = fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(rel, p.lstrip("/"))
        else:
            matched = fnmatch.fnmatch(name, p) or fnmatch.fnmatch(rel, p)
        if matched:
            return not neg
    return False


def discover_files(target_dir: Path, recursive: bool, patterns: list[str]) -> list[Path]:
    found: list[Path] = []
    if recursive:
        for root, dirs, files in os.walk(target_dir):
            root_path = Path(root)
            dirs[:] = sorted(
                d for d in dirs
                if not d.startswith(".")
                and d != DUPLICATES_DIRNAME
                and not is_ignored(root_path / d / "__probe__", target_dir, patterns)
            )
            for fname in sorted(files):
                p = root_path / fname
                if p.suffix.lower() not in SUPPORTED_EXTS:
                    continue
                if is_ignored(p, target_dir, patterns):
                    continue
                if p.is_file():
                    found.append(p)
    else:
        for entry in sorted(target_dir.iterdir(), key=lambda x: x.name.lower()):
            if not entry.is_file():
                continue
            if entry.suffix.lower() not in SUPPORTED_EXTS:
                continue
            if is_ignored(entry, target_dir, patterns):
                continue
            found.append(entry)
    return found


def classify_filename(filename: str) -> str:
    """Classify filename as 'scraped' (auto-rename) or 'human' (requires approval).

    Conservative by design: when uncertain, return 'human' so intentional titles
    are never overwritten without user approval.
    """
    stem = Path(filename).stem.strip()
    if not stem:
        return "scraped"

    # Explicit scraper signatures
    if _RE_SCRAPER_VIDEO_BY.match(stem):
        return "scraped"
    if _RE_URL_LIKE.search(stem):
        return "scraped"

    # Hashes, UUIDs, pure numeric timestamps, camera/app defaults
    compact = re.sub(r"[\s_-]+", "", stem)
    if _RE_HEX_OR_UUID.match(stem) or _RE_PURE_DIGITS.match(stem):
        return "scraped"
    if _RE_CAMERA_DEFAULT.match(stem):
        return "scraped"

    # Random Reddit / Discord / imgur / TikTok alphanumeric IDs (single token with interspersed digits & letters)
    if " " not in stem and _RE_REDDIT_SHORT_ID.match(stem):
        digits = sum(c.isdigit() for c in stem)
        letters = sum(c.isalpha() for c in stem)
        interspersed = bool(re.search(r"(?:\d[a-z]+\d|[a-z]+\d+[a-z]+|^\d+[a-z]+\d)", stem))
        if digits >= 2 and letters >= 2 and interspersed:
            return "scraped"
        # Pure lowercase gibberish with almost no vowels
        if letters >= 8 and sum(c in "aeiou" for c in stem.lower()) <= 1:
            return "scraped"

    # Repost bot + snowflake ID (e.g. "chaotic memes - Real. [2021...]" or "chaotic memes - 👀 [2021...]")
    if _RE_SNOWFLAKE_TRAILER.search(stem):
        prefix = _RE_SNOWFLAKE_TRAILER.sub("", stem).strip()
        if _RE_GENERIC_REPOST_ACCOUNT.match(prefix):
            return "scraped"
        # Strip leading "<account> - " and see if the remainder is tiny/emoji/non-descriptive
        if " - " in prefix:
            after_dash = prefix.split(" - ", 1)[1].strip()
            alpha_words = re.findall(r"[A-Za-z]{2,}", after_dash)
            if len(alpha_words) <= 3:
                return "scraped"

    # Heavy hashtag spam + scraper bracket ID with little/no real title before hashtags
    if _RE_BRACKET_ID.search(stem) and stem.count("#") >= 3:
        before_hash = _RE_BRACKET_ID.sub("", stem.split("#", 1)[0]).strip()
        if len(re.findall(r"[A-Za-z]{2,}", before_hash)) <= 3:
            return "scraped"

    # Single opaque token with many random digits/hex-like chunks (e.g. "1777333943367709_copy")
    if " " not in stem and len(compact) >= 8:
        digit_ratio = sum(c.isdigit() for c in compact) / len(compact)
        if digit_ratio >= 0.45 and len(re.findall(r"[A-Za-z]{4,}", stem)) == 0:
            return "scraped"

    return "human"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# SQLite + FTS5 Cache
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 30000;

CREATE TABLE IF NOT EXISTS files (
    sha256 TEXT PRIMARY KEY,
    original_path TEXT NOT NULL,
    current_path TEXT NOT NULL,
    dir_path TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    name_kind TEXT NOT NULL,
    status TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    effort TEXT NOT NULL DEFAULT '',
    exact_text TEXT NOT NULL DEFAULT '',
    audio_transcript TEXT NOT NULL DEFAULT '',
    audio_keywords TEXT NOT NULL DEFAULT '',
    characters TEXT NOT NULL DEFAULT '',
    setting TEXT NOT NULL DEFAULT '',
    joke_or_template TEXT NOT NULL DEFAULT '',
    keywords TEXT NOT NULL DEFAULT '',
    proposed_name TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_files_current_path ON files(current_path);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
CREATE INDEX IF NOT EXISTS idx_files_dir_path ON files(dir_path);

CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(
    sha256 UNINDEXED,
    current_path,
    original_path,
    exact_text,
    audio_transcript,
    characters,
    setting,
    joke_or_template,
    keywords,
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS media_cache (
    path TEXT PRIMARY KEY,
    file_size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    sha256 TEXT NOT NULL,
    probe_json TEXT NOT NULL DEFAULT '{}',
    dhash_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS rename_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL,
    old_path TEXT NOT NULL,
    new_path TEXT NOT NULL,
    action TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


class CacheDB:
    def __init__(self, db_path: Path | None = None) -> None:
        self.path = db_path or get_cache_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_media_cache(self, path: Path) -> dict[str, Any] | None:
        try:
            st = path.stat()
        except OSError:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM media_cache WHERE path = ? AND file_size = ? AND ABS(mtime - ?) < 0.01",
                (str(path), st.st_size, st.st_mtime),
            ).fetchone()
        if not row:
            return None
        return {
            "sha256": row["sha256"],
            "probe": json.loads(row["probe_json"]),
            "dhash": json.loads(row["dhash_json"]),
        }

    def put_media_cache(
        self,
        path: Path,
        sha256: str,
        probe: dict[str, Any],
        dhash: list[int],
    ) -> None:
        try:
            st = path.stat()
        except OSError:
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO media_cache(path, file_size, mtime, sha256, probe_json, dhash_json)
                VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    file_size = excluded.file_size,
                    mtime = excluded.mtime,
                    sha256 = excluded.sha256,
                    probe_json = excluded.probe_json,
                    dhash_json = excluded.dhash_json
                """,
                (str(path), st.st_size, st.st_mtime, sha256, json.dumps(probe), json.dumps(dhash)),
            )
            self._conn.commit()

    def get_file(self, sha256: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute("SELECT * FROM files WHERE sha256 = ?", (sha256,)).fetchone()

    def upsert_file(self, rec: dict[str, Any]) -> None:
        now = time.time()
        with self._lock:
            existing = self._conn.execute(
                "SELECT created_at, original_path FROM files WHERE sha256 = ?", (rec["sha256"],)
            ).fetchone()
            created_at = existing["created_at"] if existing else now
            original_path = existing["original_path"] if existing else rec["original_path"]
            self._conn.execute(
                """
                INSERT INTO files (
                    sha256, original_path, current_path, dir_path, file_size, mtime,
                    name_kind, status, model, effort, exact_text, audio_transcript,
                    audio_keywords, characters, setting, joke_or_template, keywords,
                    proposed_name, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sha256) DO UPDATE SET
                    current_path = excluded.current_path,
                    dir_path = excluded.dir_path,
                    file_size = excluded.file_size,
                    mtime = excluded.mtime,
                    name_kind = excluded.name_kind,
                    status = excluded.status,
                    model = excluded.model,
                    effort = excluded.effort,
                    exact_text = excluded.exact_text,
                    audio_transcript = excluded.audio_transcript,
                    audio_keywords = excluded.audio_keywords,
                    characters = excluded.characters,
                    setting = excluded.setting,
                    joke_or_template = excluded.joke_or_template,
                    keywords = excluded.keywords,
                    proposed_name = excluded.proposed_name,
                    updated_at = excluded.updated_at
                """,
                (
                    rec["sha256"],
                    original_path,
                    rec["current_path"],
                    rec["dir_path"],
                    rec["file_size"],
                    rec["mtime"],
                    rec["name_kind"],
                    rec["status"],
                    rec.get("model", ""),
                    rec.get("effort", ""),
                    rec.get("exact_text", ""),
                    rec.get("audio_transcript", ""),
                    rec.get("audio_keywords", ""),
                    rec.get("characters", ""),
                    rec.get("setting", ""),
                    rec.get("joke_or_template", ""),
                    rec.get("keywords", ""),
                    rec.get("proposed_name", ""),
                    created_at,
                    now,
                ),
            )
            self._conn.execute("DELETE FROM files_fts WHERE sha256 = ?", (rec["sha256"],))
            self._conn.execute(
                """
                INSERT INTO files_fts (
                    sha256, current_path, original_path, exact_text, audio_transcript,
                    characters, setting, joke_or_template, keywords
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec["sha256"],
                    rec["current_path"],
                    original_path,
                    rec.get("exact_text", ""),
                    rec.get("audio_transcript", ""),
                    rec.get("characters", ""),
                    rec.get("setting", ""),
                    rec.get("joke_or_template", ""),
                    rec.get("keywords", ""),
                ),
            )
            self._conn.commit()

    def update_status_and_path(
        self, sha256: str, status: str, new_path: Path, proposed_name: str | None = None
    ) -> None:
        now = time.time()
        try:
            st = new_path.stat()
            fsize, mtime = st.st_size, st.st_mtime
        except OSError:
            fsize, mtime = 0, now
        with self._lock:
            row = self._conn.execute("SELECT * FROM files WHERE sha256 = ?", (sha256,)).fetchone()
            if not row:
                return
            prop = proposed_name if proposed_name is not None else row["proposed_name"]
            self._conn.execute(
                """
                UPDATE files
                SET status = ?, current_path = ?, dir_path = ?, file_size = ?, mtime = ?,
                    proposed_name = ?, updated_at = ?
                WHERE sha256 = ?
                """,
                (status, str(new_path), str(new_path.parent), fsize, mtime, prop, now, sha256),
            )
            self._conn.execute(
                "UPDATE files_fts SET current_path = ? WHERE sha256 = ?",
                (str(new_path), sha256),
            )
            self._conn.commit()

    def delete_file(self, sha256: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM files WHERE sha256 = ?", (sha256,))
            self._conn.execute("DELETE FROM files_fts WHERE sha256 = ?", (sha256,))
            self._conn.commit()

    def record_history(self, sha256: str, old_path: Path, new_path: Path, action: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO rename_history(sha256, old_path, new_path, action, created_at) VALUES (?, ?, ?, ?, ?)",
                (sha256, str(old_path), str(new_path), action, time.time()),
            )
            self._conn.commit()

    def list_pending(self, target_dir: Path | None = None) -> list[sqlite3.Row]:
        with self._lock:
            if target_dir is not None:
                return self._conn.execute(
                    "SELECT * FROM files WHERE status = 'pending_approval' AND (dir_path = ? OR dir_path LIKE ?) ORDER BY current_path",
                    (str(target_dir), str(target_dir) + "/%"),
                ).fetchall()
            return self._conn.execute(
                "SELECT * FROM files WHERE status = 'pending_approval' ORDER BY current_path"
            ).fetchall()

    def search(self, query: str, limit: int = 30) -> list[sqlite3.Row]:
        # Build safe FTS5 prefix query unless user passed explicit FTS operators
        clean = query.strip()
        if not clean:
            return []
        tokens = re.findall(r'[\w]+', clean, flags=re.UNICODE)
        if not tokens:
            return []
        fts_query = " AND ".join(f'"{t}"*' for t in tokens)
        with self._lock:
            try:
                rows = self._conn.execute(
                    """
                    SELECT f.*, bm25(files_fts) AS score
                    FROM files_fts
                    JOIN files f ON f.sha256 = files_fts.sha256
                    WHERE files_fts MATCH ?
                    ORDER BY score
                    LIMIT ?
                    """,
                    (fts_query, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                like = f"%{clean}%"
                rows = self._conn.execute(
                    """
                    SELECT *, 0.0 AS score FROM files
                    WHERE current_path LIKE ? OR exact_text LIKE ? OR audio_transcript LIKE ?
                       OR characters LIKE ? OR setting LIKE ? OR joke_or_template LIKE ? OR keywords LIKE ?
                    LIMIT ?
                    """,
                    (like, like, like, like, like, like, like, limit),
                ).fetchall()
        return rows

    def recent_history(self, limit: int | None = None) -> list[sqlite3.Row]:
        with self._lock:
            if limit is not None:
                return self._conn.execute(
                    "SELECT * FROM rename_history ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            return self._conn.execute("SELECT * FROM rename_history ORDER BY id DESC").fetchall()

    def delete_history_row(self, row_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM rename_history WHERE id = ?", (row_id,))
            self._conn.commit()


# ---------------------------------------------------------------------------
# Media Probing & Perceptual Hashing (ffmpeg/ffprobe only, zero pip deps)
# ---------------------------------------------------------------------------

def require_binaries(*names: str) -> None:
    missing = [n for n in names if shutil.which(n) is None]
    if missing:
        print(f"Error: required tool(s) not found on PATH: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)


def ffprobe_media(path: Path) -> dict[str, Any]:
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries",
        "format=duration,bit_rate,size:stream=codec_type,codec_name,pix_fmt,width,height,r_frame_rate,bit_rate,sample_rate,channels,profile",
        "-of", "json",
        str(path),
    ]
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    if r.returncode != 0 or not r.stdout.strip():
        return {}
    try:
        raw = json.loads(r.stdout)
    except json.JSONDecodeError:
        return {}
    fmt = raw.get("format") or {}
    streams = raw.get("streams") or []
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    def _float(val: Any) -> float:
        try:
            return float(val)
        except (TypeError, ValueError):
            return 0.0

    def _int(val: Any) -> int:
        try:
            return int(val)
        except (TypeError, ValueError):
            return 0

    fps = 0.0
    if vstream and vstream.get("r_frame_rate"):
        num, _, den = str(vstream["r_frame_rate"]).partition("/")
        try:
            fps = float(num) / float(den) if den and float(den) else float(num)
        except ValueError:
            fps = 0.0

    info: dict[str, Any] = {
        "duration": _float(fmt.get("duration")),
        "bitrate": _int(fmt.get("bit_rate")),
        "size": _int(fmt.get("size")) or (path.stat().st_size if path.exists() else 0),
        "video_codec": (vstream.get("codec_name") or "").lower() if vstream else "",
        "video_profile": (vstream.get("profile") or "").lower() if vstream else "",
        "pix_fmt": (vstream.get("pix_fmt") or "").lower() if vstream else "",
        "width": _int(vstream.get("width")) if vstream else 0,
        "height": _int(vstream.get("height")) if vstream else 0,
        "fps": round(fps, 2),
        "audio_codec": (astream.get("codec_name") or "").lower() if astream else "",
        "audio_bitrate": _int(astream.get("bit_rate")) if astream else 0,
        "audio_channels": _int(astream.get("channels")) if astream else 0,
        "sample_rate": _int(astream.get("sample_rate")) if astream else 0,
        "animated": is_animated_image(path) if media_class(path) == "image" else False,
        "lossless_webp": is_lossless_webp(path) if path.suffix.lower() == ".webp" else False,
    }
    return info


def _dhash_from_gray_9x8(buf: bytes) -> int:
    """Compute 64-bit horizontal difference hash from a 9x8 (72-byte) grayscale buffer."""
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if buf[offset + col] > buf[offset + col + 1] else 0)
    return bits


def compute_dhash(path: Path, probe: dict[str, Any]) -> list[int]:
    """Compute perceptual dHash(es) using ffmpeg (1 hash for images, up to 5 for videos)."""
    mclass = media_class(path)
    if mclass == "image":
        cmd = [
            "ffmpeg", "-v", "error", "-i", str(path),
            "-frames:v", "1",
            "-vf", "scale=9:8:flags=area,format=gray",
            "-f", "rawvideo", "pipe:1",
        ]
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
        if r.returncode == 0 and len(r.stdout) >= 72:
            return [_dhash_from_gray_9x8(r.stdout[:72])]
        return []

    if mclass == "video":
        dur = probe.get("duration") or 0.0
        if dur <= 0.4:
            cmd = [
                "ffmpeg", "-v", "error", "-i", str(path),
                "-frames:v", "1",
                "-vf", "scale=9:8:flags=area,format=gray",
                "-f", "rawvideo", "pipe:1",
            ]
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
            if r.returncode == 0 and len(r.stdout) >= 72:
                return [_dhash_from_gray_9x8(r.stdout[:72])]
            return []

        # Sample 5 evenly spaced frames in a single fast ffmpeg pass via fps filter
        # Using select/fps on short videos or fast seeking on longer ones
        fracs = [0.15, 0.32, 0.50, 0.68, 0.85]
        hashes: list[int] = []
        for frac in fracs:
            ts = max(0.0, dur * frac)
            cmd = [
                "ffmpeg", "-v", "error",
                "-ss", f"{ts:.3f}",
                "-i", str(path),
                "-frames:v", "1",
                "-vf", "scale=9:8:flags=area,format=gray",
                "-f", "rawvideo", "pipe:1",
            ]
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
            if r.returncode == 0 and len(r.stdout) >= 72:
                hashes.append(_dhash_from_gray_9x8(r.stdout[:72]))
        return hashes

    return []


def hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def inspect_media(path: Path, db: CacheDB, need_dhash: bool = False) -> tuple[str, dict[str, Any], list[int]]:
    cached = db.get_media_cache(path)
    if cached and (not need_dhash or cached["dhash"] or media_class(path) in {"audio", "doc"}):
        return cached["sha256"], cached["probe"], cached["dhash"]
    digest = cached["sha256"] if cached else sha256_file(path)
    probe = cached["probe"] if (cached and cached["probe"]) else ffprobe_media(path)
    dhash = cached["dhash"] if (cached and cached["dhash"]) else (compute_dhash(path, probe) if need_dhash else [])
    db.put_media_cache(path, digest, probe, dhash)
    return digest, probe, dhash


# ---------------------------------------------------------------------------
# Duplicate Detection & Quality Ranking
# ---------------------------------------------------------------------------

@dataclass
class MediaItem:
    path: Path
    sha256: str
    probe: dict[str, Any]
    dhash: list[int] = field(default_factory=list)
    mclass: str = ""
    name_kind: str = ""
    mtime: float = 0.0


def quality_score(item: MediaItem) -> tuple[float, int, float]:
    """Higher tuple = better quality copy to KEEP.

    Tuple: (media_quality_score, name_quality_score, -mtime)
    """
    p = item.probe
    ext = item.path.suffix.lower()
    size = p.get("size") or (item.path.stat().st_size if item.path.exists() else 0)
    name_rank = 2 if item.name_kind == "human" else 0
    # Slight tie-break preference for descriptive longer human names
    if item.name_kind == "human":
        name_rank += min(len(item.path.stem), 120) / 120.0  # type: ignore[assignment]

    if item.mclass == "video":
        w, h = p.get("width", 0), p.get("height", 0)
        pixels = min(w * h, 1920 * 1080)
        res_score = (pixels / (1920 * 1080)) * 2000.0
        has_audio = 1000.0 if p.get("audio_codec") else 0.0
        codec_mult = {
            "av1": 1.5,
            "vp9": 1.35,
            "hevc": 1.35,
            "h265": 1.35,
            "h264": 1.0,
            "vp8": 0.85,
            "mpeg4": 0.7,
        }.get(p.get("video_codec", ""), 0.8)
        dur = max(p.get("duration") or 1.0, 0.5)
        bitrate = p.get("bitrate") or int((size * 8) / dur)
        eff_bpp = (bitrate * codec_mult) / max(pixels * max(p.get("fps") or 24.0, 1.0), 1.0)
        # Diminishing returns above ~0.25 bits/pixel so bloated re-encodes don't dominate
        bitrate_score = min(eff_bpp / 0.25, 1.5) * 400.0
        fps_score = min(p.get("fps") or 0.0, 60.0) * 2.0
        total = has_audio + res_score + bitrate_score + fps_score
        return (round(total, 2), int(name_rank * 100), -item.mtime)

    if item.mclass == "image":
        w, h = p.get("width", 0), p.get("height", 0)
        pixels = min(w * h, 4096 * 4096)
        res_score = (pixels / (1920 * 1080)) * 1000.0
        if ext == ".png" or p.get("lossless_webp"):
            fmt_score = 500.0
        elif ext == ".webp":
            fmt_score = 120.0
        elif ext in {".jpg", ".jpeg"}:
            fmt_score = 80.0
        else:
            fmt_score = 50.0
        bpp = (size * 8) / max(w * h, 1)
        bpp_score = min(bpp / 3.0, 1.5) * 200.0
        total = res_score + fmt_score + bpp_score
        return (round(total, 2), int(name_rank * 100), -item.mtime)

    if item.mclass == "audio":
        codec = p.get("video_codec") or p.get("audio_codec") or ext.lstrip(".")
        lossless = 1000.0 if ext in {".flac", ".wav"} else 0.0
        codec_mult = {"opus": 1.5, "aac": 1.25, "vorbis": 1.2, "mp3": 1.0}.get(p.get("audio_codec", ""), 1.0)
        dur = max(p.get("duration") or 1.0, 0.5)
        br = p.get("audio_bitrate") or p.get("bitrate") or int((size * 8) / dur)
        br_score = min((br * codec_mult) / 320_000, 1.5) * 500.0
        sr_score = min((p.get("sample_rate") or 0) / 48000.0, 1.0) * 100.0
        return (round(lossless + br_score + sr_score, 2), int(name_rank * 100), -item.mtime)

    return (float(size), int(name_rank * 100), -item.mtime)


def _format_item_brief(item: MediaItem) -> str:
    p = item.probe
    sz_mb = (p.get("size") or 0) / (1024 * 1024)
    sz_str = f"{sz_mb:.2f}MB" if sz_mb >= 1 else f"{(p.get('size') or 0) / 1024:.0f}KB"
    if item.mclass == "video":
        vc = p.get("video_codec") or "?"
        ac = p.get("audio_codec") or "no-audio"
        br = int((p.get("bitrate") or 0) / 1000)
        return f"{item.path.suffix.lower()} {vc}/{ac} {p.get('width',0)}x{p.get('height',0)} {br}kbps {sz_str}"
    if item.mclass == "image":
        tag = "anim" if p.get("animated") else ("lossless" if (item.path.suffix.lower() == ".png" or p.get("lossless_webp")) else "lossy")
        return f"{item.path.suffix.lower()} {tag} {p.get('width',0)}x{p.get('height',0)} {sz_str}"
    if item.mclass == "audio":
        ac = p.get("audio_codec") or item.path.suffix.lstrip(".")
        br = int((p.get("audio_bitrate") or p.get("bitrate") or 0) / 1000)
        return f"{item.path.suffix.lower()} {ac} {br}kbps {sz_str}"
    return sz_str


def _is_perceptual_match(a: MediaItem, b: MediaItem) -> bool:
    if a.mclass != b.mclass:
        return False
    if not a.dhash or not b.dhash:
        return False

    pa, pb = a.probe, b.probe
    # Never merge animated and static images
    if a.mclass == "image" and bool(pa.get("animated")) != bool(pb.get("animated")):
        return False

    # Aspect ratio sanity check
    wa, ha = pa.get("width", 0), pa.get("height", 0)
    wb, hb = pb.get("width", 0), pb.get("height", 0)
    if wa and ha and wb and hb:
        ara = wa / ha
        arb = wb / hb
        if abs(ara - arb) / max(ara, arb) > 0.08:
            return False

    if a.mclass == "image":
        return hamming_distance(a.dhash[0], b.dhash[0]) <= 4

    if a.mclass == "video":
        da, db_dur = pa.get("duration", 0.0), pb.get("duration", 0.0)
        if da > 0 and db_dur > 0:
            tol = max(1.0, 0.03 * max(da, db_dur))
            if abs(da - db_dur) > tol:
                return False
        n = min(len(a.dhash), len(b.dhash))
        if n == 0:
            return False
        dists = sorted(hamming_distance(a.dhash[i], b.dhash[i]) for i in range(n))
        median = dists[n // 2]
        return median <= 5 and max(dists) <= 10

    return False


def _normalize_stem_key(path: Path) -> str:
    stem = unicodedata.normalize("NFKC", path.stem).lower()
    stem = re.sub(r"[\s_\-]+", " ", stem).strip()
    return stem


def find_duplicate_groups(items: list[MediaItem], include_perceptual: bool = True) -> list[tuple[str, list[MediaItem]]]:
    """Return list of (reason, group_of_items) with union-find merging."""
    n = len(items)
    parent = list(range(n))
    reasons: dict[int, str] = {}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int, reason: str) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx
            reasons[rx] = reasons.get(rx) or reason

    # 1. Exact SHA-256
    by_sha: dict[str, list[int]] = collections.defaultdict(list)
    for idx, it in enumerate(items):
        by_sha[it.sha256].append(idx)
    for idxs in by_sha.values():
        if len(idxs) > 1:
            for j in idxs[1:]:
                union(idxs[0], j, "exact-sha256")

    # 2. Same embedded [source_id] within same media class & animation state (and compatible duration)
    by_bid: dict[tuple[str, bool, str], list[int]] = collections.defaultdict(list)
    for idx, it in enumerate(items):
        m = _RE_BRACKET_ID.search(it.path.stem)
        if m:
            key = (it.mclass, bool(it.probe.get("animated")), m.group(1))
            by_bid[key].append(idx)
    for idxs in by_bid.values():
        if len(idxs) > 1:
            for i in range(len(idxs)):
                for j in range(i + 1, len(idxs)):
                    ia, ib = items[idxs[i]], items[idxs[j]]
                    da, db_dur = ia.probe.get("duration", 0.0), ib.probe.get("duration", 0.0)
                    if da > 0 and db_dur > 0 and abs(da - db_dur) > max(2.0, 0.08 * max(da, db_dur)):
                        continue
                    union(idxs[i], idxs[j], "same-source-id")

    # 3. Same normalized stem within same media class & animation state
    by_stem: dict[tuple[str, bool, str], list[int]] = collections.defaultdict(list)
    for idx, it in enumerate(items):
        key = (it.mclass, bool(it.probe.get("animated")), _normalize_stem_key(it.path))
        by_stem[key].append(idx)
    for idxs in by_stem.values():
        if len(idxs) > 1:
            # Verify duration proximity for videos so two unrelated "video.mp4"/"video.mov" don't merge!
            for i in range(len(idxs)):
                for j in range(i + 1, len(idxs)):
                    ia, ib = items[idxs[i]], items[idxs[j]]
                    if ia.mclass == "video":
                        da, db_dur = ia.probe.get("duration", 0.0), ib.probe.get("duration", 0.0)
                        if da > 0 and db_dur > 0 and abs(da - db_dur) > max(1.5, 0.05 * max(da, db_dur)):
                            continue
                    if ia.dhash and ib.dhash and not _is_perceptual_match(ia, ib):
                        continue
                    union(idxs[i], idxs[j], "same-stem-reencode")

    # 4. Perceptual dHash matching (bucketed via 4x16-bit bands for O(N) lookup instead of O(N^2)!)
    if include_perceptual:
        # 4 bands of 16 bits from the first dHash: pigeonhole guarantees Hamming <= 3 matches >= 1 band;
        # for Hamming <= 5 we also bucket 8x8-bit bands on videos/images grouped by media class.
        buckets: dict[tuple[str, bool, int, int], list[int]] = collections.defaultdict(list)
        for idx, it in enumerate(items):
            if not it.dhash:
                continue
            h0 = it.dhash[0]
            anim = bool(it.probe.get("animated"))
            for band in range(8):
                val = (h0 >> (band * 8)) & 0xFF
                buckets[(it.mclass, anim, band, val)].append(idx)

        seen_pairs: set[tuple[int, int]] = set()
        for idxs in buckets.values():
            if len(idxs) < 2 or len(idxs) > 250:
                continue
            for i in range(len(idxs)):
                for j in range(i + 1, len(idxs)):
                    a, b = idxs[i], idxs[j]
                    if a > b:
                        a, b = b, a
                    if (a, b) in seen_pairs or find(a) == find(b):
                        continue
                    seen_pairs.add((a, b))
                    if _is_perceptual_match(items[a], items[b]):
                        union(a, b, "perceptual-reencode")

    groups_map: dict[int, list[MediaItem]] = collections.defaultdict(list)
    for idx, it in enumerate(items):
        groups_map[find(idx)].append(it)

    result: list[tuple[str, list[MediaItem]]] = []
    for root, grp in groups_map.items():
        if len(grp) > 1:
            grp.sort(key=quality_score, reverse=True)
            result.append((reasons.get(root, "duplicate"), grp))
    return result


def run_dedupe(
    target_dir: Path,
    db: CacheDB,
    recursive: bool,
    patterns: list[str],
    apply: bool,
    quarantine: bool,
    workers: int,
) -> int:
    files = discover_files(target_dir, recursive, patterns)
    if not files:
        print("No eligible media files found.")
        return 0

    print(f"[dedupe] Inspecting & fingerprinting {len(files)} files...")
    items: list[MediaItem] = []
    lock = threading.Lock()
    done = 0

    def _work(p: Path) -> MediaItem | None:
        nonlocal done
        if _STOP_EVENT.is_set():
            return None
        try:
            st = p.stat()
            sha, probe, dhash = inspect_media(p, db, need_dhash=True)
            it = MediaItem(
                path=p,
                sha256=sha,
                probe=probe,
                dhash=dhash,
                mclass=media_class(p),
                name_kind=classify_filename(p.name),
                mtime=st.st_mtime,
            )
        except OSError:
            return None
        with lock:
            done += 1
            if done % 200 == 0 or done == len(files):
                print(f"  fingerprinted {done}/{len(files)}", file=sys.stderr)
        return it

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for res in ex.map(_work, files):
            if res is not None:
                items.append(res)

    groups = find_duplicate_groups(items, include_perceptual=True)
    if not groups:
        print("[dedupe] No duplicates found.")
        return 0

    total_losers = sum(len(g) - 1 for _, g in groups)
    reclaimed = 0
    print(f"[dedupe] Found {len(groups)} duplicate group(s) ({total_losers} redundant file(s)):")
    quarantine_dir = target_dir / DUPLICATES_DIRNAME

    for idx, (reason, grp) in enumerate(groups, 1):
        winner = grp[0]
        losers = grp[1:]
        # If winner has a scraped name but a loser had a human name, preserve the human name onto winner!
        better_name_loser = next((x for x in losers if x.name_kind == "human"), None) if winner.name_kind != "human" else None
        print(f"\n  Group {idx} ({reason}):")
        print(f"    KEEP   [{_format_item_brief(winner)}]  {winner.path.name}")
        for loser in losers:
            reclaimed += loser.probe.get("size") or 0
            verb = "MOVE  " if quarantine else "DELETE"
            print(f"    {verb} [{_format_item_brief(loser)}]  {loser.path.name}")

        if not apply:
            if better_name_loser:
                print(f"    NOTE   would adopt human name stem from: {better_name_loser.path.name}")
            continue

        # Delete or quarantine losers first
        for loser in losers:
            if not loser.path.exists():
                continue
            if quarantine:
                quarantine_dir.mkdir(parents=True, exist_ok=True)
                dest = _unique_target_path(quarantine_dir / loser.path.name)
                shutil.move(str(loser.path), str(dest))
                db.record_history(loser.sha256, loser.path, dest, "quarantine_dupe")
            else:
                loser.path.unlink()
            if loser.sha256 != winner.sha256:
                db.delete_file(loser.sha256)

        # Carry over better human-readable stem if winner had scraped name
        if better_name_loser and winner.path.exists():
            new_path = _unique_target_path(winner.path.with_name(better_name_loser.path.stem + winner.path.suffix))
            if new_path != winner.path:
                winner.path.rename(new_path)
                db.record_history(winner.sha256, winner.path, new_path, "adopt_dupe_name")
                existing_winner = db.get_file(winner.sha256)
                if existing_winner:
                    db.update_status_and_path(winner.sha256, existing_winner["status"], new_path)
                print(f"    ADOPTED NAME -> {new_path.name}")

    mode_str = "Reclaimed" if apply else "Would reclaim"
    print(f"\n[dedupe] {mode_str} {reclaimed / (1024 * 1024):.1f} MB across {total_losers} file(s).")
    if not apply:
        print("[dedupe] Dry-run only. Re-run with --apply to delete losers (or --apply --quarantine to move to _duplicates/).")
    return total_losers


# ---------------------------------------------------------------------------
# Codec Normalization (Signal / iOS / Android Universal Shareability)
# ---------------------------------------------------------------------------

def plan_transcode(path: Path, probe: dict[str, Any], convert_webp: bool = True) -> tuple[str, str] | None:
    """Return (mode, target_ext) if file should be normalized, else None.

    Modes:
      - 'video_remux': lossless remux to .mp4 with +faststart
      - 'video_audio_only': copy h264 video, transcode audio to aac in .mp4
      - 'video_full': transcode video to h264 yuv420p + aac in .mp4
      - 'audio_mp3': transcode unpopular audio codec to .mp3
      - 'image_png': convert lossless/alpha image to .png
      - 'image_jpg': convert lossy unpopular image to .jpg
      - 'anim_webp_mp4': convert animated webp to universal h264 .mp4
    """
    ext = path.suffix.lower()
    mclass = media_class(path)

    if mclass == "video":
        vc = probe.get("video_codec", "")
        pf = probe.get("pix_fmt", "")
        ac = probe.get("audio_codec", "")
        if not vc:
            # Audio-only track inside a video container (e.g. opus-only .webm)
            return ("audio_mp3", ".mp3") if ac else None
        video_ok = vc in UNIVERSAL_VIDEO_CODECS and pf in UNIVERSAL_PIX_FMTS
        audio_ok = ac in UNIVERSAL_VIDEO_AUDIO_CODECS
        if ext == ".mp4" and video_ok and audio_ok:
            return None
        if video_ok and audio_ok:
            return ("video_remux", ".mp4")
        if video_ok and not audio_ok:
            return ("video_audio_only", ".mp4")
        return ("video_full", ".mp4")

    if mclass == "audio":
        if ext in UNPOPULAR_AUDIO_EXTS:
            return ("audio_mp3", ".mp3")
        return None

    if mclass == "image":
        if ext == ".webp":
            if not convert_webp:
                return None
            if probe.get("animated"):
                return ("anim_webp_mp4", ".mp4")
            return ("image_png", ".png") if probe.get("lossless_webp") else ("image_jpg", ".jpg")
        if ext in UNPOPULAR_IMAGE_EXTS:
            return ("image_png", ".png") if ext in {".bmp", ".tiff", ".tif"} else ("image_jpg", ".jpg")
        return None

    return None


ENCODER_FFMPEG_MAP = {
    "cpu": "libx264",
    "nvenc": "h264_nvenc",
    "vaapi": "h264_vaapi",
    "qsv": "h264_qsv",
}

DEFAULT_ENCODER_QUALITY = {
    "cpu": 25,
    "nvenc": 30,
    "vaapi": 28,
    "qsv": 28,
}


@dataclass
class TranscodeOptions:
    encoder: str
    quality: int | None = None
    use_maxrate: bool = True
    max_height: int | None = None
    convert_webp: bool = True
    ffmpeg_threads: int | None = None


def verify_encoder(encoder: str) -> None:
    ff_name = ENCODER_FFMPEG_MAP.get(encoder)
    if not ff_name:
        print(f"Error: unknown encoder {encoder!r}", file=sys.stderr)
        sys.exit(1)
    r = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
    )
    if r.returncode != 0 or ff_name not in r.stdout:
        print(f"Error: ffmpeg does not have encoder '{ff_name}' available for --encoder {encoder}", file=sys.stderr)
        sys.exit(1)


def _compute_video_maxrate(probe: dict[str, Any]) -> int | None:
    """Compute a source-aware H.264 maxrate cap (bps) to prevent runaway bloat on grainy AV1/VP9 clips."""
    dur = probe.get("duration") or 0.0
    size = probe.get("size") or 0
    tot_br = probe.get("bitrate") or (int((size * 8) / dur) if dur > 0.2 and size > 0 else 0)
    if tot_br <= 0:
        return None
    audio_br = probe.get("audio_bitrate") or (96_000 if probe.get("audio_codec") else 0)
    src_video_br = max(tot_br - audio_br, int(tot_br * 0.72))
    vc = probe.get("video_codec", "")
    mult = 1.25 if vc in {"av1", "vp9", "hevc", "h265"} else 1.05
    return max(350_000, min(6_000_000, int(src_video_br * mult)))


def _build_audio_encoder_args(probe: dict[str, Any]) -> list[str]:
    """Match source channel count (mono stays mono) and cap AAC bitrate cleanly."""
    ch = probe.get("audio_channels") or 2
    out_ch = 1 if ch == 1 else 2
    src_ab = probe.get("audio_bitrate") or 0
    if out_ch == 1:
        ab = "64k"
    elif src_ab > 110_000:
        ab = "128k"
    else:
        ab = "96k"
    return ["-c:a", "aac", "-b:a", ab, "-ac", str(out_ch), "-ar", "48000"]


def _build_video_cmd(
    path: Path,
    tmp_out: Path,
    probe: dict[str, Any],
    opts: TranscodeOptions,
    include_audio: bool,
) -> list[str]:
    q = opts.quality if opts.quality is not None else DEFAULT_ENCODER_QUALITY[opts.encoder]
    filters: list[str] = []
    if opts.max_height and (probe.get("height") or 0) > opts.max_height:
        filters.append(f"scale=-2:'min({opts.max_height},ih)'")
    filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
    if (probe.get("fps") or 0.0) > 120.0:
        filters.append("fps=60")

    vcap = _compute_video_maxrate(probe) if opts.use_maxrate else None
    pre_input: list[str] = []

    if opts.encoder == "cpu":
        vargs = [
            "-c:v", "libx264", "-profile:v", "high", "-level:v", "4.1",
            "-pix_fmt", "yuv420p", "-crf", str(q), "-preset", "slow",
        ]
        if vcap:
            vargs += ["-maxrate", str(vcap), "-bufsize", str(vcap * 2)]
    elif opts.encoder == "nvenc":
        vargs = [
            "-c:v", "h264_nvenc", "-profile:v", "high", "-level:v", "4.1",
            "-pix_fmt", "yuv420p", "-preset", "p7", "-tune", "hq",
            "-rc", "vbr", "-cq", str(q), "-b:v", "0",
            "-rc-lookahead", "32", "-bf", "3", "-spatial-aq", "1", "-temporal-aq", "1",
        ]
        if vcap:
            vargs += ["-maxrate", str(vcap), "-bufsize", str(vcap * 2)]
    elif opts.encoder == "vaapi":
        pre_input = ["-vaapi_device", "/dev/dri/renderD128"]
        filters.append("format=nv12,hwupload")
        vargs = ["-c:v", "h264_vaapi", "-profile:v", "high", "-level", "4.1", "-rc_mode", "CQP", "-qp", str(q)]
    elif opts.encoder == "qsv":
        vargs = [
            "-c:v", "h264_qsv", "-profile:v", "high", "-level:v", "4.1",
            "-pix_fmt", "yuv420p", "-preset", "slower", "-global_quality", str(q),
        ]
        if vcap:
            vargs += ["-maxrate", str(vcap), "-bufsize", str(vcap * 2)]
    else:
        raise ValueError(f"Unsupported encoder: {opts.encoder}")

    cmd = ["ffmpeg", "-y", "-v", "error"] + pre_input + ["-i", str(path), "-map", "0:v:0"]
    if include_audio:
        cmd += ["-map", "0:a:0?"]
    threads = opts.ffmpeg_threads if opts.ffmpeg_threads is not None else _FFMPEG_THREADS
    if threads is not None and threads > 0:
        cmd += ["-threads", str(threads)]
    cmd += ["-vf", ",".join(filters)] + vargs
    if include_audio:
        cmd += _build_audio_encoder_args(probe)
    cmd += ["-movflags", "+faststart", str(tmp_out)]
    return cmd


def _execute_transcode(
    path: Path,
    mode: str,
    target_ext: str,
    probe: dict[str, Any],
    opts: TranscodeOptions,
) -> Path:
    """Transcode path into a temp file, validate it, replace original, and return new Path."""
    tmp_out = path.parent / f".meme-namer-tmp-{os.getpid()}-{threading.get_ident()}{target_ext}"
    try:
        if mode == "video_remux":
            cmd = [
                "ffmpeg", "-y", "-v", "error", "-i", str(path),
                "-map", "0:v:0", "-map", "0:a:0?",
                "-c", "copy", "-movflags", "+faststart",
                str(tmp_out),
            ]
        elif mode == "video_audio_only":
            cmd = [
                "ffmpeg", "-y", "-v", "error", "-i", str(path),
                "-map", "0:v:0", "-map", "0:a:0?",
                "-c:v", "copy",
                *_build_audio_encoder_args(probe),
                "-movflags", "+faststart",
                str(tmp_out),
            ]
        elif mode == "video_full":
            cmd = _build_video_cmd(path, tmp_out, probe, opts, include_audio=True)
        elif mode == "anim_webp_mp4":
            cmd = _build_video_cmd(path, tmp_out, probe, opts, include_audio=False)
        elif mode == "audio_mp3":
            t_args = ["-threads", str(opts.ffmpeg_threads or _FFMPEG_THREADS)] if (opts.ffmpeg_threads or _FFMPEG_THREADS) else []
            cmd = [
                "ffmpeg", "-y", "-v", "error", "-i", str(path),
                *t_args,
                "-vn", "-c:a", "libmp3lame", "-q:a", "3",
                str(tmp_out),
            ]
        elif mode == "image_png":
            cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-frames:v", "1", "-compression_level", "9", str(tmp_out)]
        elif mode == "image_jpg":
            cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-frames:v", "1", "-q:v", "4", str(tmp_out)]
        else:
            raise ValueError(f"Unknown transcode mode: {mode}")

        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
        if r.returncode != 0 or not tmp_out.exists() or tmp_out.stat().st_size == 0:
            raise RuntimeError(f"ffmpeg failed ({mode}): {r.stderr.strip()[:300]}")

        # Validate transcoded output with ffprobe
        out_probe = ffprobe_media(tmp_out)
        if mode.startswith("video") or mode == "anim_webp_mp4":
            if out_probe.get("video_codec") != "h264":
                raise RuntimeError(f"Transcoded output is not h264: {out_probe.get('video_codec')}")
            orig_dur = probe.get("duration") or 0.0
            new_dur = out_probe.get("duration") or 0.0
            if orig_dur > 2.0 and new_dur > 0 and abs(orig_dur - new_dur) > max(2.0, 0.15 * orig_dur):
                raise RuntimeError(f"Duration mismatch after transcode: {orig_dur:.1f}s -> {new_dur:.1f}s")

        # Preserve original mtime
        orig_stat = path.stat()
        os.utime(tmp_out, (orig_stat.st_atime, orig_stat.st_mtime))

        desired = path.with_suffix(target_ext)
        if desired == path:
            # In-place replacement (e.g., VP9 .mp4 -> H264 .mp4)
            os.replace(tmp_out, path)
            return path

        final_path = _unique_target_path(desired)
        os.replace(tmp_out, final_path)
        path.unlink()
        return final_path
    except Exception:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass
        raise


def run_transcode(
    target_dir: Path,
    db: CacheDB,
    recursive: bool,
    patterns: list[str],
    dry_run: bool,
    convert_webp: bool,
    workers: int,
    opts: TranscodeOptions,
) -> int:
    opts.convert_webp = convert_webp
    verify_encoder(opts.encoder)
    files = discover_files(target_dir, recursive, patterns)
    if not files:
        print("No eligible media files found.")
        return 0

    q_eff = opts.quality if opts.quality is not None else DEFAULT_ENCODER_QUALITY[opts.encoder]
    cap_label = "capped" if opts.use_maxrate else "uncapped"
    print(f"[transcode] Checking codecs across {len(files)} files (encoder={opts.encoder}, quality={q_eff}, {cap_label})...")
    todo: list[tuple[Path, str, str, dict[str, Any], str]] = []
    counts: collections.Counter[str] = collections.Counter()

    def _probe_one(p: Path) -> tuple[Path, str, str, dict[str, Any], str] | None:
        if _STOP_EVENT.is_set():
            return None
        sha, probe, _ = inspect_media(p, db, need_dhash=False)
        plan = plan_transcode(p, probe, convert_webp=opts.convert_webp)
        if not plan:
            return None
        return (p, plan[0], plan[1], probe, sha)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for res in ex.map(_probe_one, files):
            if res is not None:
                todo.append(res)
                counts[res[1]] += 1

    if not todo:
        print("[transcode] All files already use universal Signal-friendly codecs.")
        return 0

    summary = ", ".join(f"{k}={v}" for k, v in counts.most_common())
    print(f"[transcode] {len(todo)} file(s) to normalize ({summary}).")
    if dry_run:
        for p, mode, ext, probe, _ in todo[:25]:
            vc = probe.get("video_codec") or probe.get("audio_codec") or p.suffix.lstrip(".")
            print(f"  DRY-RUN [{mode:16s}] {p.name} ({vc}) -> *{ext}")
        if len(todo) > 25:
            print(f"  ... and {len(todo) - 25} more.")
        return len(todo)

    converted = 0
    errors = 0
    bytes_before = 0
    bytes_after = 0
    lock = threading.Lock()

    def _run_one(item: tuple[Path, str, str, dict[str, Any], str]) -> None:
        nonlocal converted, errors, bytes_before, bytes_after
        if _STOP_EVENT.is_set():
            return
        p, mode, ext, probe, old_sha = item
        try:
            old_size = p.stat().st_size
            new_path = _execute_transcode(p, mode, ext, probe, opts=opts)
            new_size = new_path.stat().st_size
            new_sha = sha256_file(new_path)
            new_probe = ffprobe_media(new_path)
            db.put_media_cache(new_path, new_sha, new_probe, [])
            # If the old hash already existed in files cache, carry metadata over to new hash
            old_row = db.get_file(old_sha)
            if old_row and new_sha != old_sha:
                st = new_path.stat()
                rec = dict(old_row)
                rec["sha256"] = new_sha
                rec["current_path"] = str(new_path)
                rec["dir_path"] = str(new_path.parent)
                rec["file_size"] = st.st_size
                rec["mtime"] = st.st_mtime
                db.upsert_file(rec)
                db.delete_file(old_sha)
            pct = ((new_size - old_size) / max(old_size, 1)) * 100.0
            with lock:
                converted += 1
                bytes_before += old_size
                bytes_after += new_size
                print(
                    f"  [{converted}/{len(todo)}] {mode}: {p.name} -> {new_path.name} "
                    f"({old_size/1024:.0f}KB -> {new_size/1024:.0f}KB, {pct:+.1f}%)"
                )
        except Exception as exc:
            with lock:
                errors += 1
                print(f"  [!] Failed {p.name}: {exc}", file=sys.stderr)

    # Cap NVENC concurrent sessions to 3 (consumer GeForce session limit friendly); respect user -j on CPU
    if opts.encoder == "nvenc" and workers > 3:
        print(f"[transcode] Capping NVENC concurrent sessions from {workers} to 3 (consumer GPU session limit).")
        max_enc_workers = 3
    else:
        max_enc_workers = max(1, workers)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_enc_workers) as ex:
        list(ex.map(_run_one, todo))

    delta_pct = ((bytes_after - bytes_before) / max(bytes_before, 1)) * 100.0 if bytes_before else 0.0
    print(
        f"[transcode] Done: {converted} normalized, {errors} failed | "
        f"size: {bytes_before/(1024*1024):.1f}MB -> {bytes_after/(1024*1024):.1f}MB ({delta_pct:+.1f}%)"
    )
    return converted


# ---------------------------------------------------------------------------
# Antigravity (agy) Multimodal Analysis & Searchable Filename Builder
# ---------------------------------------------------------------------------

AGY_BATCH_SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "exact_text": {
                            "type": "string",
                            "description": "All visible text/captions in the meme verbatim.",
                        },
                        "audio_transcript": {
                            "type": "string",
                            "description": "Full verbatim spoken dialogue, lyrics, and notable sound effects (empty for silent images).",
                        },
                        "audio_keywords": {
                            "type": "string",
                            "description": "Most memorable spoken line, song title/artist, or soundbite phrase (empty if silent).",
                        },
                        "characters": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "People, celebrities, fictional characters, animals, or archetypes shown.",
                        },
                        "setting": {
                            "type": "string",
                            "description": "Location, environment, and visual scene.",
                        },
                        "joke_or_template": {
                            "type": "string",
                            "description": "Name of the meme template and concise explanation of the joke/punchline.",
                        },
                        "keywords": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "High-value search keywords, synonyms, objects, emotions, references, and vibes.",
                        },
                    },
                    "required": [
                        "path",
                        "exact_text",
                        "audio_transcript",
                        "audio_keywords",
                        "characters",
                        "setting",
                        "joke_or_template",
                        "keywords",
                    ],
                },
            }
        },
        "required": ["items"],
    },
    separators=(",", ":"),
)


def _make_agy_preview(path: Path) -> Path | None:
    """Create a small H.264/AAC .mp4 preview in cache tmp dir for oversized or non-native media."""
    ext = path.suffix.lower()
    mclass = media_class(path)
    try:
        size = path.stat().st_size
    except OSError:
        return None

    needs_preview = (size > AGY_DIRECT_MAX_BYTES) or (ext not in AGY_NATIVE_EXTS)
    if not needs_preview:
        return None

    tmp_dir = get_tmp_dir()
    tag = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:12]

    if mclass == "video":
        out = tmp_dir / f"preview_{tag}.mp4"
        t_args = ["-threads", str(_FFMPEG_THREADS)] if _FFMPEG_THREADS else []
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(path),
            "-t", "120",
            *t_args,
            "-vf", "scale='min(480,iw)':-2,fps=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "30", "-preset", "veryfast",
            "-c:a", "aac", "-b:a", "64k", "-ac", "1", "-ar", "22050",
            "-movflags", "+faststart",
            str(out),
        ]
    elif mclass == "audio":
        out = tmp_dir / f"preview_{tag}.mp3"
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(path),
            "-t", "180",
            "-vn", "-c:a", "libmp3lame", "-b:a", "64k", "-ac", "1",
            str(out),
        ]
    elif mclass == "image":
        out = tmp_dir / f"preview_{tag}.jpg"
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(path),
            "-frames:v", "1",
            "-vf", "scale='min(1280,iw)':-2",
            "-q:v", "4",
            str(out),
        ]
    else:
        return None

    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    if r.returncode == 0 and out.exists() and out.stat().st_size > 0:
        return out
    return None


def analyze_batch_with_agy(
    batch: list[tuple[Path, str]],
    target_dir: Path,
    model: str,
    effort: str,
) -> dict[Path, dict[str, Any]]:
    """Invoke headless `agy --print --mode plan --json-schema` on a batch of (path, name_kind)."""
    previews: dict[Path, Path] = {}
    read_map: dict[str, Path] = {}
    lines: list[str] = []

    try:
        for orig_path, name_kind in batch:
            preview = _make_agy_preview(orig_path)
            inspect_path = preview if preview else orig_path
            if preview:
                previews[orig_path] = preview
            read_map[str(inspect_path)] = orig_path
            read_map[str(orig_path)] = orig_path
            hint = ""
            if name_kind == "human":
                hint = f" (existing human filename hint: {orig_path.stem!r} — preserve useful context/terms from it)"
            lines.append(f"- {inspect_path}{hint}")

        prompt = (
            "Call read_file in parallel on EVERY file listed below, inspect the visual content, on-screen text, "
            "and audio/music/dialogue (if video/audio), and return JSON matching the schema.\n"
            "Rules:\n"
            "1. Do NOT modify or run commands on any files.\n"
            "2. Set each item's `path` to the exact file path listed below.\n"
            "3. `exact_text`: copy ALL visible captions/subtitles/signs verbatim.\n"
            "4. `audio_transcript`: transcribe spoken dialogue, recognizable song lyrics/title, and notable sound effects.\n"
            "5. `audio_keywords`: concise searchable audio highlight (memorable quote, song title + artist, or soundbite name).\n"
            "6. `characters`, `setting`, `joke_or_template`, `keywords`: be specific and rich with searchable names, "
            "shows/movies/games, locations, meme templates, emotions, and synonyms someone would type to find this meme.\n\n"
            "Files:\n" + "\n".join(lines)
        )

        cmd = [
            "agy",
            "--print", prompt,
            "--model", model,
            "--effort", effort,
            "--mode", "plan",
            "--output-format", "json",
            "--json-schema", AGY_BATCH_SCHEMA,
        ]
        if previews:
            cmd.extend(["--add-dir", str(get_tmp_dir())])

        r = subprocess.run(
            cmd,
            cwd=str(target_dir),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=AGY_TIMEOUT_SECONDS,
        )
        if r.returncode != 0:
            raise RuntimeError(f"agy exited {r.returncode}: {(r.stderr or r.stdout)[:400]}")

        payload = json.loads(r.stdout)
        structured = payload.get("structured_output")
        if not structured and payload.get("response"):
            structured = json.loads(payload["response"])
        if not isinstance(structured, dict) or not isinstance(structured.get("items"), list):
            raise RuntimeError(f"Unexpected agy response structure: {str(payload)[:300]}")

        results: dict[Path, dict[str, Any]] = {}
        for item in structured["items"]:
            raw_p = str(item.get("path", "")).strip()
            orig = read_map.get(raw_p)
            if orig is None:
                # Fallback match by basename if path slightly normalized
                base = Path(raw_p).name
                for k, v in read_map.items():
                    if Path(k).name == base:
                        orig = v
                        break
            if orig is not None:
                results[orig] = item
        return results
    finally:
        for preview in previews.values():
            try:
                preview.unlink()
            except OSError:
                pass


def _clean_text(s: str) -> str:
    s = unicodedata.normalize("NFKC", s)
    s = s.replace("\n", " ").replace("\r", " ").replace("\t", " ")
    s = _RE_ILLEGAL_CHARS.sub(" ", s)
    s = s.replace("'", "'")
    s = _RE_WHITESPACE.sub(" ", s).strip(" .-_")
    return s


def _utf8_truncate_words(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    words = text.split(" ")
    out: list[str] = []
    used = 0
    for w in words:
        w_bytes = len(w.encode("utf-8"))
        sep = 1 if out else 0
        if used + sep + w_bytes > max_bytes:
            if not out:
                # Single very long token: slice cleanly on UTF-8 boundary
                cut = w.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
                return cut.strip(" .,;-_")
            break
        out.append(w)
        used += sep + w_bytes
    return " ".join(out).strip(" .,;-_")


def _filter_novel_words(text: str, seen_tokens: set[str]) -> str:
    """Keep words/phrases from text while dropping words already present in seen_tokens."""
    cleaned = _clean_text(text)
    if not cleaned:
        return ""
    kept: list[str] = []
    novel_count = 0
    for raw_tok in cleaned.split():
        core = re.sub(r"^[^\w]+|[^\w]+$", "", raw_tok, flags=re.UNICODE).lower()
        if not core:
            continue
        if core in seen_tokens:
            continue
        kept.append(raw_tok)
        seen_tokens.add(core)
        novel_count += 1
    if novel_count == 0:
        return ""
    # Strip dangling unbalanced brackets/punctuation left after deduping
    out = " ".join(kept)
    out = re.sub(r"[()\[\]]+", "", out)
    return _RE_WHITESPACE.sub(" ", out).strip(" .,;-_")


def build_searchable_filename(
    analysis: dict[str, Any],
    ext: str,
    existing_human_stem: str | None = None,
    max_stem_bytes: int = TARGET_STEM_BYTES,
) -> str:
    """Pack exact text, audio highlights, characters, setting, joke, and keywords into <=255-byte filename."""
    ext_bytes = len(ext.encode("utf-8"))
    budget = min(max_stem_bytes, MAX_FILENAME_BYTES - ext_bytes - 12)  # reserve room for collision suffix

    seen: set[str] = set()
    segments: list[str] = []

    def _register_tokens(s: str) -> None:
        for tok in re.findall(r"[\w']+", s.lower(), flags=re.UNICODE):
            core = tok.strip("'_")
            if core:
                seen.add(core)

    def _try_add(seg: str, cap: int | None = None) -> None:
        nonlocal budget
        seg = _clean_text(seg)
        if not seg or budget <= 4:
            return
        sep = " - " if segments else ""
        avail = budget - len(sep.encode("utf-8"))
        if avail <= 4:
            return
        limit = min(avail, cap) if cap else avail
        piece = _utf8_truncate_words(seg, limit)
        if not piece:
            return
        segments.append(piece)
        _register_tokens(piece)
        budget -= len(sep.encode("utf-8")) + len(piece.encode("utf-8"))

    # 1. Exact visible text verbatim (highest priority — up to 115 bytes so keywords still fit)
    exact_text = _clean_text(str(analysis.get("exact_text") or ""))
    if exact_text:
        _try_add(exact_text, cap=115)

    # 2. Preserve existing human-written stem terms (so the user never loses a title they know it by)
    if existing_human_stem:
        novel_existing = _filter_novel_words(existing_human_stem, set(seen))
        if novel_existing:
            _try_add(novel_existing, cap=65)

    # 3. Characters / people
    chars = analysis.get("characters") or []
    if isinstance(chars, list):
        char_str = " ".join(_clean_text(str(c)) for c in chars if str(c).strip())
        novel_chars = _filter_novel_words(char_str, set(seen))
        if novel_chars:
            _try_add(novel_chars, cap=55)

    # 4. Audio highlights / transcript snippet
    audio_kw = _clean_text(str(analysis.get("audio_keywords") or ""))
    audio_tr = _clean_text(str(analysis.get("audio_transcript") or ""))
    audio_piece = audio_kw or audio_tr
    if audio_piece:
        novel_audio = _filter_novel_words(audio_piece, set(seen))
        if novel_audio:
            _try_add(novel_audio, cap=65)

    # 5. Joke/template + setting + keywords packed into remaining budget
    kw_list = analysis.get("keywords") or []
    kw_str = " ".join(_clean_text(str(k)) for k in kw_list if str(k).strip()) if isinstance(kw_list, list) else ""
    setting = _clean_text(str(analysis.get("setting") or ""))
    joke = _clean_text(str(analysis.get("joke_or_template") or ""))

    tail_bits: list[str] = []
    for source in (kw_str, setting, joke):
        if not source or budget <= 8:
            continue
        novel = _filter_novel_words(source, seen)
        if novel:
            tail_bits.append(novel)
    if tail_bits:
        _try_add(" ".join(tail_bits))

    stem = " - ".join(segments).strip(" .,;-_")
    if not stem:
        stem = "unnamed meme"
    stem = _utf8_truncate_words(stem, MAX_FILENAME_BYTES - ext_bytes - 12)
    return f"{stem}{ext}"


def _unique_target_path(desired: Path, sha256_hint: str = "") -> Path:
    if not desired.exists():
        return desired
    ext = desired.suffix
    stem = desired.stem
    ext_bytes = len(ext.encode("utf-8"))
    if sha256_hint:
        tag = f" [{sha256_hint[:6]}]"
        base = _utf8_truncate_words(stem, MAX_FILENAME_BYTES - ext_bytes - len(tag.encode("utf-8")))
        cand = desired.with_name(f"{base}{tag}{ext}")
        if not cand.exists():
            return cand
    i = 2
    while True:
        tag = f" ({i})"
        base = _utf8_truncate_words(stem, MAX_FILENAME_BYTES - ext_bytes - len(tag.encode("utf-8")))
        cand = desired.with_name(f"{base}{tag}{ext}")
        if not cand.exists():
            return cand
        i += 1


# ---------------------------------------------------------------------------
# Rename Pipeline & Interactive Approval Reviewer
# ---------------------------------------------------------------------------

def _chunk_batches(items: list[tuple[Path, str, str]], batch_size: int) -> list[list[tuple[Path, str, str]]]:
    """Group small files into batches; keep large videos (>5MB) in smaller batches of 1-2."""
    small: list[tuple[Path, str, str]] = []
    large: list[tuple[Path, str, str]] = []
    for it in items:
        p = it[0]
        try:
            sz = p.stat().st_size
        except OSError:
            sz = 0
        if media_class(p) == "video" and sz > 5 * 1024 * 1024:
            large.append(it)
        else:
            small.append(it)

    batches: list[list[tuple[Path, str, str]]] = []
    bs = max(1, batch_size)
    for i in range(0, len(small), bs):
        batches.append(small[i : i + bs])
    for it in large:
        batches.append([it])
    return batches


def run_rename(
    target_dir: Path,
    db: CacheDB,
    recursive: bool,
    patterns: list[str],
    model: str,
    effort: str,
    workers: int,
    batch_size: int,
    dry_run: bool,
    auto_approve_all: bool,
    limit: int | None,
) -> tuple[int, int, int]:
    """Analyze uncached files with agy, auto-rename scraped files, queue human-named files."""
    files = discover_files(target_dir, recursive, patterns)
    if not files:
        print("No eligible media files found.")
        return (0, 0, 0)

    to_process: list[tuple[Path, str, str]] = []  # (path, sha256, name_kind)
    already_done = 0
    already_pending = 0

    for p in files:
        try:
            sha, _, _ = inspect_media(p, db, need_dhash=False)
        except OSError:
            continue
        existing = db.get_file(sha)
        if existing:
            st = existing["status"]
            if st in {"renamed", "kept"}:
                # Keep current_path synced if user moved/renamed externally
                if existing["current_path"] != str(p):
                    db.update_status_and_path(sha, st, p)
                already_done += 1
                continue
            if st == "pending_approval":
                if existing["current_path"] != str(p):
                    db.update_status_and_path(sha, st, p)
                already_pending += 1
                continue
        kind = classify_filename(p.name)
        to_process.append((p, sha, kind))
        if limit is not None and len(to_process) >= limit:
            break

    print(
        f"[rename] {len(files)} eligible | {already_done} already processed | "
        f"{already_pending} pending approval | {len(to_process)} to analyze with {model} ({effort})"
    )
    if not to_process:
        return (0, already_pending, 0)

    batches = _chunk_batches(to_process, batch_size)
    auto_renamed = 0
    queued_approval = 0
    errors = 0
    processed = 0
    lock = threading.Lock()
    start_ts = time.time()

    def _handle_result(p: Path, sha: str, kind: str, analysis: dict[str, Any]) -> None:
        nonlocal auto_renamed, queued_approval, processed
        existing_hint = p.stem if kind == "human" else None
        proposed = build_searchable_filename(analysis, p.suffix.lower(), existing_human_stem=existing_hint)
        st = p.stat()

        rec = {
            "sha256": sha,
            "original_path": str(p),
            "current_path": str(p),
            "dir_path": str(p.parent),
            "file_size": st.st_size,
            "mtime": st.st_mtime,
            "name_kind": kind,
            "status": "pending_approval",
            "model": model,
            "effort": effort,
            "exact_text": str(analysis.get("exact_text") or ""),
            "audio_transcript": str(analysis.get("audio_transcript") or ""),
            "audio_keywords": str(analysis.get("audio_keywords") or ""),
            "characters": ", ".join(str(x) for x in (analysis.get("characters") or [])),
            "setting": str(analysis.get("setting") or ""),
            "joke_or_template": str(analysis.get("joke_or_template") or ""),
            "keywords": ", ".join(str(x) for x in (analysis.get("keywords") or [])),
            "proposed_name": proposed,
        }

        should_auto = (kind == "scraped") or auto_approve_all
        if should_auto:
            if dry_run:
                with lock:
                    processed += 1
                    auto_renamed += 1
                    print(f"  [{processed}/{len(to_process)}] DRY-RUN AUTO   {p.name}\n      -> {proposed}")
                return
            with lock:
                dest = _unique_target_path(p.with_name(proposed), sha256_hint=sha)
                if dest != p:
                    p.rename(dest)
                    db.record_history(sha, p, dest, "auto_rename")
                rec["current_path"] = str(dest)
                rec["status"] = "renamed"
                db.upsert_file(rec)
                processed += 1
                auto_renamed += 1
                elapsed = max(time.time() - start_ts, 0.1)
                rate = processed / elapsed
                eta = (len(to_process) - processed) / rate if rate > 0 else 0
                print(
                    f"  [{processed}/{len(to_process)} | ETA {eta/60:.1f}m] AUTO   {p.name}\n"
                    f"      -> {dest.name}"
                )
        else:
            if not dry_run:
                db.upsert_file(rec)
            with lock:
                processed += 1
                queued_approval += 1
                tag = "DRY-RUN REVIEW" if dry_run else "QUEUED REVIEW "
                print(f"  [{processed}/{len(to_process)}] {tag} {p.name}\n      ?> {proposed}")

    def _process_batch(batch: list[tuple[Path, str, str]]) -> None:
        nonlocal errors
        if _STOP_EVENT.is_set():
            return
        agy_input = [(p, kind) for p, _, kind in batch]
        results: dict[Path, dict[str, Any]] = {}
        try:
            results = analyze_batch_with_agy(agy_input, target_dir, model, effort)
        except Exception as exc:
            print(f"  [!] Batch call failed ({len(batch)} files): {exc}", file=sys.stderr)

        # Retry any missed items individually once
        for p, sha, kind in batch:
            if _STOP_EVENT.is_set():
                return
            if p not in results:
                try:
                    single = analyze_batch_with_agy([(p, kind)], target_dir, model, effort)
                    if p in single:
                        results[p] = single[p]
                except Exception as exc:
                    with lock:
                        errors += 1
                        print(f"  [!] Failed {p.name}: {exc}", file=sys.stderr)
                    continue
            if p in results:
                try:
                    _handle_result(p, sha, kind, results[p])
                except Exception as exc:
                    with lock:
                        errors += 1
                        print(f"  [!] Rename failed for {p.name}: {exc}", file=sys.stderr)
            else:
                with lock:
                    errors += 1
                    print(f"  [!] No analysis returned for {p.name}", file=sys.stderr)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = [ex.submit(_process_batch, b) for b in batches]
        for f in concurrent.futures.as_completed(futs):
            f.result()

    total_pending = already_pending + queued_approval
    print(
        f"\n[rename] Done: {auto_renamed} auto-renamed, {queued_approval} newly queued for approval "
        f"({total_pending} total pending), {errors} errors."
    )
    return (auto_renamed, total_pending, errors)


def append_ignore_pattern(target_dir: Path, pattern: str) -> None:
    ignore_file = target_dir / IGNORE_FILENAME
    existing = set(load_ignore_patterns(target_dir))
    if pattern in existing:
        return
    with ignore_file.open("a", encoding="utf-8") as fh:
        if ignore_file.exists() and ignore_file.stat().st_size > 0:
            # Ensure newline separation
            pass
        fh.write(f"{pattern}\n")


def run_review(target_dir: Path, db: CacheDB) -> int:
    pending = db.list_pending(target_dir)
    if not pending:
        print("[review] No human-named files pending approval.")
        return 0

    print(f"[review] {len(pending)} human-named file(s) awaiting approval.")
    print("  Commands: [y]es rename | [e]dit | [p]in (keep & add to .meme-namer-ignore) | [k]eep (once) | [s]kip | [A]pprove all | [q]uit\n")
    approved = 0
    approve_all = False

    for idx, row in enumerate(pending, 1):
        cur = Path(row["current_path"])
        if not cur.exists():
            db.update_status_and_path(row["sha256"], "missing", cur)
            continue
        proposed = row["proposed_name"]
        print(f"({idx}/{len(pending)})")
        print(f"  CURRENT : {cur.name}")
        print(f"  PROPOSED: {proposed}")
        if row["exact_text"]:
            print(f"  TEXT    : {row['exact_text'][:140]}")
        if row["audio_keywords"]:
            print(f"  AUDIO   : {row['audio_keywords'][:140]}")

        if approve_all:
            choice = "y"
        else:
            try:
                choice = input("  Action [y/e/p/k/s/A/q] (default y): ").strip() or "y"
            except (EOFError, KeyboardInterrupt):
                print("\n[review] Stopped.")
                break

        if choice == "q":
            break
        if choice == "A":
            approve_all = True
            choice = "y"

        if choice == "y":
            dest = _unique_target_path(cur.with_name(proposed), sha256_hint=row["sha256"])
            if dest != cur:
                cur.rename(dest)
                db.record_history(row["sha256"], cur, dest, "approved_rename")
            db.update_status_and_path(row["sha256"], "renamed", dest, proposed_name=dest.name)
            approved += 1
            print(f"  -> Renamed to: {dest.name}\n")
        elif choice == "e":
            try:
                custom = input(f"  New filename (blank to keep extension {cur.suffix}): ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n[review] Stopped.")
                break
            if not custom:
                print("  -> Skipped.\n")
                continue
            if not custom.lower().endswith(cur.suffix.lower()):
                custom = f"{_clean_text(custom)}{cur.suffix.lower()}"
            else:
                stem_part = _clean_text(Path(custom).stem)
                custom = f"{stem_part}{Path(custom).suffix.lower()}"
            dest = _unique_target_path(cur.with_name(custom), sha256_hint=row["sha256"])
            if dest != cur:
                cur.rename(dest)
                db.record_history(row["sha256"], cur, dest, "edited_rename")
            db.update_status_and_path(row["sha256"], "renamed", dest, proposed_name=dest.name)
            approved += 1
            print(f"  -> Renamed to: {dest.name}\n")
        elif choice == "p":
            append_ignore_pattern(target_dir, cur.name)
            db.update_status_and_path(row["sha256"], "kept", cur)
            print(f"  -> Pinned in {IGNORE_FILENAME} and kept.\n")
        elif choice == "k":
            db.update_status_and_path(row["sha256"], "kept", cur)
            print("  -> Kept original name.\n")
        else:
            print("  -> Skipped (remains pending).\n")

    print(f"[review] Approved {approved} rename(s).")
    return approved


# ---------------------------------------------------------------------------
# Search, Status, Undo, Ignore Commands
# ---------------------------------------------------------------------------

def run_search(db: CacheDB, query: str, limit: int, paths_only: bool) -> int:
    rows = db.search(query, limit=limit)
    if not rows:
        print(f"No cached memes matched: {query!r}")
        return 0
    for r in rows:
        if paths_only:
            print(r["current_path"])
        else:
            print(f"{r['current_path']}")
            if r["exact_text"]:
                print(f"  text : {r['exact_text'][:160]}")
            if r["audio_transcript"]:
                print(f"  audio: {r['audio_transcript'][:160]}")
            if r["characters"]:
                print(f"  chars: {r['characters'][:120]}")
    return len(rows)


def run_undo(db: CacheDB, count: int | None, undo_all: bool, dry_run: bool) -> int:
    limit = None if undo_all else (count or 1)
    rows = db.recent_history(limit=limit)
    if not rows:
        print("Nothing in rename history to undo.")
        return 0
    reverted = 0
    for r in rows:
        old_p = Path(r["old_path"])
        new_p = Path(r["new_path"])
        if not new_p.exists():
            print(f"  [skip] missing: {new_p}")
            continue
        if old_p.exists():
            print(f"  [skip] destination already exists: {old_p}")
            continue
        if dry_run:
            print(f"  DRY-RUN UNDO: {new_p.name} -> {old_p.name}")
            reverted += 1
            continue
        old_p.parent.mkdir(parents=True, exist_ok=True)
        new_p.rename(old_p)
        db.delete_history_row(r["id"])
        db.update_status_and_path(r["sha256"], "pending_approval", old_p)
        print(f"  UNDONE: {new_p.name} -> {old_p.name}")
        reverted += 1
    print(f"[undo] Reverted {reverted} file(s).")
    return reverted


def run_status(target_dir: Path, db: CacheDB, recursive: bool, patterns: list[str]) -> None:
    files = discover_files(target_dir, recursive, patterns)
    scraped = sum(1 for p in files if classify_filename(p.name) == "scraped")
    human = len(files) - scraped
    by_class = collections.Counter(media_class(p) for p in files)
    with db._lock:
        counts = dict(db._conn.execute("SELECT status, COUNT(*) FROM files GROUP BY status").fetchall())
        hist = db._conn.execute("SELECT COUNT(*) FROM rename_history").fetchone()[0]
    print(f"Target dir      : {target_dir} ({'recursive' if recursive else 'top-level only'})")
    print(f"Cache DB        : {db.path}")
    print(f"Ignore patterns : {len(patterns)} ({target_dir / IGNORE_FILENAME})")
    print(f"Eligible files  : {len(files)} (video={by_class['video']}, image={by_class['image']}, audio={by_class['audio']}, doc={by_class['doc']})")
    print(f"Filename split  : {scraped} scraped/gibberish (auto-rename) | {human} human-readable (approval required)")
    print(f"Cache statuses  : {counts or 'empty'}")
    print(f"Undo history    : {hist} recorded rename(s)")


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="meme-namer",
        description="Rename, normalize codecs, deduplicate, and index memes using Antigravity (agy).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--cache-db", type=Path, default=None, help="Override SQLite cache path (default: ~/.cache/meme-namer/cache.db)")
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("dir", nargs="?", type=Path, default=Path("."), help="Target meme directory (default: current dir)")
        p.add_argument("--recursive", action="store_true", help="Recurse into subdirectories (default: top-level only)")

    def _add_throttle_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "-j", "--workers",
            type=int,
            default=None,
            help=f"Parallel workers (default: {DEFAULT_WORKERS}, or 2 with --low-priority)",
        )
        p.add_argument(
            "--low-priority", "--throttle",
            dest="low_priority",
            action="store_true",
            help="Throttle CPU/disk usage for background runs (nice=19, ionice=idle, capped ffmpeg threads, 2 workers unless -j is set)",
        )
        p.add_argument(
            "--nice",
            type=int,
            default=None,
            help="CPU scheduling niceness 0..19 (higher = lower priority; inherited by ffmpeg/agy)",
        )
        p.add_argument(
            "--ionice",
            choices=["none", "best-effort", "idle"],
            default=None,
            help="Disk I/O scheduling class on Linux (idle = only use disk when system is idle)",
        )
        p.add_argument(
            "--ffmpeg-threads",
            type=int,
            default=None,
            help="Max CPU threads per ffmpeg worker (prevents libx264 from saturating all cores)",
        )

    def _add_transcode_flags(p: argparse.ArgumentParser, encoder_required: bool) -> None:
        p.add_argument(
            "--encoder",
            default=None,
            required=encoder_required,
            choices=["cpu", "nvenc", "vaapi", "qsv"],
            help="Hardware encoder for H.264 transcoding (required; no default)",
        )
        p.add_argument(
            "--quality", "--crf",
            dest="quality",
            type=int,
            default=None,
            help="H.264 CRF/CQ quality (lower=higher quality/bigger; default: 25 for cpu, 30 for nvenc, 28 for vaapi/qsv)",
        )
        p.add_argument(
            "--no-maxrate",
            action="store_true",
            help="Disable source-aware bitrate cap (cap prevents grainy AV1/VP9 videos from bloating)",
        )
        p.add_argument(
            "--max-height",
            type=int,
            default=None,
            help="Optional max video height in pixels when transcoding (e.g. 1080)",
        )
        p.add_argument("--keep-webp", action="store_true", help="Keep static .webp images instead of converting to .jpg/.png")

    # run (full pipeline)
    p_run = sub.add_parser("run", help="Run full pipeline: dedupe -> transcode unpopular codecs -> analyze & rename")
    _add_common(p_run)
    p_run.add_argument("--model", default=DEFAULT_MODEL, help=f"Antigravity model ID (default: {DEFAULT_MODEL})")
    p_run.add_argument("--effort", default=DEFAULT_EFFORT, choices=["none", "low", "medium", "high", "xhigh", "max"], help=f"Reasoning effort (default: {DEFAULT_EFFORT})")
    _add_throttle_flags(p_run)
    p_run.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help=f"Files per agy call for small media (default: {DEFAULT_BATCH_SIZE})")
    p_run.add_argument("--dry-run", action="store_true", help="Preview actions without modifying files")
    p_run.add_argument("--skip-dedupe", action="store_true", help="Skip duplicate/re-encode cleanup stage")
    p_run.add_argument("--skip-transcode", action="store_true", help="Skip codec normalization stage")
    _add_transcode_flags(p_run, encoder_required=False)
    p_run.add_argument("--quarantine", action="store_true", help="Move duplicate losers to _duplicates/ instead of deleting")
    p_run.add_argument("--no-review", action="store_true", help="Skip interactive approval prompt at the end of run")
    p_run.add_argument("--auto-approve-all", action="store_true", help="Auto-rename human-named files too without approval")
    p_run.add_argument("--limit", type=int, default=None, help="Max number of new files to analyze with agy in this run")

    # rename only
    p_ren = sub.add_parser("rename", help="Analyze with agy and rename (scraped=auto, human=approval queue)")
    _add_common(p_ren)
    p_ren.add_argument("--model", default=DEFAULT_MODEL, help=f"Antigravity model ID (default: {DEFAULT_MODEL})")
    p_ren.add_argument("--effort", default=DEFAULT_EFFORT, choices=["none", "low", "medium", "high", "xhigh", "max"])
    _add_throttle_flags(p_ren)
    p_ren.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    p_ren.add_argument("--dry-run", action="store_true")
    p_ren.add_argument("--no-review", action="store_true")
    p_ren.add_argument("--auto-approve-all", action="store_true")
    p_ren.add_argument("--limit", type=int, default=None)

    # transcode only
    p_tr = sub.add_parser("transcode", help="Normalize unpopular video/audio/image codecs for universal Signal/mobile playback")
    _add_common(p_tr)
    _add_throttle_flags(p_tr)
    p_tr.add_argument("--dry-run", action="store_true")
    _add_transcode_flags(p_tr, encoder_required=True)

    # dedupe only
    p_dd = sub.add_parser("dedupe", help="Find exact & perceptual re-encode duplicates, keeping highest quality copy")
    _add_common(p_dd)
    _add_throttle_flags(p_dd)
    p_dd.add_argument("--apply", action="store_true", help="Actually delete/quarantine duplicates (default: dry-run report)")
    p_dd.add_argument("--quarantine", action="store_true", help="Move losers to _duplicates/ instead of deleting")

    # review
    p_rev = sub.add_parser("review", help="Interactively approve, edit, or pin pending human-named files")
    p_rev.add_argument("dir", nargs="?", type=Path, default=Path("."), help="Target meme directory")

    # search
    p_sr = sub.add_parser("search", help="Full-text search cached meme text, transcripts, characters, and keywords")
    p_sr.add_argument("query", nargs="+", help="Search query terms")
    p_sr.add_argument("-n", "--limit", type=int, default=25, help="Max results (default: 25)")
    p_sr.add_argument("--paths-only", action="store_true", help="Print matching file paths only (great for piping to fzf)")

    # ignore
    p_ig = sub.add_parser("ignore", help=f"Add file(s) or glob pattern(s) to {IGNORE_FILENAME}")
    p_ig.add_argument("patterns", nargs="+", help="Filename(s) or glob pattern(s) to ignore")
    p_ig.add_argument("-d", "--dir", type=Path, default=Path("."), help="Directory containing the ignore file")

    # undo
    p_un = sub.add_parser("undo", help="Revert recorded renames from cache history")
    p_un.add_argument("--last", type=int, default=1, help="Number of most recent renames to revert (default: 1)")
    p_un.add_argument("--all", action="store_true", dest="undo_all", help="Revert all recorded renames")
    p_un.add_argument("--dry-run", action="store_true")

    # status
    p_st = sub.add_parser("status", help="Show folder breakdown, codec/classifier counts, and cache stats")
    _add_common(p_st)

    return parser


def main(argv: list[str] | None = None) -> int:
    _install_signal_handlers()
    parser = build_parser()
    args = parser.parse_args(argv)
    db = CacheDB(args.cache_db)

    try:
        if args.command == "search":
            run_search(db, " ".join(args.query), limit=args.limit, paths_only=args.paths_only)
            return 0

        if args.command == "undo":
            run_undo(db, count=args.last, undo_all=args.undo_all, dry_run=args.dry_run)
            return 0

        if args.command == "ignore":
            tdir = args.dir.resolve()
            for pat in args.patterns:
                append_ignore_pattern(tdir, pat)
                print(f"Added to {tdir / IGNORE_FILENAME}: {pat}")
            return 0

        target_dir = args.dir.resolve()
        if not target_dir.is_dir():
            print(f"Error: directory does not exist: {target_dir}", file=sys.stderr)
            return 1

        if args.command == "run" and not args.skip_transcode and not args.encoder:
            parser.error("--encoder is required unless --skip-transcode is set (choose from: cpu, nvenc, vaapi, qsv)")

        patterns = load_ignore_patterns(target_dir)

        # Resolve throttling options for worker-bearing commands
        workers = getattr(args, "workers", None)
        low_prio = getattr(args, "low_priority", False)
        nice_level = getattr(args, "nice", None)
        ionice_mode = getattr(args, "ionice", None)
        ffmpeg_threads = getattr(args, "ffmpeg_threads", None)
        if args.command in {"run", "rename", "transcode", "dedupe"}:
            if low_prio:
                if nice_level is None:
                    nice_level = 19
                if ionice_mode is None:
                    ionice_mode = "idle"
                if ffmpeg_threads is None:
                    ffmpeg_threads = max(1, (os.cpu_count() or 4) // 5)
                if workers is None:
                    workers = 2
            elif workers is None:
                workers = DEFAULT_WORKERS
            apply_process_throttling(nice_level, ionice_mode, ffmpeg_threads, workers)

        if args.command == "status":
            run_status(target_dir, db, args.recursive, patterns)
            return 0

        if args.command == "dedupe":
            require_binaries("ffmpeg", "ffprobe")
            run_dedupe(
                target_dir, db, args.recursive, patterns,
                apply=args.apply, quarantine=args.quarantine, workers=workers,
            )
            return 0

        if args.command == "transcode":
            require_binaries("ffmpeg", "ffprobe")
            topts = TranscodeOptions(
                encoder=args.encoder,
                quality=args.quality,
                use_maxrate=not args.no_maxrate,
                max_height=args.max_height,
                convert_webp=not args.keep_webp,
                ffmpeg_threads=ffmpeg_threads,
            )
            run_transcode(
                target_dir, db, args.recursive, patterns,
                dry_run=args.dry_run, convert_webp=not args.keep_webp, workers=workers,
                opts=topts,
            )
            return 0

        if args.command == "review":
            run_review(target_dir, db)
            return 0

        if args.command == "rename":
            require_binaries("agy", "ffmpeg", "ffprobe")
            _, pending, _ = run_rename(
                target_dir, db, args.recursive, patterns,
                model=args.model, effort=args.effort,
                workers=workers, batch_size=args.batch_size,
                dry_run=args.dry_run, auto_approve_all=args.auto_approve_all,
                limit=args.limit,
            )
            if not args.dry_run and not args.no_review and pending > 0 and sys.stdin.isatty() and not _STOP_EVENT.is_set():
                print()
                run_review(target_dir, db)
            return 0

        if args.command == "run":
            require_binaries("agy", "ffmpeg", "ffprobe")
            if not args.skip_dedupe and not _STOP_EVENT.is_set():
                run_dedupe(
                    target_dir, db, args.recursive, patterns,
                    apply=not args.dry_run, quarantine=args.quarantine, workers=workers,
                )
            if not args.skip_transcode and not _STOP_EVENT.is_set():
                topts = TranscodeOptions(
                    encoder=args.encoder,
                    quality=args.quality,
                    use_maxrate=not args.no_maxrate,
                    max_height=args.max_height,
                    convert_webp=not args.keep_webp,
                    ffmpeg_threads=ffmpeg_threads,
                )
                run_transcode(
                    target_dir, db, args.recursive, patterns,
                    dry_run=args.dry_run, convert_webp=not args.keep_webp, workers=workers,
                    opts=topts,
                )
            if not _STOP_EVENT.is_set():
                _, pending, _ = run_rename(
                    target_dir, db, args.recursive, patterns,
                    model=args.model, effort=args.effort,
                    workers=workers, batch_size=args.batch_size,
                    dry_run=args.dry_run, auto_approve_all=args.auto_approve_all,
                    limit=args.limit,
                )
                if not args.dry_run and not args.no_review and pending > 0 and sys.stdin.isatty() and not _STOP_EVENT.is_set():
                    print()
                    run_review(target_dir, db)
            return 0

        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
