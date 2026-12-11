"""Antigravity (agy) multimodal analysis, searchable filename builder, and interactive approval reviewer."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import termios
import textwrap
import threading
import tty
from pathlib import Path
from typing import Any

from . import (
    AGY_DIRECT_MAX_BYTES,
    AGY_NATIVE_EXTS,
    AGY_TIMEOUT_SECONDS,
    IGNORE_FILENAME,
    MAX_FILENAME_BYTES,
    RE_WHITESPACE,
    STOP_EVENT,
    TARGET_STEM_BYTES,
    ProgressBar,
    get_ffmpeg_threads,
    get_tmp_dir,
)
from .cache import CacheDB
from .discovery import (
    append_ignore_pattern,
    clean_text,
    discover_files,
    media_class,
    unique_target_path,
    utf8_truncate_words,
)
from .media import inspect_media

AGY_BATCH_SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "is_human_filename": {
                            "type": "boolean",
                            "description": (
                                "True if the existing filename looks like an intentional human-written title worth "
                                "asking before overwriting. False if it is scraped, auto-generated, a random/hash/base64 "
                                "ID (e.g. 'FLAZHTxXwAQJ-ni', '02d88284...', '9h3lba7gphx41'), a camera/app name "
                                "('IMG_1234', 'signal-2025-...', 'Screenshot_...', 'SnapInsta.to_...', 'unknown-10'), "
                                "a repost-bot/URL dump ('Video by ...', 'chaotic memes - Real [12345]', 't.co/...'), "
                                "or generic ('video.mp4')."
                            ),
                        },
                        "useful_filename_terms": {
                            "type": "string",
                            "description": (
                                "ONLY meaningful human-written words from the existing filename worth keeping in the "
                                "new name. MUST OMIT all random/hash/base64 IDs ('FLAZHTxXwAQJ-ni'), YouTube/Reddit/Twitter "
                                "IDs ('[V4A37PDduls]', '-v0-dgot0w3rjy391'), timestamps, app prefixes, URLs, and handles. "
                                "Return empty string if the existing filename has no meaningful human words."
                            ),
                        },
                        "exact_text": {
                            "type": "string",
                            "description": (
                                "Meaningful visible captions, dialogue subtitles, tweets, or signs that are part of "
                                "the meme/content verbatim. EXCLUDE boilerplate noise: copyright/fair-use disclaimers "
                                "('I do not own...'), restoration/uploader credits, watermarks, 'Like/Share/Subscribe', "
                                "phone status bars (carrier/time/battery), generic UI chrome ('Follow', 'Reply to...', "
                                "'Haha'), post dates/timestamps ('Jun 5', '13 h'), engagement counts ('20.5k', '5 Awards'), "
                                "generic news/link-preview domain headers ('UNILAD.CO.UK', 'DAILYMAIL.CO.UK' unless the "
                                "outlet itself is part of the joke like The Onion), and unknown/random social media "
                                "usernames/handles (KEEP the author only if they are a notable public figure, brand, "
                                "or iconic account like Elon Musk/Donald Trump/dril, or if the username is part of the "
                                "joke). Return empty string if only boilerplate text appears."
                            ),
                        },
                        "audio_transcript": {
                            "type": "string",
                            "description": "Full verbatim spoken dialogue, lyrics, and notable sound effects (empty for silent images).",
                        },
                        "audio_keywords": {
                            "type": "string",
                            "description": "Most memorable spoken quote(s), song title + artist, or soundbite phrase someone would search for — keep complete iconic quotes intact (empty if silent).",
                        },
                        "characters": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "People, celebrities, fictional characters, animals, or archetypes actually depicted in "
                                "the meme. OMIT tiny social-media profile-picture avatars and generic placeholders like "
                                "'Twitter user' or 'TikTok user' unless the avatar itself is part of the joke."
                            ),
                        },
                        "setting": {
                            "type": "string",
                            "description": "Location, environment, and visual scene.",
                        },
                        "joke_or_template": {
                            "type": "string",
                            "description": "Name of the meme template and concise explanation of the joke/punchline.",
                        },
                        "keywords": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "High-value search keywords, synonyms, objects, emotions, references, and vibes.",
                        },
                    },
                    "required": [
                        "path",
                        "is_human_filename",
                        "useful_filename_terms",
                        "exact_text",
                        "audio_transcript",
                        "audio_keywords",
                        "characters",
                        "setting",
                        "joke_or_template",
                        "keywords",
                    ],
                },
            }
        },
        "required": ["items"],
    },
    separators=(",", ":"),
)


def _make_agy_preview(path: Path) -> Path | None:
    """Create a small H.264/AAC .mp4 preview in cache tmp dir for oversized or non-native media."""
    ext = path.suffix.lower()
    mclass = media_class(path)
    try:
        size = path.stat().st_size
    except OSError:
        return None

    needs_preview = (size > AGY_DIRECT_MAX_BYTES) or (ext not in AGY_NATIVE_EXTS)
    if not needs_preview:
        return None

    tmp_dir = get_tmp_dir()
    tag = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:12]

    if mclass == "video":
        out = tmp_dir / f"preview_{tag}.mp4"
        threads = get_ffmpeg_threads()
        t_args = ["-threads", str(threads)] if threads else []
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(path),
            "-t", "120",
            *t_args,
            "-vf", "scale='min(480,iw)':-2,fps=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "30", "-preset", "veryfast",
            "-c:a", "aac", "-b:a", "64k", "-ac", "1", "-ar", "22050",
            "-movflags", "+faststart",
            str(out),
        ]
    elif mclass == "audio":
        out = tmp_dir / f"preview_{tag}.mp3"
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(path),
            "-t", "180",
            "-vn", "-c:a", "libmp3lame", "-b:a", "64k", "-ac", "1",
            str(out),
        ]
    elif mclass == "image":
        out = tmp_dir / f"preview_{tag}.jpg"
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(path),
            "-frames:v", "1",
            "-vf", "scale='min(1280,iw)':-2",
            "-q:v", "4",
            str(out),
        ]
    else:
        return None

    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    if r.returncode == 0 and out.exists() and out.stat().st_size > 0:
        return out
    return None


AGY_AUDIT_SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "violates": {
                            "type": "boolean",
                            "description": "True if this filename violates the naming rules and should be re-analyzed.",
                        },
                        "reason": {
                            "type": "string",
                            "description": "Concise explanation of the rule violation (empty string if violates is false).",
                        },
                    },
                    "required": ["path", "violates", "reason"],
                },
            }
        },
        "required": ["items"],
    },
    separators=(",", ":"),
)

AUDIT_BATCH_SIZE = 25


def audit_filenames_with_agy(
    candidates: list[tuple[Path, str]],
    target_dir: Path,
    model: str,
    effort: str,
) -> dict[Path, tuple[bool, str]]:
    """Fast text-only agy pass judging whether (path, candidate_name) entries violate current naming rules."""
    id_to_path: dict[str, Path] = {}
    lines: list[str] = []
    for idx, (p, name_to_check) in enumerate(candidates, 1):
        cid = f"f{idx}"
        id_to_path[cid] = p
        lines.append(f"- {cid}: {name_to_check}")

    prompt = (
        "Audit ONLY the candidate filename text after each ID listed below against the meme-naming rules. "
        "Do NOT call read_file, do NOT inspect any files, and do NOT run commands.\n\n"
        "Mark `violates: true` if a candidate filename clearly contains disallowed noise:\n"
        "1. Copyright/fair-use disclaimers ('I do not own...', 'All rights reserved'), restoration/uploader credits, "
        "video watermarks, 'Like/Share/Subscribe', phone status bars (carrier/time/battery like 'T-Mobile 4 16 PM 4%'), "
        "or generic UI chrome ('Follow', 'Reply to...', 'Haha', 'ABO').\n"
        "2. Random/unknown social media usernames or @handles, post dates/timestamps ('Jun 5', '13 h', '2 10 AM'), "
        "engagement counts ('5 Awards', '20.5k'), or generic link-preview domain headers ('UNILAD.CO.UK', 'DAILYMAIL.CO.UK') "
        "(NOTE: famous public figures, brands, iconic accounts like Elon Musk/Donald Trump/dril, or joke outlets like The Onion are ALLOWED).\n"
        "3. Profile-picture avatar filler or generic user labels ('profile picture', 'Twitter user', 'TikTok user', "
        "'Facebook commenter', 'Reddit commenter', or a character clearly pulled only from a poster's pfp).\n"
        "4. Raw scraper/platform/4chan/random base64url IDs leaked into the title (e.g., Twitter media IDs like 'FLAZHTxXwAQJ-ni', "
        "Reddit '-v0-dgot0w3rjy391', YouTube IDs like 'V4A37PDduls', 4chan 'Anonymous (ID ...)' / 'No.362050242', or snowflake IDs).\n"
        "5. Meaningful caption/punchline obviously cut off mid-thought because noise above wasted space.\n\n"
        "Return an entry for EVERY ID below with `path` set to the exact ID (e.g. 'f1'), boolean `violates`, and concise `reason`.\n\n"
        "Candidates:\n" + "\n".join(lines)
    )
    cmd = [
        "agy",
        "--print", prompt,
        "--model", model,
        "--effort", effort,
        "--mode", "plan",
        "--output-format", "json",
        "--json-schema", AGY_AUDIT_SCHEMA,
    ]
    r = subprocess.run(
        cmd,
        cwd=str(target_dir),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=AGY_TIMEOUT_SECONDS,
    )
    if r.returncode != 0:
        raise RuntimeError(f"agy exited {r.returncode}: {(r.stderr or r.stdout)[:400]}")

    payload = json.loads(r.stdout)
    structured = payload.get("structured_output")
    if not structured and payload.get("response"):
        structured = json.loads(payload["response"])
    if not isinstance(structured, dict) or not isinstance(structured.get("items"), list):
        raise RuntimeError(f"Unexpected agy audit structure: {str(payload)[:300]}")

    out: dict[Path, tuple[bool, str]] = {}
    for item in structured["items"]:
        cid = str(item.get("path", "")).strip()
        orig = id_to_path.get(cid)
        if orig is not None:
            out[orig] = (bool(item.get("violates")), str(item.get("reason") or "").strip())
    return out


def analyze_batch_with_agy(
    batch: list[tuple[Path, str]],
    target_dir: Path,
    model: str,
    effort: str,
) -> dict[Path, dict[str, Any]]:
    """Invoke headless `agy --print --mode plan --json-schema` on a batch of (path, existing_filename)."""
    previews: dict[Path, Path] = {}
    read_map: dict[str, Path] = {}
    lines: list[str] = []

    try:
        for orig_path, existing_name in batch:
            preview = _make_agy_preview(orig_path)
            inspect_path = preview if preview else orig_path
            if preview:
                previews[orig_path] = preview
            read_map[str(inspect_path)] = orig_path
            read_map[str(orig_path)] = orig_path
            lines.append(f"- {inspect_path}  (existing_filename: {existing_name!r})")

        prompt = (
            "Call read_file in parallel on EVERY file listed below, inspect the visual content, on-screen text, "
            "and audio/music/dialogue (if video/audio), and return JSON matching the schema.\n"
            "Rules:\n"
            "1. Do NOT modify or run commands on any files.\n"
            "2. Set each item's `path` to the exact file path listed below.\n"
            "3. `is_human_filename` & `useful_filename_terms`: inspect `existing_filename`. "
            "Set `is_human_filename=true` ONLY if it has a real human-written title; set `false` for random/base64/hash/numeric IDs "
            "(like 'FLAZHTxXwAQJ-ni.png', '02d88284...jpg', '9h3lba7gphx41.webp'), camera/app names ('IMG_...', 'signal-2025-...', "
            "'Screenshot_...', 'SnapInsta.to_...', 'unknown-10'), repost dumps ('Video by ...', 't.co/...', 'chaotic memes - Real [...]'), "
            "or generic names ('video.mp4'). Put ONLY genuine human title words into `useful_filename_terms` — NEVER include random IDs, "
            "YouTube/Reddit/Twitter IDs ('[V4A37PDduls]', '-v0-dgot0w3rjy391'), timestamps, handles, or URLs (use '' if none).\n"
            "4. `exact_text`: copy ONLY meaningful visible captions, subtitles, tweets, or signs that are part of the meme/joke verbatim. "
            "OMIT boilerplate noise that nobody searches for: copyright/fair-use disclaimers ('I do not own the shown footage', 'All rights reserved'), "
            "restoration/uploader credits, video watermarks, 'Like/Share/Subscribe' overlays, phone status bars (carrier/time/battery), "
            "generic app UI chrome ('Follow', 'Reply to...', 'Haha'), post dates/timestamps ('Jun 5', '4:16 PM', '13 h'), engagement counts ('20.5k', '5 Awards'), "
            "generic news/link-preview domain headers ('UNILAD.CO.UK', 'DAILYMAIL.CO.UK' unless the outlet itself is part of the joke like The Onion), "
            "and unknown/random social media usernames/display names (ONLY keep an author's name/handle if they are a notable public figure, brand, or iconic account "
            "like Elon Musk, Donald Trump, dril, etc., or if the username itself is part of the joke). Leave empty if no meaningful text appears.\n"
            "5. `audio_transcript`: transcribe spoken dialogue, recognizable song lyrics/title, and notable sound effects.\n"
            "6. `audio_keywords`: concise searchable audio highlight — keep complete iconic quotes, song title + artist, or soundbite phrases intact.\n"
            "7. `characters`: list only people, celebrities, fictional characters, or animals actually depicted in the meme — "
            "OMIT tiny social-media profile-picture avatars and generic filler like 'Twitter user' or 'TikTok user' unless the avatar is part of the joke.\n"
            "8. `setting`, `joke_or_template`, `keywords`: be specific and rich with searchable names, "
            "shows/movies/games, locations, meme templates, emotions, and synonyms someone would type to find this meme.\n\n"
            "Files:\n" + "\n".join(lines)
        )

        cmd = [
            "agy",
            "--print", prompt,
            "--model", model,
            "--effort", effort,
            "--mode", "plan",
            "--output-format", "json",
            "--json-schema", AGY_BATCH_SCHEMA,
        ]
        if previews:
            cmd.extend(["--add-dir", str(get_tmp_dir())])

        r = subprocess.run(
            cmd,
            cwd=str(target_dir),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=AGY_TIMEOUT_SECONDS,
        )
        if r.returncode != 0:
            raise RuntimeError(f"agy exited {r.returncode}: {(r.stderr or r.stdout)[:400]}")

        payload = json.loads(r.stdout)
        structured = payload.get("structured_output")
        if not structured and payload.get("response"):
            structured = json.loads(payload["response"])
        if not isinstance(structured, dict) or not isinstance(structured.get("items"), list):
            raise RuntimeError(f"Unexpected agy response structure: {str(payload)[:300]}")

        results: dict[Path, dict[str, Any]] = {}
        for item in structured["items"]:
            raw_p = str(item.get("path", "")).strip()
            orig = read_map.get(raw_p)
            if orig is None:
                base = Path(raw_p).name
                for k, v in read_map.items():
                    if Path(k).name == base:
                        orig = v
                        break
            if orig is not None:
                results[orig] = item
        return results
    finally:
        for preview in previews.values():
            try:
                preview.unlink()
            except OSError:
                pass


def _filter_novel_words(text: str, seen_tokens: set[str]) -> str:
    """Keep words/phrases from text while dropping words already present in seen_tokens."""
    cleaned = clean_text(text)
    if not cleaned:
        return ""
    kept: list[str] = []
    novel_count = 0
    for raw_tok in cleaned.split():
        core = re.sub(r"^[^\w]+|[^\w]+$", "", raw_tok, flags=re.UNICODE).lower()
        if not core:
            continue
        if core in seen_tokens:
            continue
        kept.append(raw_tok)
        seen_tokens.add(core)
        novel_count += 1
    if novel_count == 0:
        return ""
    out = " ".join(kept)
    out = re.sub(r"[()\[\]]+", "", out)
    return RE_WHITESPACE.sub(" ", out).strip(" .,;-_")


def build_searchable_filename(
    analysis: dict[str, Any],
    ext: str,
    max_stem_bytes: int = TARGET_STEM_BYTES,
) -> str:
    """Pack exact text, useful existing title terms, audio highlights, characters, setting, joke, and keywords into <=255B."""
    ext_bytes = len(ext.encode("utf-8"))
    budget = min(max_stem_bytes, MAX_FILENAME_BYTES - ext_bytes - 12)

    seen: set[str] = set()
    segments: list[str] = []

    def _register_tokens(s: str) -> None:
        for tok in re.findall(r"[\w']+", s.lower(), flags=re.UNICODE):
            core = tok.strip("'_")
            if core:
                seen.add(core)

    def _try_add(seg: str, cap: int | None = None) -> None:
        nonlocal budget
        seg = clean_text(seg)
        if not seg or budget <= 4:
            return
        sep = " - " if segments else ""
        avail = budget - len(sep.encode("utf-8"))
        if avail <= 4:
            return
        limit = min(avail, cap) if cap else avail
        piece = utf8_truncate_words(seg, limit)
        if not piece:
            return
        segments.append(piece)
        _register_tokens(piece)
        budget -= len(sep.encode("utf-8")) + len(piece.encode("utf-8"))

    # 1. Exact visible text verbatim (highest priority — up to 115 bytes so keywords still fit)
    exact_text = clean_text(str(analysis.get("exact_text") or ""))
    if exact_text:
        _try_add(exact_text, cap=115)

    # 2. Meaningful human title terms extracted by the model from existing_filename (no gibberish IDs)
    useful_terms = clean_text(str(analysis.get("useful_filename_terms") or ""))
    if useful_terms:
        novel_existing = _filter_novel_words(useful_terms, set(seen))
        if novel_existing:
            _try_add(novel_existing, cap=65)

    # 3. Characters / people
    chars = analysis.get("characters") or []
    if isinstance(chars, list):
        char_str = " ".join(clean_text(str(c)) for c in chars if str(c).strip())
        novel_chars = _filter_novel_words(char_str, set(seen))
        if novel_chars:
            _try_add(novel_chars, cap=55)

    # 4. Audio highlights / transcript snippet (extra room when there's no on-screen text)
    audio_kw = clean_text(str(analysis.get("audio_keywords") or ""))
    audio_tr = clean_text(str(analysis.get("audio_transcript") or ""))
    audio_piece = audio_kw or audio_tr
    if audio_piece:
        novel_audio = _filter_novel_words(audio_piece, set(seen))
        if novel_audio:
            _try_add(novel_audio, cap=95 if not exact_text else 75)

    # 5. Joke/template + setting + keywords packed into remaining budget
    kw_list = analysis.get("keywords") or []
    kw_str = " ".join(clean_text(str(k)) for k in kw_list if str(k).strip()) if isinstance(kw_list, list) else ""
    setting = clean_text(str(analysis.get("setting") or ""))
    joke = clean_text(str(analysis.get("joke_or_template") or ""))

    tail_bits: list[str] = []
    for source in (kw_str, setting, joke):
        if not source or budget <= 8:
            continue
        novel = _filter_novel_words(source, seen)
        if novel:
            tail_bits.append(novel)
    if tail_bits:
        _try_add(" ".join(tail_bits))

    stem = " - ".join(segments).strip(" .,;-_")
    if not stem:
        stem = "unnamed meme"
    stem = utf8_truncate_words(stem, MAX_FILENAME_BYTES - ext_bytes - 12)
    return f"{stem}{ext}"


# Job tuple: (path, sha256, original_filename, bucket, audit_candidate_name)
_RenameJob = tuple[Path, str, str, str, str]


def _chunk_batches(items: list[_RenameJob], batch_size: int) -> list[list[_RenameJob]]:
    """Group small files into batches; keep large videos (>5MB) in single-file batches."""
    small: list[_RenameJob] = []
    large: list[_RenameJob] = []
    for it in items:
        p = it[0]
        try:
            sz = p.stat().st_size
        except OSError:
            sz = 0
        if media_class(p) == "video" and sz > 5 * 1024 * 1024:
            large.append(it)
        else:
            small.append(it)

    batches: list[list[_RenameJob]] = []
    bs = max(1, batch_size)
    for i in range(0, len(small), bs):
        batches.append(small[i : i + bs])
    for it in large:
        batches.append([it])
    return batches


def run_rename(
    target_dir: Path,
    db: CacheDB,
    recursive: bool,
    patterns: list[str],
    model: str,
    effort: str,
    workers: int,
    batch_size: int,
    dry_run: bool,
    auto_approve_all: bool,
    limit: int | None,
    reanalyze: str | None = None,
) -> tuple[int, int, int]:
    """Analyze uncached files with agy, auto-rename scraped files, queue human-named files.

    reanalyze modes (targeting BOTH status='renamed' and status='pending_approval' files):
      - 'filename': fast text-only rule audit of current/proposed names, then fresh multimodal
                    re-analysis only on violators (renames 'renamed' files, updates 'pending_approval').
      - 'full': fresh multimodal re-analysis on all 'renamed' and 'pending_approval' files.
    """
    files = discover_files(target_dir, recursive, patterns)
    if not files:
        print("No eligible media files found.")
        return (0, 0, 0)

    to_process: list[_RenameJob] = []
    already_done = 0
    already_pending = 0

    for p in files:
        try:
            sha, _, _ = inspect_media(p, db, need_dhash=False)
        except OSError:
            continue
        existing = db.get_file(sha)
        if existing:
            st = existing["status"]
            if st in {"renamed", "kept"}:
                if existing["current_path"] != str(p):
                    db.update_status_and_path(sha, st, p)
                if reanalyze and st == "renamed":
                    orig_name = Path(existing["original_path"]).name
                    to_process.append((p, sha, orig_name, "renamed", p.name))
                    if limit is not None and len(to_process) >= limit:
                        break
                    continue
                already_done += 1
                continue
            if st == "pending_approval":
                if existing["current_path"] != str(p):
                    db.update_status_and_path(sha, st, p)
                if reanalyze:
                    audit_name = existing["proposed_name"] or p.name
                    to_process.append((p, sha, p.name, "pending_approval", audit_name))
                    if limit is not None and len(to_process) >= limit:
                        break
                    continue
                already_pending += 1
                continue
        if reanalyze:
            continue
        to_process.append((p, sha, p.name, "new", p.name))
        if limit is not None and len(to_process) >= limit:
            break

    if reanalyze == "filename":
        n_ren = sum(1 for x in to_process if x[3] == "renamed")
        n_pend = sum(1 for x in to_process if x[3] == "pending_approval")
        print(
            f"[rename] Auditing {len(to_process)} name(s) against rules "
            f"({n_ren} renamed, {n_pend} pending review | filename-only, {model}/{effort})..."
        )
        if not to_process:
            return (0, already_pending, 0)

        audit_chunks = [to_process[i : i + AUDIT_BATCH_SIZE] for i in range(0, len(to_process), AUDIT_BATCH_SIZE)]
        violators: list[_RenameJob] = []
        audit_errors = 0
        audit_lock = threading.Lock()

        with ProgressBar(len(to_process), label="audit") as audit_bar:
            def _audit_chunk(chunk: list[_RenameJob]) -> None:
                nonlocal audit_errors
                if STOP_EVENT.is_set():
                    return
                candidates = [(x[0], x[4]) for x in chunk]
                try:
                    verdicts = audit_filenames_with_agy(candidates, target_dir, model, effort)
                except Exception as exc:
                    with audit_lock:
                        audit_errors += len(chunk)
                    audit_bar.advance(
                        len(chunk),
                        message=f"  [!] Filename audit batch failed: {exc}",
                        stream=sys.stderr,
                    )
                    return
                with audit_lock:
                    for entry in chunk:
                        p, _, _, bucket, audit_name = entry
                        violates, reason = verdicts.get(p, (False, ""))
                        if violates:
                            violators.append(entry)
                            tag = "PENDING" if bucket == "pending_approval" else "RENAMED"
                            audit_bar.advance(
                                1,
                                message=f"  VIOLATION [{tag}] {audit_name}\n      why: {reason}",
                            )
                        else:
                            audit_bar.advance(1)

            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
                futs = [ex.submit(_audit_chunk, c) for c in audit_chunks]
                for f in concurrent.futures.as_completed(futs):
                    f.result()

        v_ren = sum(1 for x in violators if x[3] == "renamed")
        v_pend = sum(1 for x in violators if x[3] == "pending_approval")
        print(
            f"[rename] Filename audit complete: {len(violators)}/{len(to_process)} violated rules "
            f"({v_ren} renamed, {v_pend} pending review | {audit_errors} audit errors)."
        )
        if not violators:
            return (0, already_pending, audit_errors)
        if dry_run:
            print(f"[rename] Dry-run only — {len(violators)} file(s) would be freshly re-analyzed.")
            return (0, already_pending, audit_errors)
        to_process = violators

    mode_tag = f" [reanalyze:{reanalyze}]" if reanalyze else ""
    print(
        f"[rename]{mode_tag} {len(files)} eligible | {already_done} already processed | "
        f"{already_pending} pending approval | {len(to_process)} to analyze with {model} ({effort})"
    )
    if not to_process:
        return (0, already_pending, 0)

    batches = _chunk_batches(to_process, batch_size)
    auto_renamed = 0
    queued_approval = 0
    errors = 0
    lock = threading.Lock()

    with ProgressBar(len(to_process), label="rename") as bar:
        def _handle_result(
            p: Path,
            sha: str,
            bucket: str,
            analysis: dict[str, Any],
        ) -> None:
            nonlocal auto_renamed, queued_approval
            kind = "human" if analysis.get("is_human_filename") else "scraped"
            proposed = build_searchable_filename(analysis, p.suffix.lower())
            st = p.stat()

            rec = {
                "sha256": sha,
                "original_path": str(p),
                "current_path": str(p),
                "dir_path": str(p.parent),
                "file_size": st.st_size,
                "mtime": st.st_mtime,
                "name_kind": kind,
                "status": "pending_approval",
                "model": model,
                "effort": effort,
                "exact_text": str(analysis.get("exact_text") or ""),
                "audio_transcript": str(analysis.get("audio_transcript") or ""),
                "audio_keywords": str(analysis.get("audio_keywords") or ""),
                "characters": ", ".join(str(x) for x in (analysis.get("characters") or [])),
                "setting": str(analysis.get("setting") or ""),
                "joke_or_template": str(analysis.get("joke_or_template") or ""),
                "keywords": ", ".join(str(x) for x in (analysis.get("keywords") or [])),
                "proposed_name": proposed,
            }

            # Apply directly on disk if: already renamed (reanalyze), model says non-human filename, or --auto-approve-all.
            should_apply = (bucket == "renamed") or (kind == "scraped") or auto_approve_all
            if should_apply:
                action_label = "REANALYZE" if bucket == "renamed" else "AUTO"
                history_action = "reanalyze_rename" if bucket == "renamed" else "auto_rename"
                if dry_run:
                    with lock:
                        auto_renamed += 1
                    bar.advance(1, message=f"  DRY-RUN {action_label:9s} {p.name}\n      -> {proposed}")
                    return
                with lock:
                    dest = p if p.name == proposed else unique_target_path(p.with_name(proposed), sha256_hint=sha)
                    if dest != p:
                        p.rename(dest)
                        db.record_history(sha, p, dest, history_action)
                    rec["current_path"] = str(dest)
                    rec["status"] = "renamed"
                    db.upsert_file(rec)
                    auto_renamed += 1
                bar.advance(1, message=f"  {action_label:9s} {p.name}\n      -> {dest.name}")
            else:
                if not dry_run:
                    db.upsert_file(rec)
                with lock:
                    queued_approval += 1
                if bucket == "pending_approval":
                    tag = "DRY-RUN REFRESH" if dry_run else "REFRESH REVIEW "
                else:
                    tag = "DRY-RUN REVIEW " if dry_run else "QUEUED REVIEW  "
                bar.advance(1, message=f"  {tag} {p.name}\n      ?> {proposed}")

        def _process_batch(batch: list[_RenameJob]) -> None:
            nonlocal errors
            if STOP_EVENT.is_set():
                return
            agy_input = [(p, orig_name) for p, _, orig_name, _, _ in batch]
            results: dict[Path, dict[str, Any]] = {}
            try:
                results = analyze_batch_with_agy(agy_input, target_dir, model, effort)
            except Exception as exc:
                bar.log(f"  [!] Batch call failed ({len(batch)} files): {exc}", stream=sys.stderr)

            for p, sha, orig_name, bucket, _ in batch:
                if STOP_EVENT.is_set():
                    return
                if p not in results:
                    try:
                        single = analyze_batch_with_agy([(p, orig_name)], target_dir, model, effort)
                        if p in single:
                            results[p] = single[p]
                    except Exception as exc:
                        with lock:
                            errors += 1
                        bar.advance(1, message=f"  [!] Failed {p.name}: {exc}", stream=sys.stderr)
                        continue
                if p in results:
                    try:
                        _handle_result(p, sha, bucket, results[p])
                    except Exception as exc:
                        with lock:
                            errors += 1
                        bar.advance(1, message=f"  [!] Rename failed for {p.name}: {exc}", stream=sys.stderr)
                else:
                    with lock:
                        errors += 1
                    bar.advance(1, message=f"  [!] No analysis returned for {p.name}", stream=sys.stderr)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = [ex.submit(_process_batch, b) for b in batches]
            for f in concurrent.futures.as_completed(futs):
                f.result()

    total_pending = len(db.list_pending(target_dir)) if not dry_run else (already_pending + queued_approval)
    print(
        f"\n[rename] Done: {auto_renamed} renamed, {queued_approval} queued/refreshed for review "
        f"({total_pending} total pending), {errors} errors."
    )
    return (auto_renamed, total_pending, errors)


# ANSI helpers for interactive review UI
_RESET = "\033[0m"
_BOLD = "\033[1m"
_DIM = "\033[2m"
_RED = "\033[31m"
_GREEN = "\033[32m"
_YELLOW = "\033[33m"
_CYAN = "\033[36m"
_CLEAR_SCREEN = "\033[2J\033[H"


def _read_single_key(prompt_text: str, use_raw: bool) -> str:
    """Read one keypress on an interactive TTY (no Enter needed), or fall back to input()."""
    if not use_raw:
        raw = input(prompt_text).strip()
        return raw if raw else "y"
    sys.stdout.write(prompt_text)
    sys.stdout.flush()
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        ch = sys.stdin.read(1)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
    sys.stdout.write("\n")
    sys.stdout.flush()
    if ch in ("\x03", "\x04"):  # Ctrl+C / Ctrl+D
        raise KeyboardInterrupt
    if ch in ("\r", "\n"):
        return "y"
    return ch


def _wrap_block(text: str, width: int, indent: str = "    ") -> list[str]:
    clean = RE_WHITESPACE.sub(" ", text.replace("\n", " ").replace("\r", " ")).strip()
    if not clean:
        return []
    wrap_w = max(30, width - len(indent))
    return [indent + line for line in textwrap.wrap(clean, width=wrap_w, break_long_words=True, break_on_hyphens=False)]


def _render_review_card(
    idx: int,
    total: int,
    cur: Path,
    row: dict[str, Any],
    stats: dict[str, int],
    notice: str,
    use_color: bool,
) -> str:
    cols = shutil.get_terminal_size((100, 30)).columns
    width = min(cols, 110)
    rule = "─" * max(40, width)

    def c(code: str, s: str) -> str:
        return f"{code}{s}{_RESET}" if use_color else s

    lines: list[str] = []
    n_app = stats["approved"]
    n_redo = stats["redone"]
    n_kept = stats["kept"]
    n_skip = stats["skipped"]
    progress = (
        f"  {c(_GREEN, f'✓ {n_app} renamed')}  "
        f"{c(_YELLOW, f'↺ {n_redo} redo')}  "
        f"{c(_DIM, f'· {n_kept} kept  · {n_skip} skipped')}"
    )
    lines.append(f"{c(_BOLD + _CYAN, 'meme-namer review')}  {c(_BOLD, f'[{idx}/{total}]')}{progress}")
    lines.append(c(_DIM, rule))

    if notice:
        lines.append(c(_YELLOW, f"  {notice}"))
        lines.append("")

    # Current filename
    lines.append(f"  {c(_BOLD + _RED, 'CURRENT NAME:')}")
    lines.extend(c(_BOLD, ln) for ln in _wrap_block(cur.name, width))
    lines.append("")

    # Proposed filename (highlight segments & show byte count)
    proposed = str(row["proposed_name"])
    prop_bytes = len(proposed.encode("utf-8"))
    lines.append(f"  {c(_BOLD + _GREEN, 'NEW NAME:')}  {c(_DIM, f'({prop_bytes}/255 bytes)')}")
    stem = Path(proposed).stem
    ext = Path(proposed).suffix
    parts = [p.strip() for p in stem.split(" - ") if p.strip()]
    if len(parts) > 1:
        for pi, part in enumerate(parts):
            suffix = ext if pi == len(parts) - 1 else ""
            bullet = "▸ " if pi == 0 else "  "
            wrapped = _wrap_block(f"{part}{suffix}", width, indent="      ")
            if wrapped:
                first = wrapped[0]
                first = "    " + c(_DIM, bullet) + (c(_BOLD, first[6:]) if pi == 0 else first[6:])
                lines.append(first)
                lines.extend(wrapped[1:])
    else:
        lines.extend(c(_BOLD, ln) for ln in _wrap_block(proposed, width))

    # Context details (single-line sanitized so newlines never break indentation)
    details: list[tuple[str, str]] = []
    for label, key in (("Text ", "exact_text"), ("Audio", "audio_keywords"), ("Chars", "characters")):
        val = RE_WHITESPACE.sub(" ", str(row.get(key) or "").replace("\n", " ")).strip()
        if val:
            details.append((label, val[:180] + ("…" if len(val) > 180 else "")))
    if details:
        lines.append("")
        lines.append(f"  {c(_DIM, 'CONTEXT:')}")
        for label, val in details:
            wrapped = _wrap_block(val, width, indent="            ")
            if wrapped:
                lines.append(f"    {c(_CYAN, label)} : {wrapped[0].lstrip()}")
                lines.extend(wrapped[1:])

    lines.append("")
    lines.append(c(_DIM, rule))
    keys_row1 = (
        f"  {c(_BOLD + _GREEN, '[Enter/y]')} Rename     "
        f"{c(_BOLD + _YELLOW, '[r]')} Redo later    "
        f"{c(_BOLD, '[k]')} Keep current   "
        f"{c(_BOLD, '[p]')} Pin (ignore)"
    )
    keys_row2 = (
        f"  {c(_BOLD, '[e]')} Edit name        "
        f"{c(_BOLD + _CYAN, '[o]')} Open file     "
        f"{c(_BOLD, '[s]')} Skip           "
        f"{c(_BOLD, '[A]')} Rename all    "
        f"{c(_BOLD + _RED, '[q]')} Quit"
    )
    lines.append(keys_row1)
    lines.append(keys_row2)
    return "\n".join(lines)


def _open_file_preview(path: Path) -> str:
    opener = shutil.which("xdg-open") or shutil.which("open")
    if not opener:
        return "No file opener (xdg-open) found on PATH."
    try:
        subprocess.Popen([opener, str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return f"Opened preview: {path.name}"
    except OSError as exc:
        return f"Could not open preview: {exc}"


def run_review(target_dir: Path, db: CacheDB) -> int:
    pending = db.list_pending(target_dir)
    if not pending:
        print("[review] No human-named files pending approval.")
        return 0

    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    stats = {"approved": 0, "redone": 0, "kept": 0, "pinned": 0, "skipped": 0}
    approve_all = False
    quit_requested = False

    for idx, row in enumerate(pending, 1):
        if quit_requested:
            break
        cur = Path(row["current_path"])
        if not cur.exists():
            db.update_status_and_path(row["sha256"], "missing", cur)
            continue

        row_dict = dict(row)
        proposed = row_dict["proposed_name"]
        notice = ""

        while True:
            if approve_all:
                choice = "y"
            else:
                if is_tty:
                    sys.stdout.write(_CLEAR_SCREEN)
                print(_render_review_card(idx, len(pending), cur, row_dict, stats, notice, use_color=is_tty))
                notice = ""
                try:
                    choice = _read_single_key("\n  > ", use_raw=is_tty)
                except (EOFError, KeyboardInterrupt):
                    quit_requested = True
                    break

            if choice == "q":
                quit_requested = True
                break

            if choice == "o":
                notice = _open_file_preview(cur)
                continue

            if choice == "A":
                rem = len(pending) - idx + 1
                try:
                    confirm = input(f"  Rename all {rem} remaining pending files without reviewing? [y/N]: ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    quit_requested = True
                    break
                if confirm != "y":
                    notice = "Cancelled rename-all."
                    continue
                approve_all = True
                choice = "y"

            if choice == "y":
                dest = unique_target_path(cur.with_name(proposed), sha256_hint=row_dict["sha256"])
                if dest != cur:
                    cur.rename(dest)
                    db.record_history(row_dict["sha256"], cur, dest, "approved_rename")
                db.update_status_and_path(row_dict["sha256"], "renamed", dest, proposed_name=dest.name)
                stats["approved"] += 1
                break

            if choice == "r":
                # Reject immediately and return file to the unanalyzed pool (non-blocking)
                db.delete_file(row_dict["sha256"])
                stats["redone"] += 1
                break

            if choice == "e":
                try:
                    custom = input(f"  New name (blank to cancel; keeps {cur.suffix}): ").strip()
                except (EOFError, KeyboardInterrupt):
                    quit_requested = True
                    break
                if not custom:
                    notice = "Edit cancelled."
                    continue
                if not custom.lower().endswith(cur.suffix.lower()):
                    custom = f"{clean_text(custom)}{cur.suffix.lower()}"
                else:
                    stem_part = clean_text(Path(custom).stem)
                    custom = f"{stem_part}{Path(custom).suffix.lower()}"
                dest = unique_target_path(cur.with_name(custom), sha256_hint=row_dict["sha256"])
                if dest != cur:
                    cur.rename(dest)
                    db.record_history(row_dict["sha256"], cur, dest, "edited_rename")
                db.update_status_and_path(row_dict["sha256"], "renamed", dest, proposed_name=dest.name)
                stats["approved"] += 1
                break

            if choice == "p":
                append_ignore_pattern(target_dir, cur.name)
                db.update_status_and_path(row_dict["sha256"], "kept", cur)
                stats["kept"] += 1
                stats["pinned"] += 1
                break

            if choice == "k":
                db.update_status_and_path(row_dict["sha256"], "kept", cur)
                stats["kept"] += 1
                break

            if choice == "s":
                stats["skipped"] += 1
                break

            notice = f"Unknown key {choice!r} — press y, r, k, p, e, o, s, A, or q."

    if is_tty:
        sys.stdout.write(_CLEAR_SCREEN)
    remaining = len(db.list_pending(target_dir))
    print(
        f"[review] Done: {stats['approved']} renamed, {stats['redone']} rejected for redo, "
        f"{stats['kept']} kept ({stats['pinned']} pinned), {stats['skipped']} skipped, {remaining} still pending."
    )
    if stats["redone"] > 0:
        print(f"[review] Run 'meme-namer rename {target_dir}' to re-analyze the {stats['redone']} rejected file(s).")
    return stats["approved"]
