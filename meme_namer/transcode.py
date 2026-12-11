"""Codec normalization for universal playback (H.264/AAC MP4, MP3 audio, JPG/PNG images)."""

from __future__ import annotations

import collections
import concurrent.futures
import os
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import (
    STOP_EVENT,
    UNIVERSAL_PIX_FMTS,
    UNIVERSAL_VIDEO_AUDIO_CODECS,
    UNIVERSAL_VIDEO_CODECS,
    UNPOPULAR_AUDIO_EXTS,
    UNPOPULAR_IMAGE_EXTS,
    ProgressBar,
    get_ffmpeg_threads,
)
from .cache import CacheDB
from .discovery import discover_files, media_class, sha256_file, unique_target_path
from .media import ffprobe_media, inspect_media

ENCODER_FFMPEG_MAP = {
    "cpu": "libx264",
    "nvenc": "h264_nvenc",
    "vaapi": "h264_vaapi",
    "qsv": "h264_qsv",
}

DEFAULT_ENCODER_QUALITY = {
    "cpu": 25,
    "nvenc": 30,
    "vaapi": 28,
    "qsv": 28,
}


@dataclass
class TranscodeOptions:
    encoder: str
    quality: int | None = None
    use_maxrate: bool = True
    max_height: int | None = None
    convert_webp: bool = True
    ffmpeg_threads: int | None = None


def plan_transcode(path: Path, probe: dict[str, Any], convert_webp: bool = True) -> tuple[str, str] | None:
    """Return (mode, target_ext) if file should be normalized, else None."""
    ext = path.suffix.lower()
    mclass = media_class(path)

    if mclass == "video":
        vc = probe.get("video_codec", "")
        pf = probe.get("pix_fmt", "")
        ac = probe.get("audio_codec", "")
        if not vc:
            return ("audio_mp3", ".mp3") if ac else None
        video_ok = vc in UNIVERSAL_VIDEO_CODECS and pf in UNIVERSAL_PIX_FMTS
        audio_ok = ac in UNIVERSAL_VIDEO_AUDIO_CODECS
        if ext == ".mp4" and video_ok and audio_ok:
            return None
        if video_ok and audio_ok:
            return ("video_remux", ".mp4")
        if video_ok and not audio_ok:
            return ("video_audio_only", ".mp4")
        return ("video_full", ".mp4")

    if mclass == "audio":
        if ext in UNPOPULAR_AUDIO_EXTS:
            return ("audio_mp3", ".mp3")
        return None

    if mclass == "image":
        if ext == ".webp":
            if not convert_webp:
                return None
            if probe.get("animated"):
                return ("anim_webp_mp4", ".mp4")
            return ("image_png", ".png") if probe.get("lossless_webp") else ("image_jpg", ".jpg")
        if ext in UNPOPULAR_IMAGE_EXTS:
            return ("image_png", ".png") if ext in {".bmp", ".tiff", ".tif"} else ("image_jpg", ".jpg")
        return None

    return None


def verify_encoder(encoder: str) -> None:
    ff_name = ENCODER_FFMPEG_MAP.get(encoder)
    if not ff_name:
        print(f"Error: unknown encoder {encoder!r}", file=sys.stderr)
        sys.exit(1)
    r = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
    )
    if r.returncode != 0 or ff_name not in r.stdout:
        print(f"Error: ffmpeg does not have encoder '{ff_name}' available for --encoder {encoder}", file=sys.stderr)
        sys.exit(1)


def _compute_video_maxrate(probe: dict[str, Any]) -> int | None:
    """Compute a source-aware H.264 maxrate cap (bps) to prevent runaway bloat on grainy AV1/VP9 clips."""
    dur = probe.get("duration") or 0.0
    size = probe.get("size") or 0
    tot_br = probe.get("bitrate") or (int((size * 8) / dur) if dur > 0.2 and size > 0 else 0)
    if tot_br <= 0:
        return None
    audio_br = probe.get("audio_bitrate") or (96_000 if probe.get("audio_codec") else 0)
    src_video_br = max(tot_br - audio_br, int(tot_br * 0.72))
    vc = probe.get("video_codec", "")
    mult = 1.25 if vc in {"av1", "vp9", "hevc", "h265"} else 1.05
    return max(350_000, min(6_000_000, int(src_video_br * mult)))


