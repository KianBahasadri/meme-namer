# AGENTS.md

`meme-namer` is a stdlib-only Python CLI (`meme_namer/` package + thin `meme_namer.py` entrypoint) that deduplicates, normalizes codecs, indexes, and renames meme folders using Antigravity (`agy`) and `ffmpeg`/`ffprobe`.

## Rules

- **Keep this repo KISS as fuck: stupid easy to use and boring to maintain. Complexity alone is enough to veto an idea.**
  - **Push back before coding:** If a requested feature introduces disproportionate architectural complexity or state, flag it and propose the simplest viable alternative before writing code.
  - **No legacy support:** Replace old behavior cleanly—never keep fallback paths, shims, or backwards-compatibility layers. If compatibility is actually needed, ask me first.
  - **Prefer stdlib and existing dependencies:** Do not introduce a new package for something solvable in under 50 lines of straightforward code.
  - **Flat and explicit over clever:** Use plain functions, direct control flow, and concrete types. Do not create wrappers, factories, or interfaces that only have one implementation.
  - **No speculative extensibility:** Do not add config flags, plugin hooks, or abstraction layers for hypothetical future use cases.
- **Fail fast—never ship time-wasting hangs, silent stalls, or unbounded waits.**
  - **Bound every external call and test:** Always set explicit timeouts on subprocesses, HTTP/network calls, locks, and test runners so broken code fails in seconds instead of hanging silently.
  - **Clean up background timers and loops:** In tests, stubs, and app code, stop or mock polling loops, intervals, child processes, and servers so nothing keeps a process alive past completion.
  - **Surface stalls early:** Never wait indefinitely on a background command or job without a timeout or progress check; if something takes far longer than expected, inspect and kill it rather than letting it burn time.
- **Zero third-party Python dependencies:** Keep `meme_namer/` + `meme_namer.py` stdlib-only using Python 3.10+ standard library plus external `agy`, `ffmpeg`, and `ffprobe` binaries (no `pip` install or packaging boilerplate).
- **Explicit hardware encoder choice:** Never add a default `--encoder` for transcoding; users must explicitly choose `cpu`, `nvenc`, `vaapi`, or `qsv`.
- **Keep user-facing wording generic:** Describe codec normalization as targeting "universal playback" (not specific apps/platforms).
- **Safe defaults on destructive actions:** `dedupe` defaults to dry-run (requiring `--apply`), preserves human-readable filenames unless approved, and keeps cache state deletable under `~/.cache/meme-namer/`.

## Documentation (read/write)

- **Read first:** For how this repo works, start at `docs/README.md`, then
  open only the topic files you need. Do not re-derive behavior from
  filenames alone when a doc covers it.
- **Before non-trivial changes:** Check the relevant doc so you match
  existing patterns.
- **After behavior changes:** Update the **one** topic file under `docs/`
  that owns that fact. Do not copy the same detail into AGENTS.md,
  README.md, or multiple docs.
- **Regenerate vs patch:** `docs/README.md` records the commit it was
  generated from; `git diff <sha>..HEAD --stat` shows what changed since.
  Prefer the `generate_docs` skill when docs are broadly stale or many
  topics shifted; for small, targeted edits, patch the single topic file
  (and `docs/README.md` if you add/remove a topic).
- `CLAUDE.md` is a symlink to this file.

Do not put implementation detail in this file — it lives under `docs/`.
