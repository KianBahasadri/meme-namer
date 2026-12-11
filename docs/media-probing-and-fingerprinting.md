# Media Probing & Perceptual Fingerprinting

Probing and perceptual hashing live in `meme_namer/media.py` using stdlib + `ffmpeg`/`ffprobe` with zero third-party Python packages.

## Media Probing (`ffprobe_media` & `_fast_image_dimensions`)

`ffprobe_media(path)` returns a normalized metadata dict (`duration`, `bitrate`, `size`, `video_codec`, `video_profile`, `pix_fmt`, `width`, `height`, `fps`, `audio_codec`, `audio_bitrate`, `audio_channels`, `sample_rate`, `animated`, `lossless_webp`):

- **Documents (`doc`)**: returns `{"size": ...}` directly without spawning `ffprobe`.
- **Images (`image`)**: first runs `_fast_image_dimensions(path)`, a pure-Python `struct` header parser supporting PNG (`IHDR`), GIF (`GIF87a`/`GIF89a`), BMP (DIB 12 & 40+), WebP (`VP8X`, `VP8L`, `VP8 `), and JPEG (SOF marker scan). If dimensions parse cleanly, it skips spawning `ffprobe` and populates `animated` / `lossless_webp` directly:
  - `is_animated_webp`: checks for `b"ANIM"` in the first 64 bytes.
  - `is_lossless_webp`: checks for `b"VP8L"` in the first 32 bytes.
  - `is_animated_image`: counts GIF Graphic Control Extension blocks (`\x21\xf9\x04` > 1) or calls `is_animated_webp`.
  - Formats not handled by the fast parser (e.g. `.avif`, `.heic`, `.tiff`) or malformed headers fall back to `ffprobe` (`timeout=30`).
- **Video & audio**: runs `ffprobe -v error -show_entries ... -of json` (`timeout=30`).

`inspect_media(path, db, need_dhash=False)` wraps `sha256_file`, `ffprobe_media`, and `compute_dhash` with `media_cache` lookups (used by `transcode` and `rename`; `dedupe` uses bulk cache preloading instead).

## Hardware Video Decoding (`resolve_dhash_hwaccel`)

`--hwaccel {auto,vaapi,cuda,none}` (default `auto`) controls hardware decoding during video dHash generation for codecs in `HWACCEL_VIDEO_CODECS` (`h264`, `hevc`, `h265`, `vp9`, `av1`, `vp8`, `mpeg2video`):
- `auto` / `vaapi`: probes `/dev/dri/renderD*` in sorted order with a 1-frame `ffmpeg -init_hw_device vaapi=va:<dev>` null test (`timeout=5`). Uses the first working device with shared device init (`-init_hw_device vaapi=va:<dev>` + `-hwaccel vaapi -hwaccel_device va`). `auto` never selects CUDA because per-process CUDA context init is slower than CPU on short meme clips.
- `cuda`: explicitly probes `-init_hw_device cuda=cu` (`timeout=8`).
- `none` (or unavailable device): falls back to CPU (`-threads 1`).

## Perceptual dHash (`compute_dhash`)

Computes 64-bit horizontal difference hashes (`_dhash_from_gray_9x8`) from `9×8` grayscale frames (`scale=9:8:flags=area,format=gray`):
- **Images**: 1 hash via single-frame `ffmpeg -threads 1 -an -sn -dn` (`timeout=20`).
- **Videos**:
  - Skips audio-only video containers (`not probe.get("video_codec")`) immediately.
  - Duration ≤ 0.4s: 1 hash from the first frame.
  - Duration > 0.4s: samples 5 timestamps at fractions `[0.15, 0.32, 0.50, 0.68, 0.85]` in a **single** multi-input `ffmpeg` process (`trim=end_frame=1,setpts=PTS-STARTPTS,scale=9:8:flags=area,format=gray,setsar=1` + `concat=n=5:v=1:a=0` + `-fps_mode passthrough`, `timeout=25`).
  - Fallback chain: hardware-accelerated single pass → CPU single pass → per-frame CPU seek loop (`timeout=15` each, for containers whose duration overshoots EOF).
  - Scaling always runs on CPU (`flags=area`) so hashes are bit-identical across CPU and VAAPI/CUDA decoders.
- **Audio / docs**: returns `[]`.

`hamming_distance(a, b)` computes `(a ^ b).bit_count()`.
