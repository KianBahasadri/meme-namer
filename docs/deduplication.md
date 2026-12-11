# Deduplication

Duplicate detection, visual quality auditing, and cleanup live in `meme_namer/dedupe.py` (`find_duplicate_groups()`, `judge_duplicate_group_with_agy()`, `run_dedupe()`).

## Fingerprinting Pipeline, LPT Scheduling & ETA

`run_dedupe()` avoids per-file DB lock contention:
1. Bulk-loads cached rows via `db.load_media_cache_for_dir()` (see [cache-and-search.md](cache-and-search.md)); valid cache hits with dHashes (or non-visual classes / audio-only videos) skip worker threads completely.
2. Uncached jobs are sorted **longest-processing-time-first (LPT)**: `video → image → audio → doc → other`, then descending `file_size`, preventing tail stragglers and preventing early fast images from skewing ETA.
3. Workers (`DEFAULT_DEDUPE_WORKERS` by default) compute SHA-256, probe, and dHash (see [media-probing-and-fingerprinting.md](media-probing-and-fingerprinting.md)) with zero SQLite locks. Results are flushed on the main thread in batches of 64 (and in `finally:` on `SIGINT`/`SIGTERM`, canceling unstarted futures and exiting without acting on partial results).
4. Progress prints every 100 files or ≥2s using a 10-second rolling completion rate and a per-class rolling ETA (`(rem_videos * avg_video_dt + rem_other * avg_other_dt) / eff_workers`, 40-sample deque per class).

## Candidate Grouping (`find_duplicate_groups`)

Uses union-find across four signals (first match reason wins if a group merges via multiple rules):
1. **`exact-sha256`**: identical file SHA-256.
2. **`same-source-id`**: identical bracket ID (`RE_BRACKET_ID`, 8–25 chars), same `mclass` and `animated` state, and duration within `max(2.0s, 8%)` for videos.
3. **`same-stem-reencode`**: identical normalized stem (NFKC, lowercase, collapsed `[\s_-]+`), same `mclass` and `animated` state, duration within `max(1.5s, 5%)` for videos, and passes `_is_perceptual_match` when dHashes exist.
4. **`perceptual-reencode`**: 8×8-bit banding on `dhash[0]` grouped by `(mclass, animated)` (skipping buckets >250 items) checked via `_is_perceptual_match`:
   - Same `mclass` and `animated` state; aspect ratio within 8%.
   - Images: `hamming_distance <= 4`.
   - Videos: duration within `max(1.0s, 3%)`, median frame distance ≤5, max frame distance ≤10.

Each group is initially sorted by `quality_score()` descending.

## AI Visual Quality Audit (Default) vs. Heuristic (`--no-ai`)

Within each group, items are bucketed by `sha256` first so byte-identical copies never spend AI calls:
- **Single-SHA (`exact-sha256`) groups**: always handled locally (keep top-ranked filename/mtime, remove extra copies).
- **Non-exact groups with AI enabled (default)**:
  - Cache key: `sha256("v1|<model>|<effort>|<sorted unique sha256s>")` stored in `dedupe_decisions`. Reused automatically on subsequent runs (e.g., dry-run → `--apply`) unless `--rejudge` is passed.
  - `_prepare_dedupe_inspection_files()` prepares sharp inputs without lossy downscaling: native images (or lossless PNG capped at 2560px for non-native/oversized/animated-WebP), 2 native-res lossless PNG frames (at 25% & 65% of duration) for videos, and native `.mp3`/`.wav` (or 60s 128k MP3) for audio. Temp files are always cleaned up in `finally:`.
  - `judge_duplicate_group_with_agy()` runs `agy --print --mode plan --output-format json --json-schema AGY_DEDUPE_SCHEMA` (`timeout=AGY_TIMEOUT_SECONDS`) across groups in parallel (`ai_workers`). Candidates are referenced by short IDs (`c1`, `c2`, ...) and mapped back to SHA-256s; any unmentioned ID is conservatively kept as distinct.
  - Returns `duplicate_clusters` (`keep_id`, `remove_ids`, `reason`) and `distinct_ids` / `distinct_reason`. False-positive matches (e.g., same template with different caption text) are printed under `DISTINCT (nothing deleted)`. Failed AI calls skip the group safely rather than falling back to deletion.
- **Heuristic mode (`--no-ai` / `--no-ai-dedupe`)**: uses `quality_score()` tuple `(media_score, name_rank, -mtime)`:
  - Videos: audio (+1000), resolution up to 1080p (+2000), codec-weighted bits/pixel (`av1` 1.5, `vp9`/`hevc` 1.35, `h264` 1.0, `vp8` 0.85, `mpeg4` 0.7; capped at 1.5×0.25 bpp), FPS (up to 60).
  - Images: resolution (+1000 at 1080p, capped at 4K²), format (PNG/lossless WebP +500, WebP +120, JPEG +80, other +50), bits/pixel.
  - Audio: lossless FLAC/WAV (+1000), codec-weighted bitrate (`opus` 1.5, `aac` 1.25, `vorbis` 1.2, `mp3` 1.0), sample rate.

## Applying Changes

- Dry-run by default; pass `--apply` to delete losers or `--apply --quarantine` to move them into `<target_dir>/_duplicates/` (recording `quarantine_dupe` in `rename_history`).
- Non-identical loser SHAs are removed from `files` / `files_fts`.
- **Human-name adoption**: if the kept winner has a `"scraped"` filename and any removed loser has a `"human"` filename, the winner is renamed to the loser's stem (preserving winner's extension, collision-safe via `unique_target_path`), logged as `adopt_dupe_name`, and synced in `files`.
