"""Deletable SQLite + FTS5 cache for media probes, AI analyses, dedupe verdicts, and undo history."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from . import get_cache_db_path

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

CREATE TABLE IF NOT EXISTS dedupe_decisions (
    group_key TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    effort TEXT NOT NULL,
    decision_json TEXT NOT NULL,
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

    def load_media_cache_for_dir(self, target_dir: Path, recursive: bool) -> dict[str, tuple[int, float, str, str, str]]:
        """Bulk-load media_cache rows for a directory in a single indexed range query."""
        base = str(target_dir).rstrip("/")
        prefix = base + "/"
        upper = base + "0"  # ASCII 47 ('/') + 1 == 48 ('0')
        with self._lock:
            rows = self._conn.execute(
                "SELECT path, file_size, mtime, sha256, probe_json, dhash_json "
                "FROM media_cache WHERE path >= ? AND path < ?",
                (prefix, upper),
            ).fetchall()
        out: dict[str, tuple[int, float, str, str, str]] = {}
        for r in rows:
            p = r["path"]
            if not recursive and "/" in p[len(prefix):]:
                continue
            out[p] = (r["file_size"], r["mtime"], r["sha256"], r["probe_json"], r["dhash_json"])
        return out

    def put_media_cache_batch(
        self,
        rows: list[tuple[str, int, float, str, str, str]],
    ) -> None:
        """Write a batch of media_cache entries in a single transaction."""
        if not rows:
            return
        with self._lock:
            self._conn.executemany(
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
                rows,
            )
            self._conn.commit()

    def get_dedupe_decision(self, group_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT decision_json FROM dedupe_decisions WHERE group_key = ?",
                (group_key,),
            ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row["decision_json"])
            return data if isinstance(data, dict) else None
        except json.JSONDecodeError:
            return None

    def put_dedupe_decision(
        self, group_key: str, model: str, effort: str, decision: dict[str, Any]
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO dedupe_decisions(group_key, model, effort, decision_json, created_at)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(group_key) DO UPDATE SET
                    model = excluded.model,
                    effort = excluded.effort,
                    decision_json = excluded.decision_json,
                    created_at = excluded.created_at
                """,
                (group_key, model, effort, json.dumps(decision), time.time()),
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
        clean = query.strip()
        if not clean:
            return []
        tokens = re.findall(r"[\w]+", clean, flags=re.UNICODE)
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

    def status_summary(self) -> tuple[dict[str, int], int]:
        with self._lock:
            counts = dict(self._conn.execute("SELECT status, COUNT(*) FROM files GROUP BY status").fetchall())
            hist = self._conn.execute("SELECT COUNT(*) FROM rename_history").fetchone()[0]
        return counts, hist
