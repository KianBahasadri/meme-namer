"""CLI argument parsing, search/status/undo/ignore commands, and main entrypoint."""

from __future__ import annotations

import argparse
import collections
import os
import sys
from pathlib import Path

from . import (
    DEFAULT_AUDIT_WORKERS,
    DEFAULT_BATCH_SIZE,
    DEFAULT_DEDUPE_WORKERS,
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    DEFAULT_TRANSCODE_WORKERS,
    DEFAULT_WORKERS,
    IGNORE_FILENAME,
    STOP_EVENT,
    VERSION,
    AgyFatalError,
    apply_process_throttling,
    install_signal_handlers,
    require_binaries,
)
from .cache import CacheDB
from .dedupe import run_dedupe
from .discovery import append_ignore_pattern, classify_filename, discover_files, load_ignore_patterns, media_class
from .rename import run_rename, run_review
from .transcode import TranscodeOptions, run_transcode


def run_search(db: CacheDB, query: str, limit: int, paths_only: bool) -> int:
    rows = db.search(query, limit=limit)
    if not rows:
        print(f"No cached memes matched: {query!r}")
        return 0
    for r in rows:
        if paths_only:
            print(r["current_path"])
        else:
            print(f"{r['current_path']}")
            if r["exact_text"]:
                print(f"  text : {r['exact_text'][:160]}")
            if r["audio_transcript"]:
                print(f"  audio: {r['audio_transcript'][:160]}")
            if r["characters"]:
                print(f"  chars: {r['characters'][:120]}")
    return len(rows)


def run_undo(db: CacheDB, count: int | None, undo_all: bool, dry_run: bool) -> int:
    limit = None if undo_all else (count or 1)
    rows = db.recent_history(limit=limit)
    if not rows:
        print("Nothing in rename history to undo.")
        return 0
    reverted = 0
    for r in rows:
        old_p = Path(r["old_path"])
        new_p = Path(r["new_path"])
        if not new_p.exists():
            print(f"  [skip] missing: {new_p}")
            continue
        if old_p.exists():
            print(f"  [skip] destination already exists: {old_p}")
            continue
        if dry_run:
            print(f"  DRY-RUN UNDO: {new_p.name} -> {old_p.name}")
            reverted += 1
            continue
        old_p.parent.mkdir(parents=True, exist_ok=True)
        new_p.rename(old_p)
        db.delete_history_row(r["id"])
        db.update_status_and_path(r["sha256"], "pending_approval", old_p)
        print(f"  UNDONE: {new_p.name} -> {old_p.name}")
        reverted += 1
    print(f"[undo] Reverted {reverted} file(s).")
    return reverted


