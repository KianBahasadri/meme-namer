"""Duplicate detection, quality ranking, AI visual duplicate auditing, and cleanup."""

from __future__ import annotations

import collections
import concurrent.futures
import hashlib
import json
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import (
    AGY_DIRECT_MAX_BYTES,
    AGY_NATIVE_EXTS,
    AGY_TIMEOUT_SECONDS,
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    DEFAULT_WORKERS,
    DUPLICATES_DIRNAME,
    RE_BRACKET_ID,
    STOP_EVENT,
    AgyFatalError,
    ProgressBar,
    get_tmp_dir,
    raise_for_agy_error,
)
from .cache import CacheDB
from .discovery import classify_filename, discover_files, media_class, sha256_file, unique_target_path
from .media import HWACCEL_VIDEO_CODECS, compute_dhash, ffprobe_media, hamming_distance, resolve_dhash_hwaccel


@dataclass
class MediaItem:
    path: Path
    sha256: str
    probe: dict[str, Any]
    dhash: list[int] = field(default_factory=list)
    mclass: str = ""
    name_kind: str = ""
    mtime: float = 0.0


def quality_score(item: MediaItem) -> tuple[float, int, float]:
    """Higher tuple = better quality copy to KEEP.

    Tuple: (media_quality_score, name_quality_score, -mtime)
    """
    p = item.probe
    ext = item.path.suffix.lower()
    size = p.get("size") or (item.path.stat().st_size if item.path.exists() else 0)
    name_rank = 2.0 if item.name_kind == "human" else 0.0
    if item.name_kind == "human":
        name_rank += min(len(item.path.stem), 120) / 120.0

    if item.mclass == "video":
        w, h = p.get("width", 0), p.get("height", 0)
        pixels = min(w * h, 1920 * 1080)
        res_score = (pixels / (1920 * 1080)) * 2000.0
        has_audio = 1000.0 if p.get("audio_codec") else 0.0
        codec_mult = {
            "av1": 1.5,
            "vp9": 1.35,
            "hevc": 1.35,
            "h265": 1.35,
            "h264": 1.0,
            "vp8": 0.85,
            "mpeg4": 0.7,
        }.get(p.get("video_codec", ""), 0.8)
        dur = max(p.get("duration") or 1.0, 0.5)
        bitrate = p.get("bitrate") or int((size * 8) / dur)
        eff_bpp = (bitrate * codec_mult) / max(pixels * max(p.get("fps") or 24.0, 1.0), 1.0)
        bitrate_score = min(eff_bpp / 0.25, 1.5) * 400.0
        fps_score = min(p.get("fps") or 0.0, 60.0) * 2.0
        total = has_audio + res_score + bitrate_score + fps_score
        return (round(total, 2), int(name_rank * 100), -item.mtime)

    if item.mclass == "image":
        w, h = p.get("width", 0), p.get("height", 0)
        pixels = min(w * h, 4096 * 4096)
        res_score = (pixels / (1920 * 1080)) * 1000.0
        if ext == ".png" or p.get("lossless_webp"):
            fmt_score = 500.0
        elif ext == ".webp":
            fmt_score = 120.0
        elif ext in {".jpg", ".jpeg"}:
            fmt_score = 80.0
        else:
            fmt_score = 50.0
        bpp = (size * 8) / max(w * h, 1)
        bpp_score = min(bpp / 3.0, 1.5) * 200.0
        total = res_score + fmt_score + bpp_score
        return (round(total, 2), int(name_rank * 100), -item.mtime)

    if item.mclass == "audio":
        lossless = 1000.0 if ext in {".flac", ".wav"} else 0.0
        codec_mult = {"opus": 1.5, "aac": 1.25, "vorbis": 1.2, "mp3": 1.0}.get(p.get("audio_codec", ""), 1.0)
        dur = max(p.get("duration") or 1.0, 0.5)
        br = p.get("audio_bitrate") or p.get("bitrate") or int((size * 8) / dur)
        br_score = min((br * codec_mult) / 320_000, 1.5) * 500.0
        sr_score = min((p.get("sample_rate") or 0) / 48000.0, 1.0) * 100.0
        return (round(lossless + br_score + sr_score, 2), int(name_rank * 100), -item.mtime)

    return (float(size), int(name_rank * 100), -item.mtime)


