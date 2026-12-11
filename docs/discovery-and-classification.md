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

During `rename`, Gemini itself judges whether the existing filename is human-written (`is_human_filename`) and extracts only meaningful words (`useful_filename_terms`), avoiding brittle regex heuristics (see [ai-renaming-and-review.md](ai-renaming-and-review.md)).

`classify_filename()` in `meme_namer/discovery.py` is kept minimal for offline `dedupe` tie-breaking and `status` estimates, flagging empty stems, explicit scraper/camera/app prefixes (`_RE_SCRAPER_PREFIX`), URLs (`_RE_URL_LIKE`), and pure hex/UUID/numeric stems (`_RE_HEX_OR_DIGITS`) as `"scraped"` and everything else as `"human"`.
