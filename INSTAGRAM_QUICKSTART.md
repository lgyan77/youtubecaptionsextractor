## Instagram quickstart (public profiles)

This repo can download media from a public Instagram profile and transcribe it with WhisperX.

### Prereqs

- You must be **logged into Instagram** in your browser (recommended: Firefox).
- `ffmpeg` installed (already required for YouTube flow).
- Python venv for this repo activated.

### Run (download + transcribe, robust defaults)

```bash
./venv/bin/python -m src.instagram.pipeline \
  --profile_url "https://www.instagram.com/ACCOUNT_HANDLE/" \
  --cookies_from_browser firefox \
  --whisper_model small \
  --whisper_compute_type int8 \
  --whisper_watchdog_seconds 7200
```

### Max completeness discovery (browser collector)

If yt-dlp cannot enumerate the profile (common with infinite scroll changes), use:

```bash
./venv/bin/python -m src.instagram.pipeline \
  --profile_url "https://www.instagram.com/ACCOUNT_HANDLE/" \
  --enumerator browser \
  --collector_browser firefox \
  --collector_user_data_dir "$HOME/Library/Application Support/Firefox/Profiles/<your>.default-release" \
  --whisper_watchdog_seconds 7200
```

Notes:
- For the collector to see more than the first page, it usually needs a **logged-in browser session**.
- `--collector_user_data_dir` should point at a Firefox profile directory (contains `cookies.sqlite`).
- The collector will **copy a minimal subset** of your Firefox profile (cookies + small state) into `data/ig/<handle>/.collector/` to avoid Firefox profile lock conflicts.

### If the collector finds 0 URLs

This usually means Instagram showed the automation browser a **bot-check** (often Cloudflare Turnstile) or a **login wall**.

Check:

- `data/ig/<handle>/.collector/geckodriver.log`
- `data/ig/<handle>/.collector/snapshot_*.html` (captured debug page source)

In that case you generally need to:
- open the profile normally in Firefox and confirm you can view it while logged in
- rerun the collector using the same logged-in profile directory

### If you see "marked as broken" / "Unable to extract data"

This means **yt-dlp's Instagram extractor is broken upstream** (Instagram changed something).

Try:

```bash
./venv/bin/python -m pip install -U yt-dlp
```

Then rerun the same command.

### Where outputs go

All Instagram outputs are separate from YouTube and live under:

- `data/ig/<handle>/posts.csv`
- `data/ig/<handle>/transcripts.csv`
- `data/ig/<handle>/media/`
- `data/ig/<handle>/whisper_json/`

### Resume behavior

- Re-running the same command resumes:
  - discovery is preserved in `posts.csv` (items are never silently dropped)
  - downloads are skipped via `download_archive.txt`
  - transcripts already marked `whisperx_available` are skipped

### Anti-detection throttling

Downloads are throttled to avoid triggering Instagram's automation detection:

- **Randomized delays** (4-12 s by default) between each post download, with progressive
  slowdown after every 20 downloads.
- **Session download cap** of ~50 per run (±20 % jitter so exact count varies each session).
  Re-run the same command to continue where you left off.
- **Session cooldown** of 4 hours (default). After downloads finish, a cooldown is enforced
  before the next download session can start. Transcription of already-downloaded media
  continues normally during cooldown.
- **Shuffled download order** — posts are processed in random order each session, so the
  access pattern does not look sequential.

Override with `--delay_min`, `--delay_max`, `--max_downloads_per_session 0` (unlimited),
`--min_hours_between_sessions 0` (no cooldown).
For large channels (500+ posts), plan on multiple runs spread over days.

### Common variants

- **Limit to first N items** (for testing):

```bash
./venv/bin/python -m src.instagram.pipeline \
  --profile_url "https://www.instagram.com/ACCOUNT_HANDLE/" \
  --max_posts 25 \
  --cookies_from_browser firefox
```

- **Download only**:

```bash
./venv/bin/python -m src.instagram.pipeline \
  --profile_url "https://www.instagram.com/ACCOUNT_HANDLE/" \
  --download_only \
  --cookies_from_browser firefox
```

- **Transcribe only** (use existing downloads):

```bash
./venv/bin/python -m src.instagram.pipeline \
  --profile_url "https://www.instagram.com/ACCOUNT_HANDLE/" \
  --transcribe_only \
  --whisper_watchdog_seconds 7200
```

### If you get "auth required / checkpoint"

The pipeline uses `--cookies_from_browser firefox` to read your Instagram session
directly from Firefox's cookie database on disk. No manual cookie export is needed,
but a few things must be true for it to work:

1. **You must be logged into Instagram in Firefox** — open `instagram.com` in Firefox
   and confirm you see your feed (not a login page). If your session expired, log in again.

2. **Close Firefox before running the pipeline** — Firefox locks its cookie database
   while running. If Firefox is open, `yt-dlp` may get stale or empty cookies.
   Quit Firefox, then start the pipeline.

3. **Use the correct browser name** — if you use a different browser, replace `firefox`
   with `chrome`, `safari`, `edge`, etc. The browser must have a logged-in Instagram session.

4. **macOS Keychain prompt** — on first use, macOS may ask you to allow access to the
   browser's encrypted cookie store. Click "Allow" (or "Always Allow") when prompted.

If it still fails after the above:

- Try logging out and back into Instagram in Firefox, then retry.
- As a last resort, export cookies manually to a Netscape-format `cookies.txt` file
  (e.g. using a browser extension) and pass `--cookies /path/to/cookies.txt` instead
  of `--cookies_from_browser`.

### If some posts fail

- Check `data/ig/<handle>/posts.csv`:
  - `download_status` shows which items are pending/failed (`download_error`, `rate_limited`, etc.)
- Check `data/ig/<handle>/transcripts.csv`:
  - `status` shows transcription state (`whisperx_timeout`, `whisperx_error`, etc.)