def _format_item_brief(item: MediaItem) -> str:
    p = item.probe
    sz_mb = (p.get("size") or 0) / (1024 * 1024)
    sz_str = f"{sz_mb:.2f}MB" if sz_mb >= 1 else f"{(p.get('size') or 0) / 1024:.0f}KB"
    if item.mclass == "video":
        vc = p.get("video_codec") or "?"
        ac = p.get("audio_codec") or "no-audio"
        br = int((p.get("bitrate") or 0) / 1000)
        return f"{item.path.suffix.lower()} {vc}/{ac} {p.get('width',0)}x{p.get('height',0)} {br}kbps {sz_str}"
    if item.mclass == "image":
        tag = "anim" if p.get("animated") else ("lossless" if (item.path.suffix.lower() == ".png" or p.get("lossless_webp")) else "lossy")
        return f"{item.path.suffix.lower()} {tag} {p.get('width',0)}x{p.get('height',0)} {sz_str}"
    if item.mclass == "audio":
        ac = p.get("audio_codec") or item.path.suffix.lstrip(".")
        br = int((p.get("audio_bitrate") or p.get("bitrate") or 0) / 1000)
        return f"{item.path.suffix.lower()} {ac} {br}kbps {sz_str}"
    return sz_str


def _is_perceptual_match(a: MediaItem, b: MediaItem) -> bool:
    if a.mclass != b.mclass:
        return False
    if not a.dhash or not b.dhash:
        return False

    pa, pb = a.probe, b.probe
    if a.mclass == "image" and bool(pa.get("animated")) != bool(pb.get("animated")):
        return False

    wa, ha = pa.get("width", 0), pa.get("height", 0)
    wb, hb = pb.get("width", 0), pb.get("height", 0)
    if wa and ha and wb and hb:
        ara = wa / ha
        arb = wb / hb
        if abs(ara - arb) / max(ara, arb) > 0.08:
            return False

    if a.mclass == "image":
        return hamming_distance(a.dhash[0], b.dhash[0]) <= 4

    if a.mclass == "video":
        da, db_dur = pa.get("duration", 0.0), pb.get("duration", 0.0)
        if da > 0 and db_dur > 0:
            tol = max(1.0, 0.03 * max(da, db_dur))
            if abs(da - db_dur) > tol:
                return False
        n = min(len(a.dhash), len(b.dhash))
        if n == 0:
            return False
        dists = sorted(hamming_distance(a.dhash[i], b.dhash[i]) for i in range(n))
        median = dists[n // 2]
        return median <= 5 and max(dists) <= 10

    return False


def _normalize_stem_key(path: Path) -> str:
    stem = unicodedata.normalize("NFKC", path.stem).lower()
    stem = re.sub(r"[\s_\-]+", " ", stem).strip()
    return stem


def find_duplicate_groups(items: list[MediaItem], include_perceptual: bool = True) -> list[tuple[str, list[MediaItem]]]:
    """Return list of (reason, group_of_items) with union-find merging."""
    n = len(items)
    parent = list(range(n))
    reasons: dict[int, str] = {}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int, reason: str) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx
            reasons[rx] = reasons.get(rx) or reason

    # 1. Exact SHA-256
    by_sha: dict[str, list[int]] = collections.defaultdict(list)
    for idx, it in enumerate(items):
        by_sha[it.sha256].append(idx)
    for idxs in by_sha.values():
        if len(idxs) > 1:
            for j in idxs[1:]:
                union(idxs[0], j, "exact-sha256")

    # 2. Same embedded [source_id] within same media class & animation state (and compatible duration)
    by_bid: dict[tuple[str, bool, str], list[int]] = collections.defaultdict(list)
    for idx, it in enumerate(items):
        m = RE_BRACKET_ID.search(it.path.stem)
        if m:
            key = (it.mclass, bool(it.probe.get("animated")), m.group(1))
            by_bid[key].append(idx)
    for idxs in by_bid.values():
        if len(idxs) > 1:
            for i in range(len(idxs)):
                for j in range(i + 1, len(idxs)):
                    ia, ib = items[idxs[i]], items[idxs[j]]
                    da, db_dur = ia.probe.get("duration", 0.0), ib.probe.get("duration", 0.0)
                    if da > 0 and db_dur > 0 and abs(da - db_dur) > max(2.0, 0.08 * max(da, db_dur)):
                        continue
                    union(idxs[i], idxs[j], "same-source-id")

    # 3. Same normalized stem within same media class & animation state
    by_stem: dict[tuple[str, bool, str], list[int]] = collections.defaultdict(list)
    for idx, it in enumerate(items):
        key = (it.mclass, bool(it.probe.get("animated")), _normalize_stem_key(it.path))
        by_stem[key].append(idx)
    for idxs in by_stem.values():
        if len(idxs) > 1:
            for i in range(len(idxs)):
                for j in range(i + 1, len(idxs)):
                    ia, ib = items[idxs[i]], items[idxs[j]]
                    if ia.mclass == "video":
                        da, db_dur = ia.probe.get("duration", 0.0), ib.probe.get("duration", 0.0)
                        if da > 0 and db_dur > 0 and abs(da - db_dur) > max(1.5, 0.05 * max(da, db_dur)):
                            continue
                    if ia.dhash and ib.dhash and not _is_perceptual_match(ia, ib):
                        continue
                    union(idxs[i], idxs[j], "same-stem-reencode")

    # 4. Perceptual dHash matching (bucketed via 8x8-bit bands for fast lookup)
    if include_perceptual:
        buckets: dict[tuple[str, bool, int, int], list[int]] = collections.defaultdict(list)
        for idx, it in enumerate(items):
            if not it.dhash:
                continue
            h0 = it.dhash[0]
            anim = bool(it.probe.get("animated"))
            for band in range(8):
                val = (h0 >> (band * 8)) & 0xFF
                buckets[(it.mclass, anim, band, val)].append(idx)

        seen_pairs: set[tuple[int, int]] = set()
        for idxs in buckets.values():
            if len(idxs) < 2 or len(idxs) > 250:
                continue
            for i in range(len(idxs)):
                for j in range(i + 1, len(idxs)):
                    a, b = idxs[i], idxs[j]
                    if a > b:
                        a, b = b, a
                    if (a, b) in seen_pairs or find(a) == find(b):
                        continue
                    seen_pairs.add((a, b))
                    if _is_perceptual_match(items[a], items[b]):
                        union(a, b, "perceptual-reencode")

    groups_map: dict[int, list[MediaItem]] = collections.defaultdict(list)
    for idx, it in enumerate(items):
        groups_map[find(idx)].append(it)

    result: list[tuple[str, list[MediaItem]]] = []
    for root, grp in groups_map.items():
        if len(grp) > 1:
            grp.sort(key=quality_score, reverse=True)
            result.append((reasons.get(root, "duplicate"), grp))
    return result


