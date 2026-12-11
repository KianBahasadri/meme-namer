# meme-namer

Stdlib-only Python CLI that uses **Antigravity (`agy`)** + `ffmpeg` to turn a chaotic folder of downloaded memes (images, videos, GIFs, audio, PDFs) into instantly searchable files with universal playback codecs.

## What it does

- **Multimodal keyword-based renaming** via `agy --print` (default `gemini-4-hydrogen-medium`, `--effort medium`): extracts dense, deduplicated search keywords & punchline phrases (plus full verbatim captions, audio transcripts, characters, and templates indexed in SQLite FTS5), packed cleanly within Linux's 255-byte filename limit.
- **Smart approval gate:**
  - Scraped / hash / timestamp / camera filenames (`Video by ... [id]`, `no context memes - https...`, `02d88284...jpg`, `IMG_5762.webp`) are **auto-renamed immediately**.
  - Human-readable filenames are **queued for approval** (preserving useful words from your existing title) so you review them with `[y]es / [e]dit / [p]in / [k]eep / [s]kip / [A]pprove all`.
- **Universal codec normalization** (universal playback):
  - Converts VP9-in-MP4, AV1, HEVC, `.webm`, `.mkv`, `.mov`, 10-bit/4:4:4 video, and Opus/MP3 video audio → **H.264 (`yuv420p`, High@4.1) + AAC `.mp4` (`+faststart`)** (lossless remux when already H.264/AAC).
  - **Explicit hardware encoder selection (no default):** you must choose `--encoder cpu|nvenc|vaapi|qsv` (`cpu` uses `libx264 -preset slow -crf 25` for best compression; `nvenc` uses NVIDIA GPU VBR/CQ + lookahead for speed).
  - **Size & bloat protection:** Automatic source-aware `-maxrate` cap prevents grainy AV1/VP9 clips from ballooning in size, matches mono vs. stereo audio cleanly (`64k` mono / `96k` stereo AAC), and reports exact before → after file size deltas.
  - Converts `.opus`/`.ogg`/`.mpa`/`.wma` audio → **`.mp3`**.
  - Converts static `.webp`/`.avif`/`.heic` → **`.png`** (if lossless) or **`.jpg`** (`--keep-webp` to skip); animated `.webp` → **`.mp4`**.
- **Duplicate & re-encode deduplication:**
  - Finds exact SHA-256 duplicates, same source `[id]` copies, and perceptual visual re-encodes (via parallel CPU/VAAPI `ffmpeg` 64-bit dHash + multi-frame video fingerprints).
  - **AI visual quality judge (default):** for non-exact duplicate groups, `agy` visually inspects the actual images (or native-resolution lossless PNG frames for videos) to verify they are truly the same meme (preventing false positives on same-template/different-caption memes) and picks whichever copy **actually looks sharper and cleaner** rather than blindly trusting inflated pixel dimensions or bloated re-encodes. Decisions are cached in SQLite so `--apply` reuses your dry-run verdicts instantly (`--no-ai` for heuristic-only mode, `--rejudge` to re-evaluate).
  - Keeps the winning copy and deletes the redundant duplicate (or moves to `_duplicates/` with `--quarantine`). If the winner had a scraped name and the loser had a human name, it adopts the human name automatically.
- **Deletable SQLite FTS5 cache:**
  - Stored at `~/.cache/meme-namer/cache.db` (respects `$XDG_CACHE_HOME`).
  - Stores full verbatim transcripts, OCR text, characters, settings, jokes, and undo history (`meme-namer search`, `meme-namer undo`).
  - Delete `~/.cache/meme-namer` at any time and re-run cleanly.
- **Built-in resource throttling:** `--low-priority` (or `--throttle`) sets CPU `nice=19`, Linux `ionice=idle`, capped `--ffmpeg-threads`, and 2 workers so background runs don't bog down your machine — or dial in `-j/--workers`, `--nice`, `--ionice`, and `--ffmpeg-threads` individually.
- **Non-recursive & gitignore-style exclusions:**
  - Top-level directory only by default (`--recursive` to descend).
  - Respects `.meme-namer-ignore` inside the target directory (survives cache deletion).

## Requirements

- Python 3.10+ (standard library only — zero `pip` dependencies)
- [`agy`](https://antigravity.google) (Antigravity CLI, logged in)
- `ffmpeg` and `ffprobe`

## Install

```bash
git clone https://github.com/KianBahasadri/meme-namer.git ~/meme-namer
chmod +x ~/meme-namer/meme_namer.py
ln -sf ~/meme-namer/meme_namer.py ~/.local/bin/meme-namer
```

## Usage

```bash
# Inspect folder stats, scraped vs human-named split, and cache state
meme-namer status ~/memes

# Preview full pipeline without touching files
meme-namer run ~/memes --encoder cpu --dry-run

# Run full pipeline (dedupe -> transcode -> analyze & rename -> interactive review)
meme-namer run ~/memes --encoder cpu --low-priority    # quiet background mode (nice=19, ionice=idle, capped threads)
meme-namer run ~/memes --encoder cpu -j 4              # full speed on CPU
meme-namer run ~/memes --encoder nvenc                 # NVIDIA GPU

# Run individual stages
meme-namer dedupe ~/memes                              # dry-run duplicate report (with AI visual quality audit)
meme-namer dedupe ~/memes --no-ai                      # fast heuristic-only duplicate report (no agy calls)
meme-namer dedupe ~/memes --apply                      # delete lossier duplicates (reuses cached AI verdicts)
meme-namer dedupe ~/memes --apply --quarantine         # move losers to _duplicates/
meme-namer transcode ~/memes --encoder cpu --low-priority  # background CPU transcode
meme-namer transcode ~/memes --encoder cpu --crf 26 -j 2 --ffmpeg-threads 4 --nice 19 --ionice idle
meme-namer transcode ~/memes --encoder nvenc           # normalize codecs on NVIDIA GPU (faster)
meme-namer rename ~/memes -j 6 --limit 100 # analyze & rename 100 files with 6 workers
meme-namer review ~/memes                  # approve/edit/pin pending human-named files

# Search full cached transcripts, text, characters, and keywords
meme-namer search "bee movie lawyer"
meme-namer search "courtroom" --paths-only

# Pin files/globs so they are never renamed
meme-namer ignore -d ~/memes "favorite.mp4" "TRIMMED_*"

# Undo recent renames
meme-namer undo --last 5
```
