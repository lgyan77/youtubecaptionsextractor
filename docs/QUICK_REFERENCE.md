# 🚀 Quick Reference Card

## Setup & Credentials

### Instagram (public profiles)

- **Docs**: See [`INSTAGRAM_QUICKSTART.md`](INSTAGRAM_QUICKSTART.md) and [`INSTAGRAM_REQUIREMENTS.md`](INSTAGRAM_REQUIREMENTS.md).
- **Important**: Instagram automation generally requires being logged in (cookies). This project supports reading cookies from your local browser session (recommended: Firefox).

### Required: YouTube Data API Key

**Purpose:** Fetch channel videos and metadata

**How to get it:**
1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a new project (or select existing)
3. Enable "YouTube Data API v3":
   - APIs & Services → Library → Search "YouTube Data API v3" → Enable
4. Create API Key:
   - APIs & Services → Credentials → Create Credentials → API Key
5. Copy the key and add to `.env`:
   ```bash
   echo "YOUTUBE_API_KEY=YOUR_API_KEY_HERE" >> .env
   ```

**Security (Optional but Recommended):** Restrict what your API key can do

After creating your API key, you can limit its permissions to reduce security risk if it's ever leaked:

1. Stay on the same Google Cloud Console page (or go back to: APIs & Services → Credentials)
2. Find your newly created API key in the list under "API Keys" section
3. Click the **pencil icon (✏️)** on the right side of your key to edit it
4. You'll see two restriction options:

   **API restrictions** (which APIs can be called):
   - Click "Restrict key"
   - Check the box next to **"YouTube Data API v3"**
   - This prevents your key from being used for other Google services
   - Click "Save"

   **Application restrictions** (where the key can be used from):
   - For local development: Choose **"None"**
   - For production: Choose "HTTP referrers" or "IP addresses" and add your allowed sources
   - Click "Save"

**Why restrict?** If someone steals your key, restrictions limit what damage they can do. For this project, you only need YouTube Data API access.

**Can I skip this?** Yes, the key will work without restrictions, but it's less secure.

---

### OAuth Credentials (for authenticated API operations)

**Purpose:** Access private videos, manage playlists, upload content

**When needed:** Only if using features requiring user authorization (not needed for basic public channel fetching)

**How to get it:**
1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Same project as API key above
3. Create OAuth 2.0 Client:
   - APIs & Services → Credentials → Create Credentials → OAuth client ID
   - Application type: "Desktop app"
   - Name: "YouTubeCaptionsExtractor"
   - Click "Create"
4. Download JSON:
   - Click the download icon (⬇️) next to your OAuth client
   - Save as `config/client_secrets.json`
5. First run will open browser for authorization:
   - Grants your app permission to act on your behalf
   - Creates `config/token.json` automatically
   - Token auto-refreshes; no manual intervention needed

**Security:** Never commit `client_secrets.json` or `token.json` to version control

---

### Browser Cookies (for restricted content downloads)

**Purpose:** Download age-restricted, region-locked, or members-only audio via yt-dlp

**When needed:** If audio downloads fail with "Video unavailable" or "Sign in to confirm your age"

**Required cookies:** YouTube's session cookies are **HttpOnly**, so the file must contain at
least one of `__Secure-1PSID`, `__Secure-3PSID` or `LOGIN_INFO`. Without them the file is valid
Netscape format but authenticates as nobody, and age-restricted downloads still fail. The
preflight `cookies_auth` check enforces this.

This rules out extracting cookies via `document.cookie` in the browser console — JavaScript
cannot read HttpOnly cookies.

**Method 1: Private window + extension (recommended)**

YouTube rotates cookies on any open YouTube tab, so export from a private window you then close:

1. Install a Netscape-format exporter, e.g. "Get cookies.txt LOCALLY".
2. Open a **private/incognito window** and log in to YouTube.
3. In that same tab, go to `https://www.youtube.com/robots.txt` (must be the only private tab open).
4. Export `youtube.com` cookies to `config/cookies.txt`.
5. **Close the private window without logging out.**

