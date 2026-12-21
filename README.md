# YouTubeCaptionsExtractor

[![CI](https://github.com/lgyan77/youtubecaptionsextractor/actions/workflows/ci.yml/badge.svg)](https://github.com/lgyan77/youtubecaptionsextractor/actions/workflows/ci.yml)

Pipeline to fetch YouTube channel videos, transcripts, and optionally download audio for videos without transcripts.

## Documentation
| Guide | Purpose |
|-------|---------|
| [`docs/QUICK_REFERENCE.md`](docs/QUICK_REFERENCE.md) | Commands, flags, preflight checks, troubleshooting |
| [`docs/COOKIES_GUIDE.md`](docs/COOKIES_GUIDE.md) | Exporting YouTube cookies that actually authenticate |
| [`docs/INSTAGRAM_QUICKSTART.md`](docs/INSTAGRAM_QUICKSTART.md) | Instagram pipeline quickstart |
| [`docs/INSTAGRAM_REQUIREMENTS.md`](docs/INSTAGRAM_REQUIREMENTS.md) | Instagram pipeline requirements |
| [`docs/DISTRIBUTION_PLAN.md`](docs/DISTRIBUTION_PLAN.md) | Packaging & distribution notes |

## Features
- Fetch channel uploads via YouTube Data API
- Retrieve generated or manual transcripts (youtube-transcript-api)
- Download audio (yt-dlp) for videos lacking transcripts
- Automatic CSV backup on overwrite
- Centralized configuration & logging

## Structure
```
src/
  pipeline/        # videos, transcripts, audio, orchestration
  instagram/       # Instagram collector pipeline
  config/          # settings.py loads .env
  utils/           # logging + IO helpers
docs/              # documentation
scripts/           # helper scripts (cookie extraction)
tests/             # pytest suite
data/              # CSVs, audio, logs (gitignored)
  raw/             # input & fetched CSVs
  processed/       # cleaned or enriched outputs
  audio/           # downloaded audio files
  captions/srt/    # SRT caption files (future)
  logs/            # app.log + backups
config/            # secrets (gitignored) cookies/client_secrets/token
```

## Quickstart
```bash
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env and add YOUTUBE_API_KEY
python -m src.pipeline.pipeline --channel_url "https://www.youtube.com/@username"
```

Skip audio:
```bash
python -m src.pipeline.pipeline --channel_url "https://www.youtube.com/@username" --no_audio
```

Specify languages (priority order):
```bash
python -m src.pipeline.pipeline --channel_url "https://www.youtube.com/@username" --langs "en,es"
```

**Note:** Both formats work:
- New: `https://www.youtube.com/@username` (recommended)
- Old: `https://www.youtube.com/channel/UC_xxx`
- URL suffixes like `/shorts` or `/videos` are automatically handled

## Tests
```bash
pip install -r requirements-dev.txt   # test deps only, no torch/whisper
pytest -q
```

## Environment Variables (.env)
- YOUTUBE_API_KEY: API key for Data API
- LOG_LEVEL: INFO/DEBUG/etc
- COOKIES_FILE, CLIENT_SECRETS_FILE, DATA_DIR override
- AGE_GATE_CANARY_VIDEO_ID, COOKIES_EXPIRY_WARN_DAYS: cookie preflight tuning
- WHISPER_CPU_WATCHDOG_SECONDS: per-file timeout for isolated CPU transcription (default 7200)
- WHISPERX_BATCH_SIZE, WHISPERX_HEARTBEAT_SECONDS: WhisperX memory/progress tuning

## CSV Schemas
videos.csv:
videoId,title

transcripts.csv:
videoId,video_url,transcript,status

## Backups
Any overwritten CSV is backed up to data/logs/backups/<name>_<timestamp>.csv

## Authenticated downloads (cookies)
- Some videos require cookies for access (age/region restrictions).
- See `docs/COOKIES_GUIDE.md` for step-by-step extraction methods.
- Default cookies path: `config/cookies.txt` (gitignored). You can override via `.env` using `COOKIES_FILE`.

## Automated cookie extraction
If you prefer not to use DevTools manually, use the Selenium helper:

```bash
python scripts/extract_cookies_selenium.py \
  --output config/cookies.txt \
  --wait 60
```

Options:
- `--user-data-dir ~/Library/Application\ Support/Google/Chrome` (macOS) to reuse an existing Chrome profile
- `--profile Default` to select a specific profile directory
- `--wait 60` seconds to allow sign-in before capture

Cookies will be saved to `config/cookies.txt` in Netscape format and are gitignored. The pipeline will pick them up automatically for audio downloads.

## Roadmap
- Transcript cleaning & enrichment
- Captions SRT integration
- Error retry/backoff

## License
MIT (add license file if desired)
