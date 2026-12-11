# Cache, Search, Status & Undo

All persistent state lives in a deletable SQLite database managed by `CacheDB` in `meme_namer/cache.py` (with `run_search`, `run_status`, and `run_undo` in `meme_namer/cli.py`).

## Cache Location & Temp Directory

- Cache dir: `$XDG_CACHE_HOME/meme-namer` if `$XDG_CACHE_HOME` is set, else `~/.cache/meme-namer`.
- Default DB path: `<cache_dir>/cache.db` (overridable with `--cache-db`).
- Temporary files (previews, dedupe PNG comparison frames): `<cache_dir>/tmp`.
- Deleting `~/.cache/meme-namer` resets metadata, cached AI verdicts, and undo history cleanly without affecting `.meme-namer-ignore`.

## SQLite Schema & Concurrency

`CacheDB` opens one connection with `check_same_thread=False`, `timeout=30.0`, `PRAGMA journal_mode = WAL`, `PRAGMA synchronous = NORMAL`, `PRAGMA busy_timeout = 30000`, serialized via `self._lock` (`threading.Lock`).

Tables (`SCHEMA_SQL`):
1. **`files`** (`sha256 PRIMARY KEY`): `original_path`, `current_path`, `dir_path`, `file_size`, `mtime`, `name_kind`, `status` (`renamed`, `pending_approval`, `kept`, `missing`), `model`, `effort`, `exact_text`, `audio_transcript`, `audio_keywords`, `characters`, `setting`, `joke_or_template`, `keywords`, `proposed_name`, `created_at`, `updated_at`. Indexed on `current_path`, `status`, and `dir_path`.
2. **`files_fts`** (FTS5 virtual table, `unicode61 remove_diacritics 2`): mirrors `sha256` (unindexed), `current_path`, `original_path`, `exact_text`, `audio_transcript`, `characters`, `setting`, `joke_or_template`, and `keywords`. Synchronized on `upsert_file`, `update_status_and_path`, and `delete_file`.
3. **`media_cache`** (`path PRIMARY KEY`): caches `file_size`, `mtime`, `sha256`, `probe_json`, `dhash_json`. Invalidated automatically when `file_size` differs or `abs(mtime - current_mtime) >= 0.01`.
   - `load_media_cache_for_dir(target_dir, recursive)` bulk-loads a directory in a single indexed B-tree range query (`path >= '<dir>/' AND path < '<dir>0'`), avoiding SQL `LIKE` wildcard issues and per-file locking.
   - `put_media_cache_batch(rows)` writes upserts in a single `executemany` transaction.
4. **`rename_history`** (`id AUTOINCREMENT`): `sha256`, `old_path`, `new_path`, `action` (`auto_rename`, `approved_rename`, `edited_rename`, `reanalyze_rename`, `quarantine_dupe`, `adopt_dupe_name`), `created_at`.
5. **`dedupe_decisions`** (`group_key PRIMARY KEY`): `model`, `effort`, `decision_json`, `created_at` (see [deduplication.md](deduplication.md)).

## `search`, `status`, and `undo`

- **`run_search`**: extracts `\w+` tokens and runs an FTS5 prefix `AND` query ranked by `bm25(files_fts)`, falling back to `LIKE` across text columns on `sqlite3.OperationalError`. `--paths-only` prints bare paths (for piping to `fzf`).
- **`run_status`**: scans the target directory (respecting `--recursive` and ignore patterns) and prints eligible file breakdown by media class, scraped vs. human count, global `files` status counts, and total `rename_history` entries.
- **`run_undo`**: reads the latest N rows (or all with `--all`) from `rename_history` in reverse ID order, skips missing sources or existing destinations, renames `new_path` back to `old_path`, deletes the history row, and resets the file's status in `files` to `pending_approval`.
