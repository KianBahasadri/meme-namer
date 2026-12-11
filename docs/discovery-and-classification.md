# Discovery & Filename Classification

File scanning, ignore filtering, scraped-vs-human filename detection, and safe path utilities live in `meme_namer/discovery.py`.

## Supported Extensions & Media Classes

`media_class(path)` maps lowercase suffixes into four active classes (plus `"other"`):
- **`image`**: `.jpg`, `.jpeg`, `.png`, `.webp`, `.gif`, `.bmp`, `.tiff`, `.tif`, `.avif`, `.heic`, `.heif`, `.jfif`
- **`video`**: `.mp4`, `.webm`, `.mov`, `.mkv`, `.qt`, `.m4v`, `.avi`, `.flv`, `.wmv`
- **`audio`**: `.mp3`, `.opus`, `.ogg`, `.mpa`, `.m4a`, `.wav`, `.flac`, `.aac`, `.wma`, `.amr`
- **`doc`**: `.pdf`

`SUPPORTED_EXTS` is the union of all four sets.

## Ignore Rules (`.meme-namer-ignore`)

`load_ignore_patterns(target_dir)` reads `<target_dir>/.meme-namer-ignore`, skipping blank lines and `#` comments. This file lives in the target folder so exclusions survive cache deletion. `append_ignore_pattern()` (used by `ignore` and `[p]in` in `review`) appends unique patterns.

`is_ignored(path, target_dir, patterns)` always ignores:
- Dotfiles and dot-directories (`name.startswith(".")` or any parent path component starting with `.`)
- `desktop.ini` (case-insensitive)
- Partial downloads (`".part" in name.lower()`)
- Anything inside the quarantine directory `_duplicates` (`DUPLICATES_DIRNAME`)

User patterns use gitignore-like `fnmatch` matching evaluated in order (first match wins, `!` prefix negates):
- Trailing `/` matches directory path components or relative path prefix.
- Patterns containing `/` match against the POSIX relative path.
- Plain patterns match against either the basename or relative path.

## File Discovery

`discover_files(target_dir, recursive, patterns)`:
- Non-recursive (default): iterates `target_dir.iterdir()` sorted case-insensitively (`key=lambda x: x.name.lower()`), keeping regular files in `SUPPORTED_EXTS` not excluded by `is_ignored`.
- Recursive (`--recursive`): uses `os.walk()`, pruning dot-dirs, `_duplicates`, and ignored directories (probed via `root_path / d / "__probe__"`), with sorted directories and filenames.

## Filename Classification (`classify_filename`)

Returns `"scraped"` (eligible for immediate auto-rename) or `"human"` (queued for interactive approval). Conservative by design: anything ambiguous returns `"human"`.

Triggers for `"scraped"`:
1. Empty stem.
2. Explicit scraper titles (`_RE_SCRAPER_VIDEO_BY`: `Video by ...`, `Reel by ...`, `Photo 12`, etc., optional `[id]`).
3. Embedded URL fragments (`_RE_URL_LIKE`: `http:`, `t.co`, `www.`, `youtu.be`, `instagram.com`, `tiktok.com`, `redd.it`).
4. Hex hashes (≥8 hex chars), UUIDs, or pure numeric/punctuation stems (`_RE_HEX_OR_UUID`, `_RE_PURE_DIGITS`).
5. Camera/app/downloader defaults (`_RE_CAMERA_DEFAULT`: `IMG_...`, `VID_...`, `PXL_...`, `Screenshot...`, `WhatsApp Image...`, `snapinsta`, `ssstik`, `cobalt`, `download`, `untitled`, etc.).
6. Single-token Reddit/Discord/Imgur/TikTok alphanumeric IDs (6–14 lowercase chars with ≥2 digits, ≥2 letters interspersed, or ≥8 letters with ≤1 vowel).
7. Repost-bot captions with trailing 14–22 digit snowflake `[id]` (`_RE_SNOWFLAKE_TRAILER`) when the account matches `_RE_GENERIC_REPOST_ACCOUNT` or the text after `" - "` has ≤3 alphabetic words.
8. Hashtag spam (`>= 3` `#` chars) with a bracket `[id]` and ≤3 alphabetic words before the first `#`.
9. Single opaque token (no spaces, ≥8 chars) with ≥45% digits and no 4+ letter alphabetic word.