def _build_audio_encoder_args(probe: dict[str, Any]) -> list[str]:
    """Match source channel count (mono stays mono) and cap AAC bitrate cleanly."""
    ch = probe.get("audio_channels") or 2
    out_ch = 1 if ch == 1 else 2
    src_ab = probe.get("audio_bitrate") or 0
    if out_ch == 1:
        ab = "64k"
    elif src_ab > 110_000:
        ab = "128k"
    else:
        ab = "96k"
    return ["-c:a", "aac", "-b:a", ab, "-ac", str(out_ch), "-ar", "48000"]


def _build_video_cmd(
    path: Path,
    tmp_out: Path,
    probe: dict[str, Any],
    opts: TranscodeOptions,
    include_audio: bool,
) -> list[str]:
    q = opts.quality if opts.quality is not None else DEFAULT_ENCODER_QUALITY[opts.encoder]
    filters: list[str] = []
    if opts.max_height and (probe.get("height") or 0) > opts.max_height:
        filters.append(f"scale=-2:'min({opts.max_height},ih)'")
    filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
    if (probe.get("fps") or 0.0) > 120.0:
        filters.append("fps=60")

    vcap = _compute_video_maxrate(probe) if opts.use_maxrate else None
    pre_input: list[str] = []

    if opts.encoder == "cpu":
        vargs = [
            "-c:v", "libx264", "-profile:v", "high", "-level:v", "4.1",
            "-pix_fmt", "yuv420p", "-crf", str(q), "-preset", "slow",
        ]
        if vcap:
            vargs += ["-maxrate", str(vcap), "-bufsize", str(vcap * 2)]
    elif opts.encoder == "nvenc":
        vargs = [
            "-c:v", "h264_nvenc", "-profile:v", "high", "-level:v", "4.1",
            "-pix_fmt", "yuv420p", "-preset", "p7", "-tune", "hq",
            "-rc", "vbr", "-cq", str(q), "-b:v", "0",
            "-rc-lookahead", "32", "-bf", "3", "-spatial-aq", "1", "-temporal-aq", "1",
        ]
        if vcap:
            vargs += ["-maxrate", str(vcap), "-bufsize", str(vcap * 2)]
    elif opts.encoder == "vaapi":
        pre_input = ["-vaapi_device", "/dev/dri/renderD128"]
        filters.append("format=nv12,hwupload")
        vargs = ["-c:v", "h264_vaapi", "-profile:v", "high", "-level", "4.1", "-rc_mode", "CQP", "-qp", str(q)]
    elif opts.encoder == "qsv":
        vargs = [
            "-c:v", "h264_qsv", "-profile:v", "high", "-level:v", "4.1",
            "-pix_fmt", "yuv420p", "-preset", "slower", "-global_quality", str(q),
        ]
        if vcap:
            vargs += ["-maxrate", str(vcap), "-bufsize", str(vcap * 2)]
    else:
        raise ValueError(f"Unsupported encoder: {opts.encoder}")

    cmd = ["ffmpeg", "-y", "-v", "error"] + pre_input + ["-i", str(path), "-map", "0:v:0"]
    if include_audio:
        cmd += ["-map", "0:a:0?"]
    threads = opts.ffmpeg_threads if opts.ffmpeg_threads is not None else get_ffmpeg_threads()
    if threads is not None and threads > 0:
        cmd += ["-threads", str(threads)]
    cmd += ["-vf", ",".join(filters)] + vargs
    if include_audio:
        cmd += _build_audio_encoder_args(probe)
    cmd += ["-movflags", "+faststart", str(tmp_out)]
    return cmd


