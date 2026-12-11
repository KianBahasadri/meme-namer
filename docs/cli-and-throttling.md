# CLI & Throttling

CLI parsing and dispatch live in `meme_namer/cli.py` (`build_parser()`, `main()`), shared constants and throttling/signal helpers live in `meme_namer/__init__.py` (`VERSION = "0.1.0"`), and `meme_namer.py` is the thin executable symlink entrypoint (`meme_namer/__main__.py` also supports `python3 -m meme_namer`).

## Invocation & Top-Level Flags

- Running `meme-namer` with no arguments prints full help and exits `0` (identical to `--help`).
- Top-level flags:
  - `--version` — prints `meme-namer 0.1.0`.
  - `--cache-db PATH` — overrides the default SQLite path (see [cache-and-search.md](cache-and-search.md)).

## Subcommands

| Command | Purpose | Required binaries |
|---|---|---|
| `run [dir]` | Full pipeline: `dedupe` → `transcode` → `rename` → interactive `review` (if TTY & pending > 0) | `agy`, `ffmpeg`, `ffprobe` |
| `dedupe [dir]` | Find exact & perceptual duplicates; dry-run by default (`--apply` to act) | `agy` (unless `--no-ai`), `ffmpeg`, `ffprobe` |
| `transcode [dir]` | Normalize codecs for universal playback (`--encoder` required) | `ffmpeg`, `ffprobe` |
| `rename [dir]` | Analyze uncached files via `agy`, auto-rename scraped, queue human, then prompt `review` | `agy`, `ffmpeg`, `ffprobe` |
| `review [dir]` | Single-keypress card UI to approve, reject for redo, edit, preview, pin, keep, or skip pending human-named files | none |
| `search QUERY...` | Full-text search cached metadata (`-n/--limit` default 25, `--paths-only`) | none |
| `ignore PATTERNS...` | Append patterns to `.meme-namer-ignore` (`-d/--dir`, default `.`) | none |
| `undo` | Revert recorded renames (`--last N` default 1, `--all`, `--dry-run`) | none |
| `status [dir]` | Print file counts, scraped/human split, cache status breakdown, and undo count | none |

Common flags on directory commands (`run`, `rename`, `transcode`, `dedupe`, `status`):
- `dir` — optional positional path, defaults to `.` and is resolved via `.resolve()`.
- `--recursive` — descend into subdirectories (default is top-level only).

In `run`, `--encoder` is required unless `--skip-transcode` is set. `--skip-dedupe`, `--dry-run`, `--quarantine`, `--hwaccel`, `--no-ai-dedupe`, `--rejudge`, `--no-review`, `--auto-approve-all`, `--limit`, `--model`, `--effort`, and `--batch-size` control individual stages.

## Worker Defaults & Resource Throttling

Worker-bearing commands (`run`, `rename`, `transcode`, `dedupe`) accept:
- `-j, --workers N` — explicit worker count.
- `--low-priority` / `--throttle` — preset for background runs.
- `--nice 0..19` — CPU niceness applied to the Python process via `os.nice()` (only raises niceness, never lowers; inherited by child `ffmpeg`/`agy` processes).
- `--ionice {none,best-effort,idle}` — calls `ionice -p <pid>` (`-c 3` for `idle`, `-c 2 -n 7` for `best-effort`) if `ionice` is on `PATH`.
- `--ffmpeg-threads N` — stored in `meme_namer._FFMPEG_THREADS` (read via `get_ffmpeg_threads()`) and passed as `-threads N` to `ffmpeg` encodes/previews.

Default worker resolution in `main()`:
- With `--low-priority`: `nice=19`, `ionice=idle`, `ffmpeg_threads=max(1, cpu_count // 5)`, `workers=2`, `dedupe_workers=2`, `audit_workers=2` (any explicitly passed flag wins).
- Without `--low-priority`:
  - `DEFAULT_WORKERS = 12` for `agy`-bound stages (`rename` multimodal batches and `dedupe` AI quality judging; `_PREVIEW_SEM = Semaphore(3)` in `meme_namer/rename.py` caps simultaneous `ffmpeg` preview encodes so 12 parallel `agy` calls don't dogpile CPU). Benchmarked cleanly at 12/12 and 16/16 with zero 429s; diminishing returns start past ~12–16 due to local CLI startup and backend queueing.
  - `DEFAULT_AUDIT_WORKERS = 16` for lightweight text-only `--reanalyze filename` audit passes (zero `ffmpeg` or media reads; overridden if `-j` or `--low-priority` is set).
  - `DEFAULT_TRANSCODE_WORKERS = 4` for CPU/GPU `transcode` (overridden by `-j` or `--low-priority`; NVENC still caps at 3).
  - `DEFAULT_DEDUPE_WORKERS = min(os.cpu_count() or 4, 32)` for `dedupe` fingerprinting (both standalone `dedupe` and the dedupe stage of `run`).

## Signal Handling & Bottom Progress Bar

`install_signal_handlers()` hooks `SIGINT` and `SIGTERM`:
- First signal sets the shared `STOP_EVENT` (`threading.Event`) and lets in-flight tasks finish and flush cache writes before exiting cleanly.
- Second signal exits immediately with code `130`.

`raise_for_agy_error()` / `AgyFatalError` (in `meme_namer/__init__.py`) detect unrecoverable `agy` failures (`RESOURCE_EXHAUSTED`/HTTP 429 quota limits, `UNAUTHENTICATED`/401, `PERMISSION_DENIED`/403, `NOT_FOUND`/unknown model), immediately set `STOP_EVENT`, cancel pending worker futures across `rename`/`audit`/`dedupe`, preserve completed cache state, and exit with status `2` instead of retrying remaining files.

`ProgressBar` (in `meme_namer/__init__.py`) renders a thread-safe, width-clamped bottom-pinned progress bar on TTYs (`label [███░░░] pct% | done · left | ETA ...`) across `rename`, `audit`, `transcode`, `probe`, `fingerprint`, and `judge` stages. During `--reanalyze filename`, it stacks two aligned bars at the bottom (`1/2 audit` on top filling to 100%, and `2/2 rename` below transitioning from `waiting for audit...` to active progress). Scrolling status lines (`AUTO`, `QUEUED REVIEW`, `REANALYZE`, `VIOLATION`, transcode lines, and stderr errors) print cleanly above the bar(s) without repeating `[done/total]` prefixes; on non-TTY streams it omits ANSI cursor control codes.

After any command that modifies files on disk (`rename`, `review`, `transcode`, `dedupe --apply`, `undo`, `run` — including partial runs halted by quota/interrupt), `_print_backup_reminder()` in `meme_namer/cli.py` prints a reminder with `~/backup.sh --no-interactive` whenever `~/backup.sh` exists.