AGY_DEDUPE_SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {
            "duplicate_clusters": {
                "type": "array",
                "description": (
                    "Each cluster of candidates that are genuinely the SAME meme/video/image "
                    "(same visual content and same caption text). Omit distinct memes."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "keep_id": {
                            "type": "string",
                            "description": (
                                "Candidate ID (e.g. 'c1') with the highest TRUE perceived visual quality "
                                "(sharpest details/text, least blur/blocking/artifacts, cleanest framing, intact audio)."
                            ),
                        },
                        "remove_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Candidate IDs that are lower-quality redundant copies of keep_id.",
                        },
                        "reason": {
                            "type": "string",
                            "description": "Concise visual comparison explaining why keep_id looks better than remove_ids.",
                        },
                    },
                    "required": ["keep_id", "remove_ids", "reason"],
                },
            },
            "distinct_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Candidate IDs that are NOT duplicates of any other candidate "
                    "(e.g. same template with different caption text, different edit, or different clip)."
                ),
            },
            "distinct_reason": {
                "type": "string",
                "description": "If distinct_ids is non-empty, concise reason why they are distinct (empty string otherwise).",
            },
        },
        "required": ["duplicate_clusters", "distinct_ids", "distinct_reason"],
    },
    separators=(",", ":"),
)


def _dedupe_group_key(shas: list[str], model: str, effort: str) -> str:
    payload = f"v1|{model}|{effort}|" + ",".join(sorted(set(shas)))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _prepare_dedupe_inspection_files(
    item: MediaItem,
    tmp_dir: Path,
    tag_prefix: str,
    hwaccel: tuple[str, list[str], list[str]] | None = None,
) -> tuple[list[Path], list[Path]]:
    """Return (paths_for_agy, temp_files_to_cleanup) preserving native sharpness for visual comparison."""
    p = item.path
    ext = p.suffix.lower()
    size = item.probe.get("size") or (p.stat().st_size if p.exists() else 0)
    tmp_created: list[Path] = []

    if item.mclass == "video":
        dur = item.probe.get("duration") or 0.0
        fracs = [0.25, 0.65] if dur > 0.6 else [0.0]
        frames: list[Path] = []
        vc = item.probe.get("video_codec") or ""
        use_hw = bool(hwaccel and hwaccel[1] and vc in HWACCEL_VIDEO_CODECS)
        for fi, frac in enumerate(fracs):
            ts = max(0.0, dur * frac)
            out = tmp_dir / f"dedupe_{tag_prefix}_f{fi}.png"
            base_vf = "scale='min(2560,iw)':'min(2560,ih)':force_original_aspect_ratio=decrease"
            ok = False
            attempts: list[tuple[list[str], list[str]]] = []
            if use_hw and hwaccel:
                attempts.append((hwaccel[1], hwaccel[2]))
            attempts.append(([], []))
            for pre_args, in_args in attempts:
                cmd = [
                    "ffmpeg", "-y", "-v", "error",
                    *pre_args,
                    *in_args,
                    "-threads", "1", "-an", "-sn", "-dn",
                    "-ss", f"{ts:.3f}",
                    "-i", str(p),
                    "-frames:v", "1",
                    "-vf", base_vf,
                    str(out),
                ]
                r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=25)
                if r.returncode == 0 and out.exists() and out.stat().st_size > 0:
                    ok = True
                    break
            if ok:
                frames.append(out)
                tmp_created.append(out)
        if frames:
            return (frames, tmp_created)
        if ext in AGY_NATIVE_EXTS and size <= AGY_DIRECT_MAX_BYTES:
            return ([p], tmp_created)
        return ([], tmp_created)

    if item.mclass == "image":
        if ext in {".jpg", ".jpeg", ".png", ".webp", ".gif"} and size <= AGY_DIRECT_MAX_BYTES and not (
            ext == ".webp" and item.probe.get("animated")
        ):
            return ([p], tmp_created)
        out = tmp_dir / f"dedupe_{tag_prefix}.png"
        cmd = [
            "ffmpeg", "-y", "-v", "error", "-threads", "1",
            "-i", str(p),
            "-frames:v", "1",
            "-vf", "scale='min(2560,iw)':'min(2560,ih)':force_original_aspect_ratio=decrease",
            str(out),
        ]
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=25)
        if r.returncode == 0 and out.exists() and out.stat().st_size > 0:
            tmp_created.append(out)
            return ([out], tmp_created)
        return ([p], tmp_created)

    if item.mclass == "audio":
        if ext in {".mp3", ".wav"} and size <= AGY_DIRECT_MAX_BYTES:
            return ([p], tmp_created)
        out = tmp_dir / f"dedupe_{tag_prefix}.mp3"
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(p), "-t", "60",
            "-vn", "-c:a", "libmp3lame", "-b:a", "128k",
            str(out),
        ]
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        if r.returncode == 0 and out.exists() and out.stat().st_size > 0:
            tmp_created.append(out)
            return ([out], tmp_created)
        return ([], tmp_created)

    return ([p] if ext in AGY_NATIVE_EXTS and size <= AGY_DIRECT_MAX_BYTES else [], tmp_created)


