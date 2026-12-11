# Documentation

- [cli-and-throttling.md](cli-and-throttling.md) — Subcommands, flags, no-arg help behavior, signal handling, worker defaults, and CPU/I/O throttling (`meme_namer/cli.py`, `meme_namer/__init__.py`, `meme_namer.py`).
- [discovery-and-classification.md](discovery-and-classification.md) — Supported media types, `.meme-namer-ignore` rules, directory traversal, and scraped-vs-human filename classification (`meme_namer/discovery.py`).
- [cache-and-search.md](cache-and-search.md) — Deletable SQLite + FTS5 cache schema, locking/batching, and the `search`, `status`, and `undo` commands (`meme_namer/cache.py`, `meme_namer/cli.py`).
- [media-probing-and-fingerprinting.md](media-probing-and-fingerprinting.md) — Pure-Python image header probing, `ffprobe` metadata extraction, 64-bit dHash generation, and VAAPI/CUDA hardware decoding (`meme_namer/media.py`).
- [deduplication.md](deduplication.md) — Union-find duplicate grouping, LPT scheduling and rolling ETA, AI visual quality judging, heuristic fallback, quarantine, and name adoption (`meme_namer/dedupe.py`).
- [transcoding.md](transcoding.md) — Universal playback codec normalization, encoder profiles, source-aware bitrate capping, validation, and atomic replacement (`meme_namer/transcode.py`).
- [ai-renaming-and-review.md](ai-renaming-and-review.md) — Batched multimodal analysis via `agy`, preview creation, 255-byte searchable filename packing, and interactive approval review (`meme_namer/rename.py`).

_Generated from commit `d10bbe8` on 2026-12-10._

## Notes

- These docs are AI-generated, after-the-fact records of the current implementation, not aspirational design specs.
- Each fact lives in exactly one topic file; cross-reference other docs instead of duplicating detail.
- Experiments, reverted ideas, and dead-ends should be documented in their own topic file if they occur.
- Keep each topic file under ~400 lines; split by sub-topic and list each part here if a file outgrows that limit.