Prefer Firefox — Chrome 127+ App-Bound Encryption on macOS breaks Chrome cookie extraction.

**Method 2: Selenium extractor (convenience, less reliable)**
```bash
# Uses WebDriver, so it can capture HttpOnly cookies — but waits on a live
# youtube.com page, so the export is exposed to cookie rotation.
./venv/bin/python scripts/extract_cookies_selenium.py \
  --output config/cookies.txt \
  --wait 60
```
Note: `--cookies_first` only runs this when `config/cookies.txt` is missing or empty. It will not
refresh an existing file, so it cannot repair a bad export.

**Verify:** run the pipeline's own three cookie assertions — names present, not expiring,
and actually able to unlock an age-restricted video:
```bash
./venv/bin/python -c "
from pathlib import Path
from src.pipeline import preflight
p = Path('config/cookies.txt')
for r in (preflight._check_cookies_auth_names(p),
          preflight._check_cookies_expiry(p),
          preflight._check_cookies_age_gate(p)):
    print(f'[{r.status.value.upper()}] {r.name}: {r.detail}')
"
```
Expect three `PASS` lines. `cookies_age_gate` is the decisive one: it probes a known
age-restricted video with and without your cookies, so it detects the case where the file
looks perfect but authenticates as nobody. It reports `inconclusive` rather than passing if
the canary video is removed or loses its age restriction — set `AGE_GATE_CANARY_VIDEO_ID`
to another age-restricted video if that happens.

**Security:** 
- Cookies grant full YouTube access as your account
- File is gitignored—never commit
- Cookies expire; `cookies_expiry` warns 7 days ahead (tune with `COOKIES_EXPIRY_WARN_DAYS`), re-export via Method 1
- Bulk downloading while authenticated risks account restriction — consider a throwaway account

**Full guide:** See [`COOKIES_GUIDE.md`](COOKIES_GUIDE.md) for detailed instructions

---

### Environment Variables Setup

Create `.env` file in project root:
```bash
# Copy example
cp .env.example .env

# Edit with your values
nano .env  # or use any text editor
```

**Minimum required:**
```bash
YOUTUBE_API_KEY=AIzaSyB_xxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

**Optional overrides:**
```bash
LOG_LEVEL=INFO
COOKIES_FILE=./config/cookies.txt
CLIENT_SECRETS_FILE=./config/client_secrets.json
DATA_DIR=./data
```

---

### Installation & Dependencies

```bash
# Navigate to project
cd /Users/lyanovic/Automation/YouTubeCaptionsExtractor

# Create virtual environment (first time only)
python3 -m venv venv

# Activate virtual environment
source venv/bin/activate  # Mac/Linux
# OR
venv\Scripts\activate  # Windows

# Install dependencies
pip install -r requirements.txt
```

---

### Verify Setup

```bash
# Check API key is set
cat .env | grep YOUTUBE_API_KEY

# Check credentials files (if using OAuth)
ls -la config/client_secrets.json config/token.json

# Check cookies (if extracting restricted content)
ls -la config/cookies.txt

# Run tests
pytest -v

# Show pipeline help
python -m src.pipeline.pipeline --help
```

---

## Essential Commands

### Run Pipeline
```bash
# Full pipeline (videos → transcripts → audio)
# New format (with @username handle):
./venv/bin/python -m src.pipeline.pipeline --channel_url "https://www.youtube.com/@username"

# Old format (with channel ID):
./venv/bin/python -m src.pipeline.pipeline --channel_url "https://youtube.com/channel/UC_xxx"

# Skip audio download
./venv/bin/python -m src.pipeline.pipeline --channel_url "https://www.youtube.com/@username" --no_audio

# Specify languages
./venv/bin/python -m src.pipeline.pipeline --channel_url "https://www.youtube.com/@username" --langs "en,es,fr"

