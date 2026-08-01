# Instagram Transcription Requirements (Public Accounts)

This document describes requirements and design rules for adding **Instagram profile media transcription** to this repository **without interfering with YouTube outputs**.

## Goals

- **G1**: Download all eligible video media from a given Instagram public profile.
- **G2**: Produce WhisperX transcripts for each downloaded media item.
- **G3**: Be **robust** (resume on rerun, tolerate failures per item, avoid manual “nudges”).
- **G4**: Keep Instagram artifacts **separate** from YouTube artifacts (no overwriting or appending to YouTube `transcripts.csv`).

## Non-Goals

- Bypassing Instagram login challenges/checkpoints automatically.
- Extracting “official transcripts” from Instagram (there is no equivalent public transcript API).
- Full coverage for content types that are not videos (single images, carousels without videos).

## Inputs

- **profile_url**: `https://www.instagram.com/<handle>/`
- **Authentication**:
  - Prefer reading cookies from your local browser session (`--cookies_from_browser firefox`) so you do not maintain a separate cookies export.
  - Optionally accept a `cookies.txt` file if desired (`--cookies_file`).

## Outputs (MUST be separate from YouTube)

All Instagram outputs live under:

- `data/ig/<handle>/`

Files:

- **Media downloads**: `data/ig/<handle>/media/<id>.<ext>`
- **Info JSON**: `data/ig/<handle>/info/*.info.json`
- **Post index**: `data/ig/<handle>/posts.csv`
- **Whisper output JSON**: `data/ig/<handle>/whisper_json/<id>.json`
- **Transcripts CSV**: `data/ig/<handle>/transcripts.csv`
- **Download archive**: `data/ig/<handle>/download_archive.txt` (prevents re-downloading)

Instagram transcripts **MUST NOT** be written to YouTube’s `data/raw/transcripts/transcripts.csv`.

## Resume / Idempotency Rules

- **R1 (download resume)**: yt-dlp must use a **download archive** so reruns skip already downloaded items.
- **R1b (discovery record)**: the pipeline must create and maintain a **discovery list** (`posts.csv`) so items are not silently lost if later steps fail.
- **R2 (transcribe resume)**: if `transcripts.csv` contains `status=whisperx_available` and a non-empty transcript for `id`, skip transcription for that item.
- **R3 (partial progress)**: if the run ends early, rerunning should continue where it left off.
- **R4 (completeness priority)**: when non-browser enumeration is suspicious or broken, the pipeline must be able to switch to a **browser collector** to maximize completeness.

## Failure Handling Rules

### Download Stage

- **D1 (ignore non-video items)**: continue if a post is not downloadable as a video; do not abort the entire run.
- **D2 (auth failure)**: if Instagram reports login/checkpoint required, stop with an actionable message (human login required).
- **D3 (rate limiting)**: if Instagram reports HTTP 429 / “please wait a few minutes”, stop with an actionable message and resume on rerun.
- **D4 (no silent loss)**: each discovered item must have a recorded download state in `posts.csv` (`downloaded`, `download_error`, `rate_limited`, `auth_required`, etc.).

### Discovery Stage (Enumerating posts)

- **E1 (auto strategy)**: default strategy should maximize completeness:
  - attempt fast enumeration (yt-dlp)
  - if results are suspiciously small or yt-dlp reports breakage, use browser collector
- **E2 (browser collector)**: collector must scroll and collect `/p/` and `/reel/` URLs until stable (no new URLs for N scrolls), or until user-set limits are reached.

### Transcription Stage

- **T1 (watchdog)**: each transcription must run under a **hard timeout**.
  - Implemented by running WhisperX in a **separate process** and enforcing `timeout=N`.
  - If timeout occurs, mark status `whisperx_timeout` and continue with other items.
- **T2 (no silent loss)**: do not drop content. Items that fail are recorded with:
  - status and error message in `transcripts.csv`
  - output JSON path (if any)
- **T3 (in-progress markers)**: as soon as transcription begins, mark `status=whisperx_in_progress` in `transcripts.csv` so progress is visible even during long files.

## Performance / Resource Rules

- Prefer conservative defaults on CPU:
  - `--whisper_compute_type int8` when available
  - small Whisper model by default
- Provide a per-file watchdog to prevent infinite hangs.
- Avoid accidental concurrent runs against the same workspace (optional lock).

## Security / Privacy Rules

- **No hardcoded credentials**. Cookies are read from a local browser profile or a user-supplied `cookies.txt`.
- Store outputs locally under `data/ig/...` and do not upload/share automatically.
- Treat downloaded metadata as potentially sensitive; logs should avoid dumping cookies/headers.

