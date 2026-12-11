# AI Renaming & Interactive Review

Multimodal meme analysis, filename construction, and interactive approval live in `meme_namer/rename.py` (`analyze_batch_with_agy()`, `build_searchable_filename()`, `run_rename()`, `run_review()`).

## Multimodal Analysis via `agy`

- Defaults: `DEFAULT_MODEL = "gemini-4-neon-low"`, `DEFAULT_EFFORT = "low"`, `DEFAULT_BATCH_SIZE = 4`, `AGY_TIMEOUT_SECONDS = 240`.
- `run_rename()` skips files whose SHA-256 already exists in `files` with status `renamed`, `kept`, or `pending_approval` (syncing `current_path` if moved externally) and stops after `--limit N` uncached files if set.
  - `--reanalyze {filename,full}` targets all already-analyzed files (both `renamed` and `pending_approval`, skipping `kept` and uncached files):
    - `filename`: fast text-only `audit_filenames_with_agy()` pass in batches of 25 (`AUDIT_BATCH_SIZE`, `AGY_AUDIT_SCHEMA`) auditing `current_path.name` for `renamed` files and `proposed_name` for `pending_approval` files, then running fresh multimodal re-analysis only on flagged violators (`--dry-run` stops after reporting violations).
    - `full`: runs fresh multimodal re-analysis on every `renamed` and `pending_approval` file from scratch.
    - For `renamed` files, re-analysis passes the pre-rename `original_path` filename as `existing_filename`, applies the updated rename directly on disk, and records `reanalyze_rename` in `rename_history`. For `pending_approval` files, it refreshes `proposed_name` (still `pending_approval` if Gemini classifies `existing_filename` as human-written, or auto-renaming directly if Gemini classifies it as scraped/non-human or `--auto-approve-all` is set).
- **Batching (`_chunk_batches`)**: small files are grouped into batches of `--batch-size`; videos > 5 MiB run solo (batch size 1). Batches execute across `workers` threads.
- **Previews (`_make_agy_preview`)**: generated in `<cache_dir>/tmp` only when `size > 15 MiB` (`AGY_DIRECT_MAX_BYTES`) or suffix is not in `AGY_NATIVE_EXTS` (`.jpg`, `.jpeg`, `.png`, `.webp`, `.gif`, `.mp4`, `.mp3`, `.wav`, `.pdf`):
  - Video: up to 120s, max 480px wide, 2 fps, `libx264` CRF 30 `veryfast`, 64k mono AAC @ 22050 Hz (`.mp4`, `timeout=120`).
  - Audio: up to 180s, 64k mono MP3 (`.mp3`, `timeout=120`).
  - Image: 1 frame, max 1280px wide, JPEG `-q:v 4` (`.jpg`, `timeout=120`).
  - Temp previews are always unlinked in `finally:`.
- **Subprocess call**: invokes `agy --print <prompt> --model <model> --effort <effort> --mode plan --output-format json --json-schema AGY_BATCH_SCHEMA` (adding `--add-dir <tmp_dir>` when previews exist, `cwd=target_dir`, `timeout=240`), passing each file's `existing_filename` (or pre-rename `original_path` name during `--reanalyze`).
- **Schema (`AGY_BATCH_SCHEMA`)**: returns `{items: [{path, is_human_filename, useful_filename_terms, exact_text, audio_transcript, audio_keywords, characters[], setting, joke_or_template, keywords[]}]}`. Gemini decides directly whether `existing_filename` is a real human title (`is_human_filename`) and extracts only meaningful words (`useful_filename_terms`, omitting random/base64/platform IDs, timestamps, URLs, and handles). `exact_text` omits boilerplate noise (copyright/fair-use disclaimers, restoration/uploader credits, watermarks, Like/Share/Subscribe overlays, phone status bars, generic UI chrome, post timestamps/engagement counts, generic news/link-preview domain headers unless part of the joke, and random/unknown social handles unless the author is notable or part of the joke); `characters` omits tiny profile-picture avatars and generic `"Twitter user"`/`"TikTok user"`/`"Facebook commenter"` placeholders. Items missed in a batch call are retried individually once.

## Searchable Filename Assembly (`build_searchable_filename`)

Packs analysis fields into a UTF-8-safe filename within Linux's 255-byte limit (`MAX_FILENAME_BYTES = 255`, `TARGET_STEM_BYTES = 240`, reserving 12 bytes + extension for collision suffixes).

1. Normalizes text with NFKC, strips newlines/illegal filesystem chars (`RE_ILLEGAL_CHARS`), and deduplicates tokens across segments (`_filter_novel_words`) so words are not repeated.
2. Segments are joined by `" - "` in priority order with per-segment byte caps:
   1. `exact_text` verbatim (cap 115 bytes)
   2. `useful_filename_terms` extracted by the model from `existing_filename` (cap 65 bytes)
   3. `characters` (cap 55 bytes)
   4. `audio_keywords` or `audio_transcript` (cap 95 bytes when `exact_text` is empty, else 75 bytes)
   5. Remaining budget packed with novel words from `keywords`, `setting`, and `joke_or_template`.
3. Fallback stem is `"unnamed meme"`. `utf8_truncate_words()` trims cleanly on word/UTF-8 boundaries.
4. `unique_target_path()` resolves collisions by appending ` [<sha256[:6]>]`, then ` (2)`, ` (3)`, etc., re-truncating the stem to stay ≤ 255 bytes.

## Approval Gate & Interactive `review`

- **Scraped files** (or any file when `--auto-approve-all` is set): renamed immediately on disk, recorded in `rename_history` (`auto_rename`), and stored in `files` with `status = "renamed"`.
- **Human-named files**: stored in `files` with `status = "pending_approval"` and `proposed_name`; disk file is untouched until reviewed.
- **`run_review(target_dir, db)`** (also launched automatically at the end of `rename` and `run` when stdout/stdin is a TTY, not `--dry-run`, not `--no-review`, and pending > 0):
  - Iterates `pending_approval` rows under `target_dir` (marking vanished files `missing`).
  - Renders a full-frame single-keypress card UI (via `termios`/`tty` + ANSI on TTYs, with line-input fallback for non-TTYs) showing current vs. segmented proposed name, byte count, and single-line sanitized context.
  - Keys: `Enter`/`y` (rename, `approved_rename`), `r` (non-blocking reject: deletes the cache entry so the file returns to the unanalyzed pool for the next `rename`), `k` (keep original name, mark `kept`), `p` (pin exact filename in `.meme-namer-ignore` and mark `kept`), `e` (custom name, `edited_rename`), `o` (preview via `xdg-open` non-blocking), `s` (skip), `A` (rename all remaining, with `y/N` confirmation), or `q` (quit).