# Quick test run: only first video
./venv/bin/python -m src.pipeline.pipeline --channel_url "https://www.youtube.com/@username" --first_video_only

# Limit processing to first N videos
./venv/bin/python -m src.pipeline.pipeline --channel_url "https://www.youtube.com/@username" --max_videos 5

# Disable WhisperX auto-transcription after audio download
./venv/bin/python -m src.pipeline.pipeline --channel_url "https://www.youtube.com/@username" --no_whisper

# Auto-batching (recommended for completing a full channel)
# Runs batches until the channel is complete (batch size = --max_videos, default 20 if omitted)
./run_pipeline.sh --channel_url "https://www.youtube.com/@username" --auto --max_videos 20 --lenient_preflight --whisper_model small

# Auto mode: stop after N batches (0 = unlimited)
./run_pipeline.sh --channel_url "https://www.youtube.com/@username" --auto --max_videos 20 --auto_max_batches 10 --whisper_model small
```

Auto mode stops itself if it stops making progress: after 3 consecutive batches that clear no
videos it logs why and exits rather than re-attempting the same blocked videos forever (which
also risks an IP block). Tune with `--auto_max_stalled_batches N`, or `0` to never stop.
Videos blocked by a YouTube sign-in or age wall are **not** marked `unavailable` — they stay
eligible so a cookie refresh picks them up on the next run.

Notes (what happens when you run it):
- A **preflight** runs first (in parallel) to validate: YouTube API access, cookies readiness (optional yt-dlp probe), ffmpeg availability, Python deps, and filesystem writability/free space.
- If existing outputs/old files are detected (shared across channels), you’ll be prompted to choose what to do:
  - **Delete**: remove existing shared outputs before starting
  - **Back Up**: copy them to `data/runs/<channel>/<timestamp>/`
  - **Continue**: leave them as-is and **resume** (skip already completed transcripts/audio/transcriptions where possible)
  - **Abort**: exit without making changes
- By default, these checks can produce WARN (and will stop the run unless you’re in optional or lenient modes - see below):
    ffmpeg: WARN if ffmpeg is not found in PATH.
    disk_space: WARN if free space under DATA_DIR is < 512 MiB, or if disk free space can’t be determined.
    js_runtime: WARN if no supported JS runtime is found (node/deno/bun/quickjs). yt-dlp YouTube extraction may be degraded.
    youtube_transcript_api: WARN if the import fails, or if YouTubeTranscriptApi().list is unexpectedly missing.
    youtube_api_sample_video: WARN if it can’t fetch a sample video id (empty/restricted channel or API call issue after basic access succeeded).
    cookies_file: WARN if COOKIES_FILE is missing or empty.
    cookies_format: WARN if cookies.txt doesn’t look like a Netscape-format cookies file (tab-separated columns).
    cookies_auth: WARN if cookies.txt contains none of YouTube’s HttpOnly session cookies (__Secure-1PSID / __Secure-3PSID / LOGIN_INFO). The cookies_probe below uses a regular public video, which needs no account, so it cannot detect this on its own.
    cookies_expiry: WARN if the session cookies have expired or expire within COOKIES_EXPIRY_WARN_DAYS (default 7). Read from the cookie file’s expiry column, so it needs no network and cannot false-alarm.
    cookies_age_gate: WARN if cookies fail to unlock the age-restricted canary video (AGE_GATE_CANARY_VIDEO_ID), or if the result is inconclusive because that video was removed or is no longer age-restricted. This is the only check that proves authentication actually works; a clean result is confirmed against an anonymous control probe so a stale canary reports inconclusive instead of passing.
    cookies_probe: WARN if it’s skipped (no sample video id), returns no info, or the yt-dlp metadata probe fails.
    ytdlp_probe: WARN if yt-dlp detects HTTP 429 rate-limiting, PO-token/visitor_data requirements, or JS-challenge solver requirements.

Optional flags:
```bash
# Do not abort on preflight failures (downgrade to warnings and continue)
./venv/bin/python -m src.pipeline.pipeline --channel_url "https://www.youtube.com/@username" --optional_preflight