def run_status(target_dir: Path, db: CacheDB, recursive: bool, patterns: list[str]) -> None:
    files = discover_files(target_dir, recursive, patterns)
    scraped = sum(1 for p in files if classify_filename(p.name) == "scraped")
    human = len(files) - scraped
    by_class = collections.Counter(media_class(p) for p in files)
    counts, hist = db.status_summary()
    print(f"Target dir      : {target_dir} ({'recursive' if recursive else 'top-level only'})")
    print(f"Cache DB        : {db.path}")
    print(f"Ignore patterns : {len(patterns)} ({target_dir / IGNORE_FILENAME})")
    print(f"Eligible files  : {len(files)} (video={by_class['video']}, image={by_class['image']}, audio={by_class['audio']}, doc={by_class['doc']})")
    print(f"Filename est.   : ~{scraped} obvious scraped/generic | {human} other (model classifies during rename)")
    print(f"Cache statuses  : {counts or 'empty'}")
    print(f"Undo history    : {hist} recorded rename(s)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="meme-namer",
        description="Rename, normalize codecs, deduplicate, and index memes using Antigravity (agy).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--cache-db", type=Path, default=None, help="Override SQLite cache path (default: ~/.cache/meme-namer/cache.db)")
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("dir", nargs="?", type=Path, default=Path("."), help="Target meme directory (default: current dir)")
        p.add_argument("--recursive", action="store_true", help="Recurse into subdirectories (default: top-level only)")

    def _add_throttle_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "-j", "--workers",
            type=int,
            default=None,
            help=f"Parallel workers (default: {DEFAULT_WORKERS}, {DEFAULT_DEDUPE_WORKERS} for dedupe, or 2 with --low-priority)",
        )
        p.add_argument(
            "--low-priority", "--throttle",
            dest="low_priority",
            action="store_true",
            help="Throttle CPU/disk usage for background runs (nice=19, ionice=idle, capped ffmpeg threads, 2 workers unless -j is set)",
        )
        p.add_argument(
            "--nice",
            type=int,
            default=None,
            help="CPU scheduling niceness 0..19 (higher = lower priority; inherited by ffmpeg/agy)",
        )
        p.add_argument(
            "--ionice",
            choices=["none", "best-effort", "idle"],
            default=None,
            help="Disk I/O scheduling class on Linux (idle = only use disk when system is idle)",
        )
        p.add_argument(
            "--ffmpeg-threads",
            type=int,
            default=None,
            help="Max CPU threads per ffmpeg worker (prevents libx264 from saturating all cores)",
        )

    def _add_transcode_flags(p: argparse.ArgumentParser, encoder_required: bool) -> None:
        p.add_argument(
            "--encoder",
            default=None,
            required=encoder_required,
            choices=["cpu", "nvenc", "vaapi", "qsv"],
            help="Hardware encoder for H.264 transcoding (required; no default)",
        )
        p.add_argument(
            "--quality", "--crf",
            dest="quality",
            type=int,
            default=None,
            help="H.264 CRF/CQ quality (lower=higher quality/bigger; default: 25 for cpu, 30 for nvenc, 28 for vaapi/qsv)",
        )
        p.add_argument(
            "--no-maxrate",
            action="store_true",
            help="Disable source-aware bitrate cap (cap prevents grainy AV1/VP9 videos from bloating)",
        )
        p.add_argument(
            "--max-height",
            type=int,
            default=None,
            help="Optional max video height in pixels when transcoding (e.g. 1080)",
        )
        p.add_argument("--keep-webp", action="store_true", help="Keep static .webp images instead of converting to .jpg/.png")

    # run (full pipeline)
    p_run = sub.add_parser("run", help="Run full pipeline: dedupe -> transcode unpopular codecs -> analyze & rename")
    _add_common(p_run)
    p_run.add_argument("--model", default=DEFAULT_MODEL, help=f"Antigravity model ID (default: {DEFAULT_MODEL})")
    p_run.add_argument("--effort", default=DEFAULT_EFFORT, choices=["none", "low", "medium", "high", "xhigh", "max"], help=f"Reasoning effort (default: {DEFAULT_EFFORT})")
    _add_throttle_flags(p_run)
    p_run.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help=f"Files per agy call for small media (default: {DEFAULT_BATCH_SIZE})")
    p_run.add_argument("--dry-run", action="store_true", help="Preview actions without modifying files")
    p_run.add_argument("--skip-dedupe", action="store_true", help="Skip duplicate/re-encode cleanup stage")
    p_run.add_argument("--skip-transcode", action="store_true", help="Skip codec normalization stage")
    _add_transcode_flags(p_run, encoder_required=False)
    p_run.add_argument("--quarantine", action="store_true", help="Move duplicate losers to _duplicates/ instead of deleting")
    p_run.add_argument(
        "--hwaccel",
        choices=["auto", "vaapi", "cuda", "none"],
        default="auto",
        help="Hardware video decoding for dedupe fingerprinting (default: auto, prefers VAAPI when available)",
    )
    p_run.add_argument(
        "--no-ai-dedupe",
        action="store_true",
        help="Use metadata heuristics instead of AI visual inspection for non-exact duplicate groups",
    )
    p_run.add_argument("--rejudge", action="store_true", help="Ignore cached AI dedupe verdicts and re-inspect visually")
    p_run.add_argument("--no-review", action="store_true", help="Skip interactive approval prompt at the end of run")
    p_run.add_argument("--auto-approve-all", action="store_true", help="Auto-rename human-named files too without approval")
    p_run.add_argument("--limit", type=int, default=None, help="Max number of new files to analyze with agy in this run")

    # rename only
    p_ren = sub.add_parser("rename", help="Analyze with agy and rename (scraped=auto, human=approval queue)")
    _add_common(p_ren)
    p_ren.add_argument("--model", default=DEFAULT_MODEL, help=f"Antigravity model ID (default: {DEFAULT_MODEL})")
    p_ren.add_argument("--effort", default=DEFAULT_EFFORT, choices=["none", "low", "medium", "high", "xhigh", "max"])
    _add_throttle_flags(p_ren)
    p_ren.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    p_ren.add_argument("--dry-run", action="store_true")
    p_ren.add_argument("--no-review", action="store_true")
    p_ren.add_argument("--auto-approve-all", action="store_true")
    p_ren.add_argument(
        "--reanalyze",
        choices=["filename", "full"],
        default=None,
        help="Re-analyze already-analyzed files (both renamed & pending review): 'filename' audits names against rules first and freshly re-analyzes violators only; 'full' freshly re-analyzes all of them",
    )
    p_ren.add_argument("--limit", type=int, default=None)

    # transcode only
    p_tr = sub.add_parser("transcode", help="Normalize unpopular video/audio/image codecs for universal playback")
    _add_common(p_tr)
    _add_throttle_flags(p_tr)
    p_tr.add_argument("--dry-run", action="store_true")
    _add_transcode_flags(p_tr, encoder_required=True)

    # dedupe only
    p_dd = sub.add_parser("dedupe", help="Find exact & perceptual re-encode duplicates, visually picking the highest quality copy")
    _add_common(p_dd)
    _add_throttle_flags(p_dd)
    p_dd.add_argument("--apply", action="store_true", help="Actually delete/quarantine duplicates (default: dry-run report)")
    p_dd.add_argument("--quarantine", action="store_true", help="Move losers to _duplicates/ instead of deleting")
    p_dd.add_argument(
        "--hwaccel",
        choices=["auto", "vaapi", "cuda", "none"],
        default="auto",
        help="Hardware video decoding for fingerprinting (default: auto, prefers VAAPI when available)",
    )
    p_dd.add_argument("--model", default=DEFAULT_MODEL, help=f"Antigravity model ID for visual quality judging (default: {DEFAULT_MODEL})")
    p_dd.add_argument("--effort", default=DEFAULT_EFFORT, choices=["none", "low", "medium", "high", "xhigh", "max"], help=f"Reasoning effort for visual quality judging (default: {DEFAULT_EFFORT})")
    p_dd.add_argument("--no-ai", action="store_true", help="Skip AI visual inspection and use metadata heuristics only")
    p_dd.add_argument("--rejudge", action="store_true", help="Ignore cached AI dedupe verdicts and re-inspect visually")

    # review
    p_rev = sub.add_parser("review", help="Interactively approve, edit, reject for redo, or pin pending human-named files")
    p_rev.add_argument("dir", nargs="?", type=Path, default=Path("."), help="Target meme directory")

    # search
    p_sr = sub.add_parser("search", help="Full-text search cached meme text, transcripts, characters, and keywords")
    p_sr.add_argument("query", nargs="+", help="Search query terms")
    p_sr.add_argument("-n", "--limit", type=int, default=25, help="Max results (default: 25)")
    p_sr.add_argument("--paths-only", action="store_true", help="Print matching file paths only (great for piping to fzf)")

    # ignore
    p_ig = sub.add_parser("ignore", help=f"Add file(s) or glob pattern(s) to {IGNORE_FILENAME}")
    p_ig.add_argument("patterns", nargs="+", help="Filename(s) or glob pattern(s) to ignore")
    p_ig.add_argument("-d", "--dir", type=Path, default=Path("."), help="Directory containing the ignore file")

    # undo
    p_un = sub.add_parser("undo", help="Revert recorded renames from cache history")
    p_un.add_argument("--last", type=int, default=1, help="Number of most recent renames to revert (default: 1)")
    p_un.add_argument("--all", action="store_true", dest="undo_all", help="Revert all recorded renames")
    p_un.add_argument("--dry-run", action="store_true")

    # status
    p_st = sub.add_parser("status", help="Show folder breakdown, codec/classifier counts, and cache stats")
    _add_common(p_st)

    return parser


