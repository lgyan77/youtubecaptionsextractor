# YouTubeCaptionsExtractor

Pipeline to fetch YouTube channel videos, transcripts, and optionally download audio for videos without transcripts.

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
  config/          # settings.py loads .env
  utils/           # logging + IO helpers
data/
  raw/             # input & fetched CSVs
  processed/       # cleaned or enriched outputs
  audio/           # downloaded audio files
  captions/srt/    # SRT caption files (future)
  logs/            # app.log + backups
archive/           # legacy scripts & old data backups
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
```

## Environment Variables (.env)
- YOUTUBE_API_KEY: API key for Data API
- LOG_LEVEL: INFO/DEBUG/etc
- COOKIES_FILE, CLIENT_SECRETS_FILE, DATA_DIR override

## CSV Schemas
videos.csv:
videoId,title

transcripts.csv:
videoId,video_url,transcript,status

## Backups
Any overwritten CSV is backed up to data/logs/backups/<name>_<timestamp>.csv

## Authenticated downloads (cookies)
- Some videos require cookies for access (age/region restrictions).
- See `scripts/COOKIES_GUIDE.md` for step-by-step extraction methods.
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
- Tests (pytest)
- Transcript cleaning & enrichment
- Captions SRT integration
- Error retry/backoff

## License
MIT (add license file if desired)