# Do not treat preflight warnings as errors (still fails on FAIL)
./venv/bin/python -m src.pipeline.pipeline --channel_url "https://www.youtube.com/@username" --lenient_preflight

# Delete WhisperX JSON files after merging into transcripts.csv (keep only the CSV for analysis)
./venv/bin/python -m src.pipeline.pipeline --channel_url "https://www.youtube.com/@username" --discard_whisper_json

# WhisperX failure behavior:
# - stop: fail-fast (default in non-auto mode)
# - skip: mark as whisperx_error and continue (auto mode defaults to skip)
./venv/bin/python -m src.pipeline.pipeline --channel_url "https://www.youtube.com/@username" --whisper_fail_mode skip
```

### Run Pipeline (no activation required)
If your shell doesn’t have `python` (common on macOS), use the launcher script:

```bash
chmod +x ./run_pipeline.sh
./run_pipeline.sh --channel_url "https://www.youtube.com/@username"
```

### Run Pipeline with cookies-first
```bash
# Ensure cookies.txt exists (extract first), then run pipeline
./venv/bin/python -m src.pipeline.pipeline \
  --channel_url "https://www.youtube.com/@Konsp1ra" \
  --cookies_first \
  --wait 60
```

Optional extractor flags:
```bash
# Reuse existing Chrome profile (macOS example)
./venv/bin/python -m src.pipeline.pipeline \
  --channel_url "https://youtube.com/channel/UC_xxx" \
  --cookies_first \
  --user_data_dir "$HOME/Library/Application Support/Google/Chrome" \
  --profile Default \
  --wait 20
```

Notes:
- **URL formats supported:**
  - `https://www.youtube.com/@username` ✅ (recommended)
  - `https://www.youtube.com/@username/shorts` ✅ (automatically strips `/shorts`)
  - `https://www.youtube.com/channel/UC_xxx` ✅ (old format)
  - Pipeline fetches **all uploads** from the channel, not just shorts or videos
- Default cookies path: `config/cookies.txt` (gitignored). Override via `.env` → `COOKIES_FILE`.
- Cookies are now also passed into **yt-dlp audio downloads** (not just extracted with `--cookies_first`).
- `config/cookies.txt` must be in **Netscape cookies format** (exported by browser / extension), not a pasted header/token blob.
- If extraction fails or cookies remain missing, the pipeline stops with guidance.
- Manual methods: see [`COOKIES_GUIDE.md`](COOKIES_GUIDE.md).

### Keeping the machine awake
A full channel is hours of downloading and transcribing. If the machine sleeps, the network
drops and the run stalls until someone touches the keyboard. The pipeline holds an OS
sleep-prevention lock for the length of a run (via `wakepy`, installed by
`requirements.txt`) and releases it on exit. Look for this line near the start:

```
Sleep prevention active for this run (method=caffeinate). The display may still switch off; the machine will not sleep.
```

The lock is optional — if `wakepy` is missing or the platform is unsupported, the run still
starts and logs a warning instead. Settings the lock cannot cover:

- **macOS**: stay on the power adapter and **keep the lid open**. Closing the lid sleeps the
  machine regardless of the lock unless an external display and keyboard are attached.
  Enable "Wake for network access" in System Settings → Battery / Energy Saver.
- **Windows**: check the Wi-Fi adapter's power saving under Device Manager → Network
  adapters → *your adapter* → Properties → Advanced → Power Saving Mode → Maximum
  Performance.

To prevent sleep manually (e.g. `wakepy` unavailable, or you are running something other
than the pipeline):

```bash
# macOS: sleep is blocked only while the wrapped command runs
caffeinate -ims ./run_pipeline.sh --channel_url "https://www.youtube.com/@username" --auto
```

