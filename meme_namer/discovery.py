"""File discovery, ignore rules, filename classification, and safe path utilities."""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import unicodedata
from pathlib import Path

from . import (
    AUDIO_EXTS,
    DOC_EXTS,
    DUPLICATES_DIRNAME,
    IGNORE_FILENAME,
    IMAGE_EXTS,
    MAX_FILENAME_BYTES,
    RE_ILLEGAL_CHARS,
    RE_WHITESPACE,
    SUPPORTED_EXTS,
    VIDEO_EXTS,
)

# Minimal offline heuristics for dedupe tie-breaking and `status` estimates
# (rename itself lets Gemini judge whether a filename is human-written vs scraped/gibberish).
_RE_SCRAPER_PREFIX = re.compile(
    r"^(?:(?:video|photo|reel|clip|post|story)\s+by\s+\S+(?:\s*\[[^\]]+\])?|"
    r"(?:img|vid|pxl|dsc|screenshot|screen[_ -]?recording|signal|received|snapinsta|ssstik|saveinsta|"
    r"snaptik|redditsave|whatsapp|unknown|undefined|download|image|video|clip|untitled|meme)[\s._\-0-9]*)$",
    re.IGNORECASE,
)
_RE_URL_LIKE = re.compile(r"(?:https?[：:]|t\.co[⧸/]|www\.|youtu\.be|instagram\.com|tiktok\.com|redd\.it)", re.IGNORECASE)
_RE_HEX_OR_DIGITS = re.compile(r"^[0-9a-f]{8,}$|^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$|^[\d_\-.() ]+$", re.IGNORECASE)


def media_class(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in AUDIO_EXTS:
        return "audio"
    if ext in DOC_EXTS:
        return "doc"
    return "other"


def is_animated_webp(path: Path) -> bool:
    if path.suffix.lower() != ".webp":
        return False
    try:
        with path.open("rb") as fh:
            head = fh.read(64)
        return b"ANIM" in head
    except OSError:
        return False


def is_lossless_webp(path: Path) -> bool:
    if path.suffix.lower() != ".webp":
        return False
    try:
        with path.open("rb") as fh:
            head = fh.read(32)
        return b"VP8L" in head
    except OSError:
        return False


def is_animated_image(path: Path) -> bool:
    ext = path.suffix.lower()
    if ext == ".gif":
        # Quick check: GIFs with >1 Graphic Control Extension / image descriptor are animated
        try:
            data = path.read_bytes()
            return data.count(b"\x21\xf9\x04") > 1
        except OSError:
            return True
    if ext == ".webp":
        return is_animated_webp(path)
    return False


def load_ignore_patterns(target_dir: Path) -> list[str]:
    ignore_file = target_dir / IGNORE_FILENAME
    if not ignore_file.is_file():
        return []
    patterns: list[str] = []
    for raw in ignore_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)
    return patterns


def append_ignore_pattern(target_dir: Path, pattern: str) -> None:
    ignore_file = target_dir / IGNORE_FILENAME
    existing = set(load_ignore_patterns(target_dir))
    if pattern in existing:
        return
    with ignore_file.open("a", encoding="utf-8") as fh:
        fh.write(f"{pattern}\n")


def is_ignored(path: Path, target_dir: Path, patterns: list[str]) -> bool:
    name = path.name
    if name.startswith(".") or name.lower() == "desktop.ini" or ".part" in name.lower():
        return True
    try:
        rel = path.relative_to(target_dir).as_posix()
    except ValueError:
        rel = name
    parts = Path(rel).parts
    if any(p.startswith(".") or p == DUPLICATES_DIRNAME for p in parts[:-1]):
        return True
    for pat in patterns:
        neg = False
        p = pat
        if p.startswith("!"):
            neg = True
            p = p[1:]
        matched = False
        if p.endswith("/"):
            dir_pat = p.rstrip("/")
            matched = any(fnmatch.fnmatch(part, dir_pat) for part in parts[:-1]) or rel.startswith(dir_pat + "/")
        elif "/" in p:
            matched = fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(rel, p.lstrip("/"))
        else:
            matched = fnmatch.fnmatch(name, p) or fnmatch.fnmatch(rel, p)
        if matched:
            return not neg
    return False


def discover_files(target_dir: Path, recursive: bool, patterns: list[str]) -> list[Path]:
    found: list[Path] = []
    if recursive:
        for root, dirs, files in os.walk(target_dir):
            root_path = Path(root)
            dirs[:] = sorted(
                d for d in dirs
                if not d.startswith(".")
                and d != DUPLICATES_DIRNAME
                and not is_ignored(root_path / d / "__probe__", target_dir, patterns)
            )
            for fname in sorted(files):
                p = root_path / fname
                if p.suffix.lower() not in SUPPORTED_EXTS:
                    continue
                if is_ignored(p, target_dir, patterns):
                    continue
                if p.is_file():
                    found.append(p)
    else:
        for entry in sorted(target_dir.iterdir(), key=lambda x: x.name.lower()):
            if not entry.is_file():
                continue
            if entry.suffix.lower() not in SUPPORTED_EXTS:
                continue
            if is_ignored(entry, target_dir, patterns):
                continue
            found.append(entry)
    return found


def classify_filename(filename: str) -> str:
    """Quick offline estimate ('scraped' vs 'human') for dedupe tie-breaking and `status`.

    Authoritative classification during `rename` is performed by Gemini itself.
    """
    stem = Path(filename).stem.strip()
    if not stem:
        return "scraped"
    if _RE_SCRAPER_PREFIX.match(stem) or _RE_URL_LIKE.search(stem) or _RE_HEX_OR_DIGITS.match(stem):
        return "scraped"
    return "human"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def clean_text(s: str) -> str:
    s = unicodedata.normalize("NFKC", s)
    s = s.replace("\n", " ").replace("\r", " ").replace("\t", " ")
    s = RE_ILLEGAL_CHARS.sub(" ", s)
    s = s.replace("'", "'")
    s = RE_WHITESPACE.sub(" ", s).strip(" .-_")
    return s


def utf8_truncate_words(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    words = text.split(" ")
    out: list[str] = []
    used = 0
    for w in words:
        w_bytes = len(w.encode("utf-8"))
        sep = 1 if out else 0
        if used + sep + w_bytes > max_bytes:
            if not out:
                cut = w.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
                return cut.strip(" .,;-_")
            break
        out.append(w)
        used += sep + w_bytes
    return " ".join(out).strip(" .,;-_")


def unique_target_path(desired: Path, sha256_hint: str = "") -> Path:
    if not desired.exists():
        return desired
    ext = desired.suffix
    stem = desired.stem
    ext_bytes = len(ext.encode("utf-8"))
    if sha256_hint:
        tag = f" [{sha256_hint[:6]}]"
        base = utf8_truncate_words(stem, MAX_FILENAME_BYTES - ext_bytes - len(tag.encode("utf-8")))
        cand = desired.with_name(f"{base}{tag}{ext}")
        if not cand.exists():
            return cand
    i = 2
    while True:
        tag = f" ({i})"
        base = utf8_truncate_words(stem, MAX_FILENAME_BYTES - ext_bytes - len(tag.encode("utf-8")))
        cand = desired.with_name(f"{base}{tag}{ext}")
        if not cand.exists():
            return cand
        i += 1
