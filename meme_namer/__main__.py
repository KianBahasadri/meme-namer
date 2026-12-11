"""Allow `python3 -m meme_namer` execution."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