```powershell
# Windows: change the plan, then restore your previous values afterwards
powercfg /change standby-timeout-ac 0
powercfg /change monitor-timeout-ac 0
```

### Interpreting transcript statuses
`data/raw/transcripts/transcripts.csv` includes a `status` column:
- `transcript_available`: transcript fetched successfully via API
- `no_transcript`: no transcript found for that video/language
- `api_blocked`: YouTube blocked transcript requests (e.g., IP blocked / bot detection)
- `api_disabled`: transcript API was disabled for the rest of the run after repeated/blocking failures
- `whisperx_available`: transcript generated via WhisperX (audio transcription)
- `whisperx_error`: WhisperX failed for that video (see `whisper_error` column when present)
- `transcript_request_failed` / `transcript_error`: request/parse errors

Audio downloads are attempted for any rows that are **not** `transcript_available` (including `api_blocked/api_disabled`), so you still get a fallback path via audio+Whisper.

### Run Tests
```bash
pytest -v              # Verbose
pytest -q              # Quiet
pytest tests/test_io_backup.py  # Single file
```

### Check Configuration
```bash
cat .env                         # View environment variables
cat src/config/settings.py      # View settings
```

---

## File Locations Quick Reference

| What | Where |
|------|-------|
| **Videos CSV** | `data/raw/videos/videos.csv` |
| **Captions metadata** | `data/raw/captions/captions_metadata.csv` |
| **Transcripts CSV** | `data/raw/transcripts/transcripts.csv` |
| **Audio files** | `data/audio/*.webm` |
| **Logs** | `data/logs/app.log` |
| **Backups** | `data/logs/backups/*.csv` |
| **Run backups (prompt “Back Up”)** | `data/runs/<channel>/<timestamp>/...` |
| **API key** | `.env` (YOUTUBE_API_KEY) |
| **Secrets** | `config/client_secrets.json`, `config/token.json` |
| **Source code** | `src/pipeline/*.py` |
| **Tests** | `tests/test_*.py` |

---

## Import Reference

```python
# Configuration
from src.config import settings
# Access: settings.VIDEOS_CSV, settings.YOUTUBE_API_KEY

# Pipeline functions
from src.pipeline.videos import fetch_channel_videos
from src.pipeline.transcripts import fetch_transcripts
from src.pipeline.audio import download_audio_from_csv

# Utilities
from src.utils.logging import get_logger
from src.utils.io import write_csv_with_backup
```

---

## Environment Variables (.env)

```bash
YOUTUBE_API_KEY=YOUR_KEY_HERE          # Required
LOG_LEVEL=INFO                         # Optional (DEBUG/INFO/WARNING/ERROR)
COOKIES_FILE=./config/cookies.txt      # Optional
CLIENT_SECRETS_FILE=./config/client_secrets.json  # Optional
DATA_DIR=./data                        # Optional
```

---

## Common Tasks

### Add a new video source
```python
# Edit or create a CSV at data/raw/videos/videos.csv with:
# videoId,title
# VIDEO_ID_1,Title 1
# VIDEO_ID_2,Title 2
```

### Fetch transcripts only (no audio)
```bash
python -m src.pipeline.pipeline --channel_url "URL" --no_audio
```

### Check what was downloaded
```bash
ls -lh data/audio/              # Audio files
cat data/logs/app.log           # Full log
tail -20 data/logs/app.log      # Recent entries
```

### View backups
```bash
ls -lt data/logs/backups/       # Timestamped backups
```

---

## Troubleshooting Quick Fixes

### "ModuleNotFoundError: No module named 'src'"
```bash
# Make sure you're in project root
cd /Users/lyanovic/Automation/YouTubeCaptionsExtractor
python -m src.pipeline.pipeline --help
```