def _execute_transcode(
    path: Path,
    mode: str,
    target_ext: str,
    probe: dict[str, Any],
    opts: TranscodeOptions,
) -> Path:
    """Transcode path into a temp file, validate it, replace original, and return new Path."""
    tmp_out = path.parent / f".meme-namer-tmp-{os.getpid()}-{threading.get_ident()}{target_ext}"
    try:
        if mode == "video_remux":
            cmd = [
                "ffmpeg", "-y", "-v", "error", "-i", str(path),
                "-map", "0:v:0", "-map", "0:a:0?",
                "-c", "copy", "-movflags", "+faststart",
                str(tmp_out),
            ]
        elif mode == "video_audio_only":
            cmd = [
                "ffmpeg", "-y", "-v", "error", "-i", str(path),
                "-map", "0:v:0", "-map", "0:a:0?",
                "-c:v", "copy",
                *_build_audio_encoder_args(probe),
                "-movflags", "+faststart",
                str(tmp_out),
            ]
        elif mode == "video_full":
            cmd = _build_video_cmd(path, tmp_out, probe, opts, include_audio=True)
        elif mode == "anim_webp_mp4":
            cmd = _build_video_cmd(path, tmp_out, probe, opts, include_audio=False)
        elif mode == "audio_mp3":
            eff_threads = opts.ffmpeg_threads or get_ffmpeg_threads()
            t_args = ["-threads", str(eff_threads)] if eff_threads else []
            cmd = [
                "ffmpeg", "-y", "-v", "error", "-i", str(path),
                *t_args,
                "-vn", "-c:a", "libmp3lame", "-q:a", "3",
                str(tmp_out),
            ]
        elif mode == "image_png":
            cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-frames:v", "1", "-compression_level", "9", str(tmp_out)]
        elif mode == "image_jpg":
            cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-frames:v", "1", "-q:v", "4", str(tmp_out)]
        else:
            raise ValueError(f"Unknown transcode mode: {mode}")

        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
        if r.returncode != 0 or not tmp_out.exists() or tmp_out.stat().st_size == 0:
            raise RuntimeError(f"ffmpeg failed ({mode}): {r.stderr.strip()[:300]}")

        out_probe = ffprobe_media(tmp_out)
        if mode.startswith("video") or mode == "anim_webp_mp4":
            if out_probe.get("video_codec") != "h264":
                raise RuntimeError(f"Transcoded output is not h264: {out_probe.get('video_codec')}")
            orig_dur = probe.get("duration") or 0.0
            new_dur = out_probe.get("duration") or 0.0
            if orig_dur > 2.0 and new_dur > 0 and abs(orig_dur - new_dur) > max(2.0, 0.15 * orig_dur):
                raise RuntimeError(f"Duration mismatch after transcode: {orig_dur:.1f}s -> {new_dur:.1f}s")

        orig_stat = path.stat()
        os.utime(tmp_out, (orig_stat.st_atime, orig_stat.st_mtime))

        desired = path.with_suffix(target_ext)
        if desired == path:
            os.replace(tmp_out, path)
            return path

        final_path = unique_target_path(desired)
        os.replace(tmp_out, final_path)
        path.unlink()
        return final_path
    except Exception:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass
        raise


