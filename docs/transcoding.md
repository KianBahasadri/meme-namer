# Codec Normalization (`transcode`)

Universal playback normalization lives in `meme_namer/transcode.py` (`plan_transcode()`, `_build_video_cmd()`, `_execute_transcode()`, `run_transcode()`).

## Normalization Rules (`plan_transcode`)

Targets universal playback codecs: H.264 (`yuv420p`/`yuvj420p`, High@4.1) + AAC in `.mp4` (`+faststart`), `.mp3` for uncommon audio, and `.png`/`.jpg` for uncommon images.

| Media class | Condition | Mode | Target ext |
|---|---|---|---|
| Video | No `video_codec`, has `audio_codec` (e.g. audio-only `.webm`) | `audio_mp3` | `.mp3` |
| Video | Already `.mp4` + `h264` + `yuv420p`/`yuvj420p` + (`aac` or silent) | skip (`None`) | — |
| Video | `h264` + `yuv420p`/`yuvj420p` + (`aac` or silent), non-`.mp4` container | `video_remux` (lossless `-c copy`) | `.mp4` |
| Video | `h264` + `yuv420p`/`yuvj420p`, non-AAC audio | `video_audio_only` (`-c:v copy` + AAC) | `.mp4` |
| Video | Non-H.264 (VP9, AV1, HEVC, etc.) or non-`yuv420p` (e.g. 10-bit/4:4:4) | `video_full` | `.mp4` |
| Audio | `.opus`, `.ogg`, `.mpa`, `.wma`, `.amr` | `audio_mp3` (`libmp3lame -q:a 3`) | `.mp3` |
| Image | Animated `.webp` (unless `--keep-webp`) | `anim_webp_mp4` (silent H.264) | `.mp4` |
| Image | Static lossless `.webp` (unless `--keep-webp`), `.bmp`, `.tiff`, `.tif` | `image_png` (`-compression_level 9`) | `.png` |
| Image | Static lossy `.webp` (unless `--keep-webp`), `.avif`, `.heic`, `.heif`, `.jfif` | `image_jpg` (`-q:v 4`) | `.jpg` |

## Explicit Hardware Encoder Selection

`--encoder` is **required** (no default) for `transcode`, and for `run` unless `--skip-transcode` is set. `verify_encoder()` checks `ffmpeg -hide_banner -encoders` (`timeout=15`) before doing work.

| `--encoder` | ffmpeg encoder | Default `--quality`/`--crf` | Key flags |
|---|---|---|---|
| `cpu` | `libx264` | `25` | `-profile:v high -level:v 4.1 -pix_fmt yuv420p -crf Q -preset slow` |
| `nvenc` | `h264_nvenc` | `30` | `-preset p7 -tune hq -rc vbr -cq Q -b:v 0 -rc-lookahead 32 -bf 3 -spatial-aq 1 -temporal-aq 1` |
| `vaapi` | `h264_vaapi` | `28` | `-vaapi_device /dev/dri/renderD128`, filter `format=nv12,hwupload`, `-rc_mode CQP -qp Q` |
| `qsv` | `h264_qsv` | `28` | `-preset slower -global_quality Q` |

- **NVENC concurrency cap**: `run_transcode()` caps parallel encode workers to `3` when `--encoder nvenc` is chosen to stay within consumer GeForce NVENC session limits.
- **Video filters**: optional `--max-height H` downscale (`scale=-2:'min(H,ih)'`), even-dimension enforcement (`scale=trunc(iw/2)*2:trunc(ih/2)*2`), and `fps=60` cap when source `fps > 120`.
- **Source-aware bitrate cap (`_compute_video_maxrate`)**: enabled by default (`--no-maxrate` disables). Computes source video bitrate and sets `-maxrate` / `-bufsize` (`2×`) to `clamp(src_video_br * mult, 350k, 6M)` with `mult = 1.25` for `av1`/`vp9`/`hevc`/`h265` and `1.05` otherwise (not applied to `vaapi` CQP).
- **Audio encoding (`_build_audio_encoder_args`)**: AAC @ 48 kHz; mono stays mono (`64k`), stereo uses `128k` if source > 110 kbps else `96k`.

## Validation, Atomic Replacement & Cache Sync

`_execute_transcode()` writes to a hidden sibling temp file `.meme-namer-tmp-<pid>-<tid><ext>` (`timeout=600`), validates output via `ffprobe_media()` (verifying `video_codec == "h264"` and duration within `max(2.0s, 15%)` for videos > 2s), restores original `atime`/`mtime`, replaces the original atomically via `os.replace()` (or `unique_target_path()` + `unlink()` on extension change), and cleans up the temp file on failure.

After each conversion, `run_transcode()` updates `media_cache` and migrates any existing `files` / `files_fts` record from `old_sha` to `new_sha` so previously analyzed memes do not get re-analyzed by `rename`.