### "YOUTUBE_API_KEY not set"
```bash
# Check .env exists and has the key
cat .env
# Add if missing:
echo "YOUTUBE_API_KEY=YOUR_KEY_HERE" >> .env
```

### Preflight fails: "Unable to find the server at youtube.googleapis.com"
- This means the YouTube API check couldn’t reach Google (network blocked/offline/DNS issues).
- Fix your network, or run with `--optional_preflight` if you intentionally want to proceed without aborting on preflight failures.

### yt-dlp warns about missing JS runtime / EJS challenges
If you see warnings like:
- "No supported JavaScript runtime could be found"
- "challenge solving failed"
- "Remote component challenge solver script ... was skipped"

Install a supported JS runtime (recommended: **Node.js**), then re-run.

### Tests fail
```bash
# Ensure venv active and in project root
cd /Users/lyanovic/Automation/YouTubeCaptionsExtractor
source venv/bin/activate
pytest -v
```

### Import errors in IDE
- Restart IDE
- Mark `src/` as "Sources Root" in project settings
- Invalidate caches (if JetBrains IDE)

---

## Documentation Index

| File | Purpose |
|------|---------|
| [`../README.md`](../README.md) | Usage guide & quickstart |
| **THIS FILE** | Quick reference card: commands, flags, preflight checks, troubleshooting |
| [`COOKIES_GUIDE.md`](COOKIES_GUIDE.md) | Exporting YouTube cookies that actually authenticate |
| [`INSTAGRAM_QUICKSTART.md`](INSTAGRAM_QUICKSTART.md) | Instagram pipeline quickstart |
| [`INSTAGRAM_REQUIREMENTS.md`](INSTAGRAM_REQUIREMENTS.md) | Instagram pipeline requirements |
| [`DISTRIBUTION_PLAN.md`](DISTRIBUTION_PLAN.md) | Packaging & distribution notes |

---

## Structure at a Glance

```
YouTubeCaptionsExtractor/
├── README.md     → Usage guide & quickstart
├── src/          → Python code
├── docs/         → Documentation (you are here)
├── scripts/      → Helper scripts
├── tests/        → pytest tests
├── data/         → CSVs, audio, logs (gitignored)
├── config/       → Secrets (gitignored)
└── archive/      → Old scripts/data (gitignored)
```

---

## Key Principles

