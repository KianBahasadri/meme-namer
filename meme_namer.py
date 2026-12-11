#!/usr/bin/env python3
"""Executable entrypoint for meme-namer (symlink target for ~/.local/bin/meme-namer)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from meme_namer.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