def judge_duplicate_group_with_agy(
    candidates: list[MediaItem],
    match_reason: str,
    target_dir: Path,
    model: str,
    effort: str,
    hwaccel: tuple[str, list[str], list[str]] | None = None,
) -> dict[str, Any]:
    """Ask agy to visually inspect candidate duplicates and return SHA-keyed keep/remove/distinct decisions."""
    tmp_dir = get_tmp_dir()
    run_tag = hashlib.sha1(",".join(c.sha256 for c in candidates).encode("utf-8")).hexdigest()[:10]
    tmp_files: list[Path] = []
    id_to_item: dict[str, MediaItem] = {}
    cand_lines: list[str] = []

    try:
        for idx, item in enumerate(candidates, 1):
            cid = f"c{idx}"
            id_to_item[cid] = item
            view_paths, created = _prepare_dedupe_inspection_files(
                item, tmp_dir, f"{run_tag}_{cid}", hwaccel=hwaccel
            )
            tmp_files.extend(created)
            brief = _format_item_brief(item)
            dur = item.probe.get("duration") or 0.0
            dur_str = f" dur={dur:.1f}s" if item.mclass == "video" and dur > 0 else ""
            cand_lines.append(f"- {cid}: filename={item.path.name!r} | specs=[{brief}{dur_str}]")
            for vp in view_paths:
                cand_lines.append(f"    inspect_file: {vp}")

        prompt = (
            "You are visually auditing candidate duplicate memes. Call read_file in parallel on EVERY "
            "`inspect_file` listed below and compare them carefully with your own eyes.\n\n"
            f"Automated pre-match signal: {match_reason}\n\n"
            "Rules:\n"
            "1. Do NOT modify or run commands on any files.\n"
            "2. FIRST verify whether the candidates are genuinely the SAME meme (same visual content AND same caption/text). "
            "If two files share a meme template/background but have DIFFERENT caption text, different edits, or different scenes, "
            "they are NOT duplicates — put distinct files in `distinct_ids` so nothing unique is deleted.\n"
            "3. For true duplicates, pick the single `keep_id` with the highest ACTUAL perceived visual quality:\n"
            "   - DO NOT blindly trust higher pixel dimensions, PNG format, or higher bitrate! A bigger file is often a blurry upscale, "
            "phone screenshot with black bars/UI, or bloated re-encode of a cleaner lower-res original.\n"
            "   - Inspect actual sharpness, crispness of edges and text, fine detail, compression artifacts (blocking/ringing/blur/color banding), "
            "unwanted watermarks, and cropping/black bars.\n"
            "   - For videos, also check audio specs: prefer a copy with intact audio over a silent copy if visuals are comparable.\n"
            "   - Only use technical specs (lossless format, higher native res/bitrate) as a tie-breaker when visuals look indistinguishable.\n"
            "4. Account for EVERY candidate ID (c1, c2, ...) in either `duplicate_clusters` or `distinct_ids` (no ID in two places).\n\n"
            "Candidates:\n" + "\n".join(cand_lines)
        )

        cmd = [
            "agy",
            "--print", prompt,
            "--model", model,
            "--effort", effort,
            "--mode", "plan",
            "--output-format", "json",
            "--json-schema", AGY_DEDUPE_SCHEMA,
        ]
        if tmp_files:
            cmd.extend(["--add-dir", str(tmp_dir)])

        r = subprocess.run(
            cmd,
            cwd=str(target_dir),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=AGY_TIMEOUT_SECONDS,
        )
        if r.returncode != 0:
            raise_for_agy_error(r.returncode, r.stderr, r.stdout)

        payload = json.loads(r.stdout)
        structured = payload.get("structured_output")
        if not structured and payload.get("response"):
            structured = json.loads(payload["response"])
        if not isinstance(structured, dict):
            raise RuntimeError(f"Unexpected agy response: {str(payload)[:300]}")

        assigned: set[str] = set()
        pairs: list[dict[str, Any]] = []
        for cl in structured.get("duplicate_clusters") or []:
            if not isinstance(cl, dict):
                continue
            kid = str(cl.get("keep_id", "")).strip()
            if kid not in id_to_item or kid in assigned:
                continue
            rids: list[str] = []
            for rid_raw in cl.get("remove_ids") or []:
                rid = str(rid_raw).strip()
                if rid in id_to_item and rid != kid and rid not in assigned and rid not in rids:
                    rids.append(rid)
            assigned.add(kid)
            assigned.update(rids)
            if rids:
                pairs.append(
                    {
                        "keep_sha": id_to_item[kid].sha256,
                        "remove_shas": [id_to_item[rid].sha256 for rid in rids],
                        "reason": str(cl.get("reason") or "").strip(),
                    }
                )
            else:
                assigned.discard(kid)

        distinct_shas: list[str] = []
        for did_raw in structured.get("distinct_ids") or []:
            did = str(did_raw).strip()
            if did in id_to_item and did not in assigned:
                assigned.add(did)
                distinct_shas.append(id_to_item[did].sha256)

        for cid, item in id_to_item.items():
            if cid not in assigned:
                distinct_shas.append(item.sha256)

        return {
            "pairs": pairs,
            "distinct_shas": distinct_shas,
            "distinct_reason": str(structured.get("distinct_reason") or "").strip(),
        }
    finally:
        for tf in tmp_files:
            try:
                tf.unlink()
            except OSError:
                pass