def _print_backup_reminder(edited: int) -> None:
    if edited <= 0 or not (Path.home() / "backup.sh").is_file():
        return
    print(
        f"\n[backup] Modified {edited} file(s) on disk — sync your rclone bucket with:\n"
        "  ~/backup.sh --no-interactive"
    )


def main(argv: list[str] | None = None) -> int:
    install_signal_handlers()
    parser = build_parser()
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    if not raw_argv:
        parser.print_help()
        return 0
    args = parser.parse_args(raw_argv)
    db = CacheDB(args.cache_db)
    edited = 0

    try:
        if args.command == "search":
            run_search(db, " ".join(args.query), limit=args.limit, paths_only=args.paths_only)
            return 0

        if args.command == "undo":
            reverted = run_undo(db, count=args.last, undo_all=args.undo_all, dry_run=args.dry_run)
            if not args.dry_run:
                edited += reverted
            return 0

        if args.command == "ignore":
            tdir = args.dir.resolve()
            for pat in args.patterns:
                append_ignore_pattern(tdir, pat)
                print(f"Added to {tdir / IGNORE_FILENAME}: {pat}")
            return 0

        target_dir = args.dir.resolve()
        if not target_dir.is_dir():
            print(f"Error: directory does not exist: {target_dir}", file=sys.stderr)
            return 1

        if args.command == "run" and not args.skip_transcode and not args.encoder:
            parser.error("--encoder is required unless --skip-transcode is set (choose from: cpu, nvenc, vaapi, qsv)")

        patterns = load_ignore_patterns(target_dir)

        explicit_workers = getattr(args, "workers", None)
        workers = explicit_workers
        dedupe_workers = explicit_workers
        low_prio = getattr(args, "low_priority", False)
        nice_level = getattr(args, "nice", None)
        ionice_mode = getattr(args, "ionice", None)
        ffmpeg_threads = getattr(args, "ffmpeg_threads", None)
        if args.command in {"run", "rename", "transcode", "dedupe"}:
            if low_prio:
                if nice_level is None:
                    nice_level = 19
                if ionice_mode is None:
                    ionice_mode = "idle"
                if ffmpeg_threads is None:
                    ffmpeg_threads = max(1, (os.cpu_count() or 4) // 5)
                if workers is None:
                    workers = 2
                if dedupe_workers is None:
                    dedupe_workers = 2
            else:
                if workers is None:
                    if args.command == "dedupe":
                        workers = DEFAULT_DEDUPE_WORKERS
                    elif args.command == "transcode":
                        workers = DEFAULT_TRANSCODE_WORKERS
                    else:
                        workers = DEFAULT_WORKERS
                if dedupe_workers is None:
                    dedupe_workers = DEFAULT_DEDUPE_WORKERS
            apply_process_throttling(nice_level, ionice_mode, ffmpeg_threads, workers)

        if args.command == "status":
            run_status(target_dir, db, args.recursive, patterns)
            return 0

        if args.command == "dedupe":
            use_ai = not args.no_ai
            if use_ai:
                require_binaries("agy", "ffmpeg", "ffprobe")
            else:
                require_binaries("ffmpeg", "ffprobe")
            ai_w = explicit_workers if explicit_workers is not None else (2 if low_prio else DEFAULT_WORKERS)
            removed = run_dedupe(
                target_dir, db, args.recursive, patterns,
                apply=args.apply, quarantine=args.quarantine, workers=workers,
                hwaccel_mode=args.hwaccel,
                use_ai=use_ai, model=args.model, effort=args.effort,
                ai_workers=ai_w, rejudge=args.rejudge,
            )
            if args.apply:
                edited += removed
            return 0

        if args.command == "transcode":
            require_binaries("ffmpeg", "ffprobe")
            topts = TranscodeOptions(
                encoder=args.encoder,
                quality=args.quality,
                use_maxrate=not args.no_maxrate,
                max_height=args.max_height,
                convert_webp=not args.keep_webp,
                ffmpeg_threads=ffmpeg_threads,
            )
            converted = run_transcode(
                target_dir, db, args.recursive, patterns,
                dry_run=args.dry_run, convert_webp=not args.keep_webp, workers=workers,
                opts=topts,
            )
            if not args.dry_run:
                edited += converted
            return 0

        if args.command == "review":
            edited += run_review(target_dir, db)
            return 0

        if args.command == "rename":
            require_binaries("agy", "ffmpeg", "ffprobe")
            audit_w = workers if (explicit_workers is not None or low_prio) else DEFAULT_AUDIT_WORKERS
            renamed, pending, _ = run_rename(
                target_dir, db, args.recursive, patterns,
                model=args.model, effort=args.effort,
                workers=workers, batch_size=args.batch_size,
                dry_run=args.dry_run, auto_approve_all=args.auto_approve_all,
                limit=args.limit,
                reanalyze=args.reanalyze,
                audit_workers=audit_w,
            )
            if not args.dry_run:
                edited += renamed
            if not args.dry_run and not args.no_review and pending > 0 and sys.stdin.isatty() and not STOP_EVENT.is_set():
                print()
                edited += run_review(target_dir, db)
            return 0

        if args.command == "run":
            require_binaries("agy", "ffmpeg", "ffprobe")
            if not args.skip_dedupe and not STOP_EVENT.is_set():
                removed = run_dedupe(
                    target_dir, db, args.recursive, patterns,
                    apply=not args.dry_run, quarantine=args.quarantine, workers=dedupe_workers,
                    hwaccel_mode=args.hwaccel,
                    use_ai=not args.no_ai_dedupe, model=args.model, effort=args.effort,
                    ai_workers=workers, rejudge=args.rejudge,
                )
                if not args.dry_run:
                    edited += removed
            if not args.skip_transcode and not STOP_EVENT.is_set():
                topts = TranscodeOptions(
                    encoder=args.encoder,
                    quality=args.quality,
                    use_maxrate=not args.no_maxrate,
                    max_height=args.max_height,
                    convert_webp=not args.keep_webp,
                    ffmpeg_threads=ffmpeg_threads,
                )
                tc_w = workers if (explicit_workers is not None or low_prio) else DEFAULT_TRANSCODE_WORKERS
                converted = run_transcode(
                    target_dir, db, args.recursive, patterns,
                    dry_run=args.dry_run, convert_webp=not args.keep_webp, workers=tc_w,
                    opts=topts,
                )
                if not args.dry_run:
                    edited += converted
            if not STOP_EVENT.is_set():
                renamed, pending, _ = run_rename(
                    target_dir, db, args.recursive, patterns,
                    model=args.model, effort=args.effort,
                    workers=workers, batch_size=args.batch_size,
                    dry_run=args.dry_run, auto_approve_all=args.auto_approve_all,
                    limit=args.limit,
                )
                if not args.dry_run:
                    edited += renamed
                if not args.dry_run and not args.no_review and pending > 0 and sys.stdin.isatty() and not STOP_EVENT.is_set():
                    print()
                    edited += run_review(target_dir, db)
            return 0

        return 0
    except AgyFatalError as exc:
        edited += int(getattr(exc, "edited", 0))
        print(f"\n[!] Stopping immediately: {exc}", file=sys.stderr)
        print(
            "[!] Completed work has been saved to cache. Fix quota/auth (or pass another --model) and re-run to resume.",
            file=sys.stderr,
        )
        return 2
    finally:
        db.close()
        _print_backup_reminder(edited)