1. **Secrets in .env or config/**, never in code
2. **Data in data/**, never in src/
3. **Import from src.**, not root scripts
4. **Check data/logs/app.log** for debugging
5. **Backups automatic** on CSV overwrites

---

## Status Check

```bash
# Is everything working?
pytest -q                    # All tests should pass
python -m src.pipeline.pipeline --help  # Should show help
cat .env                     # Should have YOUTUBE_API_KEY
```

All green? **You're ready to go!** ✅

---

**Keep this file handy for daily use!**

---

## Audio Transcription & Diarization (WhisperX)

### Install WhisperX and dependencies

```bash
./venv/bin/pip install whisperx torch
# For diarization (optional):
./venv/bin/pip install pyannote.audio
```

### Transcribe all audio files (.webm) in a directory

```bash
./venv/bin/python -m src.pipeline.whisper_transcribe --input_dir data/audio --output_dir data/transcripts
```

- This will auto-detect language for each file and output JSON transcripts with word-level timestamps.

### Transcribe with speaker diarization (assigns speaker labels)

```bash
./venv/bin/python -m src.pipeline.whisper_transcribe --input_dir data/audio --output_dir data/transcripts --diarize --hf_token <your_huggingface_token>
```
- `--diarize` enables speaker diarization (requires `pyannote.audio` and a HuggingFace token for the diarization model).
- `--hf_token` is your HuggingFace access token (see https://huggingface.co/settings/tokens).

#### Output format
Each transcript is a JSON file like:
```json
{
  "file": "example1.webm",
  "model": "medium",
  "language": "en",
  "duration_sec": 123.45,
  "text": "Full transcript ...",
  "segments": [
    {
      "id": 0,
      "start": 0.0,
      "end": 5.2,
      "text": "First sentence ...",
      "word": "First",
      "speaker": "SPEAKER_00"  // Only if diarization enabled
    }
  ],
  "speaker_segments": [ ... ] // Only if diarization enabled
}
```

#### Options
- `--whisper_model` (default: medium): Whisper model size (tiny, base, small, medium, large, etc.)
- `--languages_hint`: Comma-separated language codes to prefer (e.g. `en,es,fr`)
- `--whisper_device`: cpu or cuda
- `--whisper_compute_type`: float32, int8, etc.
- `--whisper_watchdog_seconds`: per-file timeout that also isolates each file in its own
  process. Left unset, CPU runs isolate by default (`WHISPER_CPU_WATCHDOG_SECONDS`, 7200s)
  and cuda/mps runs stay in-process. Pass `0` to force in-process transcription.

#### Memory on CPU runs
Long audio at `medium`/`float32` on CPU can peak high enough for macOS to `SIGKILL` the
run ("Killed: 9"), which no handler can catch. Two defences:
- Per-file process isolation is on by default, so memory returns to the OS after each
  file instead of ratcheting up, and a kill costs one video rather than the whole run.
- `--whisper_compute_type int8` cuts model memory substantially for a small accuracy cost.

Each `Saved transcript:` log line reports `peak_rss`, the high-water memory for the
process that produced it — use it to size the model and compute type for your machine.

#### Model selection: speed vs. accuracy
- The default model is `medium` (good balance for most users).
- You only need to specify `--whisper_model` if you want a different model.
- **Recommended for English-only:** `small.en` or `medium.en` (faster, less VRAM, still accurate)
- **Best accuracy (slowest, needs lots of VRAM):** `large-v3`
- **Fastest (least accurate):** `tiny` or `base`
- For non-English, use the non-`.en` models (e.g. `medium`, `large-v3`).

#### Compute type: memory vs. accuracy
- `float32` (default): full precision, largest memory footprint.
- `int8`: stores weights as 8-bit integers, roughly a quarter of the memory. Slightly more
  errors on hard audio (quiet speech, strong accents, noise); usually unnoticeable on clear speech.
- Reach for `int8` first when a long file is killed — it keeps the `medium` model's quality
  advantage, whereas dropping to `small`/`base` loses more accuracy.

**Example:**
- Use default (medium):
  ```bash
  ./venv/bin/python -m src.pipeline.whisper_transcribe --input_dir data/audio --output_dir data/transcripts
  ```
- Use a different model:
  ```bash
  ./venv/bin/python -m src.pipeline.whisper_transcribe --input_dir data/audio --output_dir data/transcripts --whisper_model small.en
  ```

#### Notes
- If diarization is not enabled, `speaker` and `speaker_segments` are omitted.
- If you see errors about missing models, check your installation and HuggingFace token.
- For more, see `./venv/bin/python -m src.pipeline.whisper_transcribe --help`

---

## LLM-Based Transcript Screening (Hate Speech, Legal, Antisemitic)

### Definitions
- Edit `config/llm_screening_definitions.md` to update what is considered hate speech, legal breaches, or antisemitic speech.

### How to run
1. Set your Perplexity API key in your environment:
   ```bash
   export PERPLEXITY_API_KEY=pxy-...your_key...
   ```
2. Run the screening script:
   ```bash
   python src/pipeline/llm_screen_transcripts.py
   ```
3. After processing, the summary report will open automatically (or see `data/llm_reports/summary.json`).

### Output
- If nothing is found: summary.json contains a statement that none found.
- If flagged: Each entry includes transcript file, video URL, timestamp, verbatim text, and LLM explanation.

### Notes
- Perplexity API is not free. You need an API key from https://docs.perplexity.ai/.
- The script uses the `sonar-reasoning-pro` model for best reasoning.
- Definitions are fully user-editable in the config file.