def run_dedupe(
    target_dir: Path,
    db: CacheDB,
    recursive: bool,
    patterns: list[str],
    apply: bool,
    quarantine: bool,
    workers: int,
    hwaccel_mode: str = "auto",
    use_ai: bool = True,
    model: str = DEFAULT_MODEL,
    effort: str = DEFAULT_EFFORT,
    ai_workers: int = DEFAULT_WORKERS,
    rejudge: bool = False,
) -> int:
    files = discover_files(target_dir, recursive, patterns)
    if not files:
        print("No eligible media files found.")
        return 0

    max_workers = max(1, workers)
    cached_map = db.load_media_cache_for_dir(target_dir, recursive)

    items: list[MediaItem] = []
    to_fingerprint: list[tuple[Path, int, float, str, str | None, dict[str, Any] | None]] = []

    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        mclass = media_class(p)
        row = cached_map.get(str(p))
        if row and row[0] == st.st_size and abs(row[1] - st.st_mtime) < 0.01:
            sha = row[2]
            probe = json.loads(row[3])
            dhash = json.loads(row[4])
            if dhash or mclass in {"audio", "doc"} or (mclass == "video" and not probe.get("video_codec")):
                items.append(
                    MediaItem(
                        path=p,
                        sha256=sha,
                        probe=probe,
                        dhash=dhash,
                        mclass=mclass,
                        name_kind=classify_filename(p.name),
                        mtime=st.st_mtime,
                    )
                )
                continue
            to_fingerprint.append((p, st.st_size, st.st_mtime, mclass, sha, probe if probe else None))
        else:
            to_fingerprint.append((p, st.st_size, st.st_mtime, mclass, None, None))

    # LPT scheduling: process videos (largest first), then images (largest first), then audio/docs.
    class_prio = {"video": 0, "image": 1, "audio": 2, "doc": 3, "other": 4}
    to_fingerprint.sort(key=lambda j: (class_prio.get(j[3], 4), -j[1]))

    cached_count = len(items)
    todo_count = len(to_fingerprint)
    rem_videos = sum(1 for j in to_fingerprint if j[3] == "video")
    rem_other = todo_count - rem_videos

    hwaccel = resolve_dhash_hwaccel(hwaccel_mode) if rem_videos > 0 else ("cpu", [], [])
    decode_info = f", decode={hwaccel[0]}" if rem_videos > 0 else ""
    print(
        f"[dedupe] Inspecting & fingerprinting {len(files)} files "
        f"({cached_count} cached, {todo_count} to compute, {max_workers} workers{decode_info})..."
    )

    def _work(
        job: tuple[Path, int, float, str, str | None, dict[str, Any] | None],
    ) -> tuple[MediaItem | None, tuple[str, int, float, str, str, str] | None, str, float]:
        p, fsize, mtime, mclass, c_sha, c_probe = job
        if STOP_EVENT.is_set():
            return (None, None, mclass, 0.0)
        t0 = time.perf_counter()
        try:
            sha = c_sha if c_sha else sha256_file(p)
            probe = c_probe if c_probe else ffprobe_media(p)
            dhash = compute_dhash(p, probe, hwaccel=hwaccel)
            it = MediaItem(
                path=p,
                sha256=sha,
                probe=probe,
                dhash=dhash,
                mclass=mclass,
                name_kind=classify_filename(p.name),
                mtime=mtime,
            )
            cache_row = (str(p), fsize, mtime, sha, json.dumps(probe), json.dumps(dhash))
            return (it, cache_row, mclass, time.perf_counter() - t0)
        except OSError:
            return (None, None, mclass, time.perf_counter() - t0)

    if to_fingerprint:
        pending_cache_rows: list[tuple[str, int, float, str, str, str]] = []
        done = 0
        start_ts = time.perf_counter()
        last_log = start_ts
        recent_video_dts: collections.deque[float] = collections.deque(maxlen=40)
        recent_other_dts: collections.deque[float] = collections.deque(maxlen=40)
        recent_completions: collections.deque[float] = collections.deque()
        try:
            with ProgressBar(todo_count, label="fingerprint") as fp_bar:
                with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
                    futs = [ex.submit(_work, job) for job in to_fingerprint]
                    for fut in concurrent.futures.as_completed(futs):
                        if STOP_EVENT.is_set():
                            for f in futs:
                                f.cancel()
                            break
                        it, cache_row, mclass, worker_dt = fut.result()
                        done += 1
                        now = time.perf_counter()
                        recent_completions.append(now)
                        if mclass == "video":
                            rem_videos = max(0, rem_videos - 1)
                            if worker_dt > 0:
                                recent_video_dts.append(worker_dt)
                        else:
                            rem_other = max(0, rem_other - 1)
                            if worker_dt > 0:
                                recent_other_dts.append(worker_dt)
                        if it is not None and cache_row is not None:
                            items.append(it)
                            pending_cache_rows.append(cache_row)
                            if len(pending_cache_rows) >= 64:
                                db.put_media_cache_batch(pending_cache_rows)
                                pending_cache_rows.clear()
                        avg_vid = (sum(recent_video_dts) / len(recent_video_dts)) if recent_video_dts else 1.0
                        avg_oth = (sum(recent_other_dts) / len(recent_other_dts)) if recent_other_dts else 0.06
                        rem_total = rem_videos + rem_other
                        eff_workers = max(1, min(max_workers, rem_total))
                        eta = (rem_videos * avg_vid + rem_other * avg_oth) / eff_workers if rem_total else 0.0
                        if not fp_bar.is_tty and (done == todo_count or done % 100 == 0 or (now - last_log) >= 2.0):
                            cutoff = now - 10.0
                            while recent_completions and recent_completions[0] < cutoff:
                                recent_completions.popleft()
                            window = min(now - start_ts, 10.0)
                            rate = len(recent_completions) / max(window, 0.05)
                            fp_bar.advance(
                                1,
                                message=f"  fingerprinted {done}/{todo_count} ({rate:.1f}/s, ETA {eta:.0f}s)",
                                stream=sys.stderr,
                                eta_override=eta,
                            )
                            last_log = now
                        else:
                            fp_bar.advance(1, eta_override=eta)
        finally:
            if pending_cache_rows:
                db.put_media_cache_batch(pending_cache_rows)
                pending_cache_rows.clear()

    if STOP_EVENT.is_set():
        print("[dedupe] Interrupted — saved completed fingerprints to cache.")
        return 0

    groups = find_duplicate_groups(items, include_perceptual=True)
    if not groups:
        print("[dedupe] No duplicates found.")
        return 0

    actions: list[tuple[str, MediaItem, list[MediaItem], str]] = []
    distinct_notices: list[tuple[str, list[MediaItem], str]] = []
    skipped_groups = 0

    ai_todo: list[tuple[int, str, dict[str, list[MediaItem]], list[MediaItem], str]] = []
    ai_resolved: dict[int, tuple[str, dict[str, list[MediaItem]], dict[str, Any]]] = {}

    for gidx, (reason, grp) in enumerate(groups):
        sha_buckets: dict[str, list[MediaItem]] = {}
        for it in grp:
            sha_buckets.setdefault(it.sha256, []).append(it)
        reps = [bucket[0] for bucket in sha_buckets.values()]

        if len(reps) == 1:
            only_bucket = sha_buckets[reps[0].sha256]
            actions.append((reason, only_bucket[0], only_bucket[1:], ""))
        elif not use_ai:
            actions.append((reason, grp[0], grp[1:], ""))
        else:
            gkey = _dedupe_group_key([r.sha256 for r in reps], model, effort)
            cached_dec = None if rejudge else db.get_dedupe_decision(gkey)
            if cached_dec is not None:
                ai_resolved[gidx] = (reason, sha_buckets, cached_dec)
            else:
                ai_todo.append((gidx, reason, sha_buckets, reps, gkey))

    if use_ai and (ai_todo or ai_resolved):
        ai_conc = max(1, min(ai_workers, len(ai_todo))) if ai_todo else 1
        print(
            f"[dedupe] Visually auditing {len(ai_todo) + len(ai_resolved)} non-exact duplicate group(s) "
            f"({len(ai_resolved)} cached, {len(ai_todo)} to judge with {model}/{effort}, {ai_conc} workers)..."
        )
        if ai_todo:
            judged = 0
            judge_fatal: AgyFatalError | None = None
            judge_lock = threading.Lock()

            def _judge_one(
                entry: tuple[int, str, dict[str, list[MediaItem]], list[MediaItem], str],
            ) -> tuple[int, str, dict[str, list[MediaItem]], str, dict[str, Any] | None, str]:
                nonlocal judge_fatal
                gidx, reason, sha_buckets, reps, gkey = entry
                if STOP_EVENT.is_set():
                    return (gidx, reason, sha_buckets, gkey, None, "interrupted")
                try:
                    dec = judge_duplicate_group_with_agy(
                        reps, reason, target_dir, model=model, effort=effort, hwaccel=hwaccel
                    )
                    return (gidx, reason, sha_buckets, gkey, dec, "")
                except AgyFatalError as exc:
                    with judge_lock:
                        if judge_fatal is None:
                            judge_fatal = exc
                        STOP_EVENT.set()
                    return (gidx, reason, sha_buckets, gkey, None, "")
                except Exception as exc:
                    return (gidx, reason, sha_buckets, gkey, None, str(exc))

            with ProgressBar(len(ai_todo), label="judge") as judge_bar:
                with concurrent.futures.ThreadPoolExecutor(max_workers=ai_conc) as ex:
                    futs = [ex.submit(_judge_one, entry) for entry in ai_todo]
                    for fut in concurrent.futures.as_completed(futs):
                        gidx, reason, sha_buckets, gkey, dec, err = fut.result()
                        if STOP_EVENT.is_set():
                            for f in futs:
                                f.cancel()
                            break
                        with judge_lock:
                            judged += 1
                            if dec is not None:
                                db.put_dedupe_decision(gkey, model, effort, dec)
                                ai_resolved[gidx] = (reason, sha_buckets, dec)
                                if not judge_bar.is_tty:
                                    judge_bar.advance(
                                        1,
                                        message=f"  visually judged {judged}/{len(ai_todo)} group(s)",
                                        stream=sys.stderr,
                                    )
                                else:
                                    judge_bar.advance(1)
                            else:
                                skipped_groups += 1
                                judge_bar.advance(
                                    1,
                                    message=f"  [!] AI visual judge failed on group {gidx + 1} (skipping safely): {err}",
                                    stream=sys.stderr,
                                )

            if judge_fatal is not None:
                raise judge_fatal

    if STOP_EVENT.is_set():
        print("[dedupe] Interrupted — saved completed AI verdicts to cache.")
        return 0

    for gidx in sorted(ai_resolved.keys()):
        reason, sha_buckets, dec = ai_resolved[gidx]
        for pair in dec.get("pairs") or []:
            ksha = pair.get("keep_sha")
            rshas = [s for s in (pair.get("remove_shas") or []) if s in sha_buckets and s != ksha]
            if ksha not in sha_buckets:
                continue
            winner = sha_buckets[ksha][0]
            losers = list(sha_buckets[ksha][1:])
            for rs in rshas:
                losers.extend(sha_buckets[rs])
            if losers:
                actions.append((f"{reason} | ai-visual", winner, losers, pair.get("reason") or ""))

        distinct_items: list[MediaItem] = []
        for dsha in dec.get("distinct_shas") or []:
            if dsha not in sha_buckets:
                continue
            bucket = sha_buckets[dsha]
            distinct_items.append(bucket[0])
            if len(bucket) > 1:
                actions.append(("exact-sha256", bucket[0], bucket[1:], ""))
        if distinct_items:
            distinct_notices.append((reason, distinct_items, dec.get("distinct_reason") or ""))

    if distinct_notices:
        print(f"\n[dedupe] AI marked {len(distinct_notices)} false-positive/partial group(s) as DISTINCT (nothing deleted):")
        for d_idx, (mreason, kept, dreason) in enumerate(distinct_notices, 1):
            print(f"  Distinct {d_idx} (matched by {mreason}):")
            for it in kept:
                print(f"    KEEP   [{_format_item_brief(it)}]  {it.path.name}")
            if dreason:
                print(f"    WHY    {dreason}")

    if not actions:
        if skipped_groups:
            print(f"\n[dedupe] No actionable duplicates ({skipped_groups} group(s) skipped due to AI errors).")
        else:
            print("\n[dedupe] No true duplicates to remove.")
        return 0

    total_losers = sum(len(losers) for _, _, losers, _ in actions)
    reclaimed = 0
    print(f"\n[dedupe] {len(actions)} confirmed duplicate group(s) ({total_losers} redundant file(s)):")
    quarantine_dir = target_dir / DUPLICATES_DIRNAME

    for idx, (reason, winner, losers, ai_reason) in enumerate(actions, 1):
        better_name_loser = next((x for x in losers if x.name_kind == "human"), None) if winner.name_kind != "human" else None
        print(f"\n  Group {idx} ({reason}):")
        if ai_reason:
            print(f"    AI     {ai_reason}")
        print(f"    KEEP   [{_format_item_brief(winner)}]  {winner.path.name}")
        for loser in losers:
            reclaimed += loser.probe.get("size") or 0
            verb = "MOVE  " if quarantine else "DELETE"
            print(f"    {verb} [{_format_item_brief(loser)}]  {loser.path.name}")

        if not apply:
            if better_name_loser:
                print(f"    NOTE   would adopt human name stem from: {better_name_loser.path.name}")
            continue

        for loser in losers:
            if not loser.path.exists():
                continue
            if quarantine:
                quarantine_dir.mkdir(parents=True, exist_ok=True)
                dest = unique_target_path(quarantine_dir / loser.path.name)
                shutil.move(str(loser.path), str(dest))
                db.record_history(loser.sha256, loser.path, dest, "quarantine_dupe")
            else:
                loser.path.unlink()
            if loser.sha256 != winner.sha256:
                db.delete_file(loser.sha256)

        if better_name_loser and winner.path.exists():
            new_path = unique_target_path(winner.path.with_name(better_name_loser.path.stem + winner.path.suffix))
            if new_path != winner.path:
                winner.path.rename(new_path)
                db.record_history(winner.sha256, winner.path, new_path, "adopt_dupe_name")
                existing_winner = db.get_file(winner.sha256)
                if existing_winner:
                    db.update_status_and_path(winner.sha256, existing_winner["status"], new_path)
                print(f"    ADOPTED NAME -> {new_path.name}")

    mode_str = "Reclaimed" if apply else "Would reclaim"
    extra = f" ({skipped_groups} group(s) skipped due to AI errors)" if skipped_groups else ""
    print(f"\n[dedupe] {mode_str} {reclaimed / (1024 * 1024):.1f} MB across {total_losers} file(s){extra}.")
    if not apply:
        print("[dedupe] Dry-run only. Re-run with --apply to delete losers (or --apply --quarantine to move to _duplicates/).")
    return total_losers