def run_transcode(
    target_dir: Path,
    db: CacheDB,
    recursive: bool,
    patterns: list[str],
    dry_run: bool,
    convert_webp: bool,
    workers: int,
    opts: TranscodeOptions,
) -> int:
    opts.convert_webp = convert_webp
    verify_encoder(opts.encoder)
    files = discover_files(target_dir, recursive, patterns)
    if not files:
        print("No eligible media files found.")
        return 0

    q_eff = opts.quality if opts.quality is not None else DEFAULT_ENCODER_QUALITY[opts.encoder]
    cap_label = "capped" if opts.use_maxrate else "uncapped"
    print(f"[transcode] Checking codecs across {len(files)} files (encoder={opts.encoder}, quality={q_eff}, {cap_label})...")
    todo: list[tuple[Path, str, str, dict[str, Any], str]] = []
    counts: collections.Counter[str] = collections.Counter()

    def _probe_one(p: Path) -> tuple[Path, str, str, dict[str, Any], str] | None:
        if STOP_EVENT.is_set():
            return None
        sha, probe, _ = inspect_media(p, db, need_dhash=False)
        plan = plan_transcode(p, probe, convert_webp=opts.convert_webp)
        if not plan:
            return None
        return (p, plan[0], plan[1], probe, sha)

    with ProgressBar(len(files), label="probe") as probe_bar:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            for res in ex.map(_probe_one, files):
                if res is not None:
                    todo.append(res)
                    counts[res[1]] += 1
                probe_bar.advance(1)

    if not todo:
        print("[transcode] All files already use universal playback codecs.")
        return 0

    summary = ", ".join(f"{k}={v}" for k, v in counts.most_common())
    print(f"[transcode] {len(todo)} file(s) to normalize ({summary}).")
    if dry_run:
        for p, mode, ext, probe, _ in todo[:25]:
            vc = probe.get("video_codec") or probe.get("audio_codec") or p.suffix.lstrip(".")
            print(f"  DRY-RUN [{mode:16s}] {p.name} ({vc}) -> *{ext}")
        if len(todo) > 25:
            print(f"  ... and {len(todo) - 25} more.")
        return len(todo)

    converted = 0
    errors = 0
    bytes_before = 0
    bytes_after = 0
    lock = threading.Lock()

    if opts.encoder == "nvenc" and workers > 3:
        print(f"[transcode] Capping NVENC concurrent sessions from {workers} to 3 (consumer GPU session limit).")
        max_enc_workers = 3
    else:
        max_enc_workers = max(1, workers)

    with ProgressBar(len(todo), label="transcode") as bar:
        def _run_one(item: tuple[Path, str, str, dict[str, Any], str]) -> None:
            nonlocal converted, errors, bytes_before, bytes_after
            if STOP_EVENT.is_set():
                return
            p, mode, ext, probe, old_sha = item
            try:
                old_size = p.stat().st_size
                new_path = _execute_transcode(p, mode, ext, probe, opts=opts)
                new_size = new_path.stat().st_size
                new_sha = sha256_file(new_path)
                new_probe = ffprobe_media(new_path)
                db.put_media_cache(new_path, new_sha, new_probe, [])
                old_row = db.get_file(old_sha)
                if old_row and new_sha != old_sha:
                    st = new_path.stat()
                    rec = dict(old_row)
                    rec["sha256"] = new_sha
                    rec["current_path"] = str(new_path)
                    rec["dir_path"] = str(new_path.parent)
                    rec["file_size"] = st.st_size
                    rec["mtime"] = st.st_mtime
                    db.upsert_file(rec)
                    db.delete_file(old_sha)
                pct = ((new_size - old_size) / max(old_size, 1)) * 100.0
                with lock:
                    converted += 1
                    bytes_before += old_size
                    bytes_after += new_size
                bar.advance(
                    1,
                    message=(
                        f"  {mode}: {p.name} -> {new_path.name} "
                        f"({old_size/1024:.0f}KB -> {new_size/1024:.0f}KB, {pct:+.1f}%)"
                    ),
                )
            except Exception as exc:
                with lock:
                    errors += 1
                bar.advance(1, message=f"  [!] Failed {p.name}: {exc}", stream=sys.stderr)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_enc_workers) as ex:
            list(ex.map(_run_one, todo))

    delta_pct = ((bytes_after - bytes_before) / max(bytes_before, 1)) * 100.0 if bytes_before else 0.0
    print(
        f"[transcode] Done: {converted} normalized, {errors} failed | "
        f"size: {bytes_before/(1024*1024):.1f}MB -> {bytes_after/(1024*1024):.1f}MB ({delta_pct:+.1f}%)"
    )
    return converted
