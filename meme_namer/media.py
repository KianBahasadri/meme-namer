"""Media probing (fast image headers + ffprobe) and 64-bit perceptual dHash fingerprinting."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

from .cache import CacheDB
from .discovery import is_animated_image, is_lossless_webp, media_class, sha256_file

HWACCEL_VIDEO_CODECS = {"h264", "hevc", "h265", "vp9", "av1", "vp8", "mpeg2video"}


def _fast_image_dimensions(path: Path) -> tuple[int, int, str] | None:
    """Read (width, height, codec) from common image headers without spawning ffprobe."""
    try:
        with path.open("rb") as fh:
            head = fh.read(32)
            if len(head) < 10:
                return None

            # PNG
            if head.startswith(b"\x89PNG\r\n\x1a\n") and len(head) >= 24 and head[12:16] == b"IHDR":
                w, h = struct.unpack(">II", head[16:24])
                return (w, h, "png") if w > 0 and h > 0 else None

            # GIF
            if head[:6] in (b"GIF87a", b"GIF89a"):
                w, h = struct.unpack("<HH", head[6:10])
                return (w, h, "gif") if w > 0 and h > 0 else None

            # BMP
            if head[:2] == b"BM" and len(head) >= 26:
                dib_size = struct.unpack("<I", head[14:18])[0]
                if dib_size == 12:
                    w, h = struct.unpack("<HH", head[18:22])
                elif dib_size >= 40:
                    w, h = struct.unpack("<ii", head[18:26])
                    h = abs(h)
                else:
                    return None
                return (w, h, "bmp") if w > 0 and h > 0 else None

            # WebP (VP8X / VP8L / VP8 )
            if head[:4] == b"RIFF" and head[8:12] == b"WEBP" and len(head) >= 30:
                chunk = head[12:16]
                if chunk == b"VP8X":
                    w = 1 + int.from_bytes(head[24:27], "little")
                    h = 1 + int.from_bytes(head[27:30], "little")
                    return (w, h, "webp") if w > 0 and h > 0 else None
                if chunk == b"VP8L" and head[20] == 0x2F:
                    bits = int.from_bytes(head[21:25], "little")
                    w = (bits & 0x3FFF) + 1
                    h = ((bits >> 14) & 0x3FFF) + 1
                    return (w, h, "webp") if w > 0 and h > 0 else None
                if chunk == b"VP8 " and head[23:26] == b"\x9d\x01\x2a":
                    w = struct.unpack("<H", head[26:28])[0] & 0x3FFF
                    h = struct.unpack("<H", head[28:30])[0] & 0x3FFF
                    return (w, h, "webp") if w > 0 and h > 0 else None
                return None

            # JPEG
            if head[:2] == b"\xff\xd8":
                fh.seek(2)
                while True:
                    b = fh.read(1)
                    if not b:
                        return None
                    if b != b"\xff":
                        continue
                    while True:
                        marker_b = fh.read(1)
                        if not marker_b:
                            return None
                        if marker_b != b"\xff":
                            break
                    marker = marker_b[0]
                    if marker in (0xD8, 0x01) or (0xD0 <= marker <= 0xD7):
                        continue
                    if marker in (0xD9, 0xDA):
                        return None
                    seg_len_b = fh.read(2)
                    if len(seg_len_b) < 2:
                        return None
                    seg_len = struct.unpack(">H", seg_len_b)[0]
                    if seg_len < 2:
                        return None
                    if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                        sof = fh.read(5)
                        if len(sof) < 5:
                            return None
                        h, w = struct.unpack(">HH", sof[1:5])
                        return (w, h, "mjpeg") if w > 0 and h > 0 else None
                    fh.seek(seg_len - 2, os.SEEK_CUR)
    except OSError:
        return None
    return None


def ffprobe_media(path: Path) -> dict[str, Any]:
    mclass = media_class(path)
    if mclass == "doc":
        try:
            sz = path.stat().st_size
        except OSError:
            sz = 0
        return {"size": sz}

    if mclass == "image":
        fast = _fast_image_dimensions(path)
        if fast is not None:
            w, h, codec = fast
            try:
                sz = path.stat().st_size
            except OSError:
                sz = 0
            return {
                "duration": 0.0,
                "bitrate": 0,
                "size": sz,
                "video_codec": codec,
                "video_profile": "",
                "pix_fmt": "",
                "width": w,
                "height": h,
                "fps": 0.0,
                "audio_codec": "",
                "audio_bitrate": 0,
                "audio_channels": 0,
                "sample_rate": 0,
                "animated": is_animated_image(path),
                "lossless_webp": is_lossless_webp(path) if path.suffix.lower() == ".webp" else False,
            }

    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries",
        "format=duration,bit_rate,size:stream=codec_type,codec_name,pix_fmt,width,height,r_frame_rate,bit_rate,sample_rate,channels,profile",
        "-of", "json",
        str(path),
    ]
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    if r.returncode != 0 or not r.stdout.strip():
        return {}
    try:
        raw = json.loads(r.stdout)
    except json.JSONDecodeError:
        return {}
    fmt = raw.get("format") or {}
    streams = raw.get("streams") or []
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    def _float(val: Any) -> float:
        try:
            return float(val)
        except (TypeError, ValueError):
            return 0.0

    def _int(val: Any) -> int:
        try:
            return int(val)
        except (TypeError, ValueError):
            return 0

    fps = 0.0
    if vstream and vstream.get("r_frame_rate"):
        num, _, den = str(vstream["r_frame_rate"]).partition("/")
        try:
            fps = float(num) / float(den) if den and float(den) else float(num)
        except ValueError:
            fps = 0.0

    return {
        "duration": _float(fmt.get("duration")),
        "bitrate": _int(fmt.get("bit_rate")),
        "size": _int(fmt.get("size")) or (path.stat().st_size if path.exists() else 0),
        "video_codec": (vstream.get("codec_name") or "").lower() if vstream else "",
        "video_profile": (vstream.get("profile") or "").lower() if vstream else "",
        "pix_fmt": (vstream.get("pix_fmt") or "").lower() if vstream else "",
        "width": _int(vstream.get("width")) if vstream else 0,
        "height": _int(vstream.get("height")) if vstream else 0,
        "fps": round(fps, 2),
        "audio_codec": (astream.get("codec_name") or "").lower() if astream else "",
        "audio_bitrate": _int(astream.get("bit_rate")) if astream else 0,
        "audio_channels": _int(astream.get("channels")) if astream else 0,
        "sample_rate": _int(astream.get("sample_rate")) if astream else 0,
        "animated": is_animated_image(path) if mclass == "image" else False,
        "lossless_webp": is_lossless_webp(path) if path.suffix.lower() == ".webp" else False,
    }


def _dhash_from_gray_9x8(buf: bytes) -> int:
    """Compute 64-bit horizontal difference hash from a 9x8 (72-byte) grayscale buffer."""
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if buf[offset + col] > buf[offset + col + 1] else 0)
    return bits


def resolve_dhash_hwaccel(mode: str = "auto") -> tuple[str, list[str], list[str]]:
    """Probe and return (label, pre_input_args, per_input_args) for video dHash decoding."""
    if mode == "none":
        return ("cpu", [], [])

    if mode in ("auto", "vaapi"):
        dri = Path("/dev/dri")
        devices = sorted(dri.glob("renderD*")) if dri.is_dir() else []
        for dev in devices:
            try:
                r = subprocess.run(
                    [
                        "ffmpeg", "-v", "error",
                        "-init_hw_device", f"vaapi=va:{dev}",
                        "-f", "lavfi", "-i", "color=c=black:s=64x64:d=0.04",
                        "-frames:v", "1", "-f", "null", "-",
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=5,
                )
                if r.returncode == 0:
                    return (
                        f"vaapi:{dev.name}",
                        ["-init_hw_device", f"vaapi=va:{dev}"],
                        ["-hwaccel", "vaapi", "-hwaccel_device", "va"],
                    )
            except (OSError, subprocess.SubprocessError):
                continue
        if mode == "vaapi":
            print("[dedupe] Warning: no working VAAPI render device found; falling back to CPU decode.", file=sys.stderr)
        return ("cpu", [], [])

    if mode == "cuda":
        try:
            r = subprocess.run(
                [
                    "ffmpeg", "-v", "error",
                    "-init_hw_device", "cuda=cu",
                    "-f", "lavfi", "-i", "color=c=black:s=64x64:d=0.04",
                    "-frames:v", "1", "-f", "null", "-",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=8,
            )
            if r.returncode == 0:
                return (
                    "cuda",
                    ["-init_hw_device", "cuda=cu"],
                    ["-hwaccel", "cuda", "-hwaccel_device", "cu"],
                )
        except (OSError, subprocess.SubprocessError):
            pass
        print("[dedupe] Warning: CUDA hwaccel unavailable; falling back to CPU decode.", file=sys.stderr)
        return ("cpu", [], [])

    return ("cpu", [], [])


def _run_video_dhash_single_pass(
    path: Path,
    dur: float,
    fracs: list[float],
    pre_args: list[str] | None = None,
    in_args: list[str] | None = None,
) -> list[int] | None:
    cmd = ["ffmpeg", "-v", "error"] + (pre_args or [])
    fc_parts: list[str] = []
    concat_in: list[str] = []
    extra_in = in_args or []
    for i, frac in enumerate(fracs):
        ts = max(0.0, dur * frac)
        cmd += [*extra_in, "-threads", "1", "-an", "-sn", "-dn", "-ss", f"{ts:.3f}", "-i", str(path)]
        fc_parts.append(f"[{i}:v]trim=end_frame=1,setpts=PTS-STARTPTS,scale=9:8:flags=area,format=gray,setsar=1[v{i}]")
        concat_in.append(f"[v{i}]")
    fc_parts.append("".join(concat_in) + f"concat=n={len(fracs)}:v=1:a=0")
    cmd += ["-filter_complex", ";".join(fc_parts), "-fps_mode", "passthrough", "-f", "rawvideo", "pipe:1"]
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=25)
    if r.returncode == 0 and len(r.stdout) >= 72 * len(fracs):
        return [_dhash_from_gray_9x8(r.stdout[i * 72 : (i + 1) * 72]) for i in range(len(fracs))]
    return None


def compute_dhash(
    path: Path,
    probe: dict[str, Any],
    hwaccel: tuple[str, list[str], list[str]] | None = None,
) -> list[int]:
    """Compute perceptual dHash(es) using ffmpeg (1 hash for images, up to 5 for videos)."""
    mclass = media_class(path)
    if mclass == "image":
        cmd = [
            "ffmpeg", "-v", "error", "-threads", "1", "-an", "-sn", "-dn",
            "-i", str(path),
            "-frames:v", "1",
            "-vf", "scale=9:8:flags=area,format=gray",
            "-f", "rawvideo", "pipe:1",
        ]
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
        if r.returncode == 0 and len(r.stdout) >= 72:
            return [_dhash_from_gray_9x8(r.stdout[:72])]
        return []

    if mclass == "video":
        vc = probe.get("video_codec") or ""
        if not vc:
            return []
        dur = probe.get("duration") or 0.0
        if dur <= 0.4:
            cmd = [
                "ffmpeg", "-v", "error", "-threads", "1", "-an", "-sn", "-dn",
                "-i", str(path),
                "-frames:v", "1",
                "-vf", "scale=9:8:flags=area,format=gray",
                "-f", "rawvideo", "pipe:1",
            ]
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
            if r.returncode == 0 and len(r.stdout) >= 72:
                return [_dhash_from_gray_9x8(r.stdout[:72])]
            return []

        # Sample 5 evenly spaced frames in a single fast ffmpeg pass (hwaccel -> CPU fallback)
        fracs = [0.15, 0.32, 0.50, 0.68, 0.85]
        if hwaccel and hwaccel[1] and vc in HWACCEL_VIDEO_CODECS:
            res = _run_video_dhash_single_pass(path, dur, fracs, pre_args=hwaccel[1], in_args=hwaccel[2])
            if res is not None:
                return res

        res = _run_video_dhash_single_pass(path, dur, fracs)
        if res is not None:
            return res

        # Fallback: per-frame seek (handles containers whose reported duration overshoots EOF)
        hashes: list[int] = []
        for frac in fracs:
            ts = max(0.0, dur * frac)
            cmd = [
                "ffmpeg", "-v", "error", "-threads", "1", "-an", "-sn", "-dn",
                "-ss", f"{ts:.3f}",
                "-i", str(path),
                "-frames:v", "1",
                "-vf", "scale=9:8:flags=area,format=gray",
                "-f", "rawvideo", "pipe:1",
            ]
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
            if r.returncode == 0 and len(r.stdout) >= 72:
                hashes.append(_dhash_from_gray_9x8(r.stdout[:72]))
        return hashes

    return []


def hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def inspect_media(path: Path, db: CacheDB, need_dhash: bool = False) -> tuple[str, dict[str, Any], list[int]]:
    cached = db.get_media_cache(path)
    if cached and (not need_dhash or cached["dhash"] or media_class(path) in {"audio", "doc"}):
        return cached["sha256"], cached["probe"], cached["dhash"]
    digest = cached["sha256"] if cached else sha256_file(path)
    probe = cached["probe"] if (cached and cached["probe"]) else ffprobe_media(path)
    dhash = cached["dhash"] if (cached and cached["dhash"]) else (compute_dhash(path, probe) if need_dhash else [])
    db.put_media_cache(path, digest, probe, dhash)
    return digest, probe, dhash
