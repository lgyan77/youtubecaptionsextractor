# Distribution Plan

Notes on what is needed to make this tool distributable to other users on their own machines.

---

## Current State

The tool works end-to-end on the developer's Mac. Each user runs it locally — YouTube and Instagram pipelines use the user's own browser session and API credentials. No shared server or shared credentials are needed by design.

---

## What Each User Needs (Manual Steps Today)

### System Dependencies
| Dependency | How to install | Notes |
|---|---|---|
| Python 3.11+ | python.org or `brew install python` | 3.13 tested |
| ffmpeg | `brew install ffmpeg` (Mac) / `choco install ffmpeg` (Windows) | Required for audio conversion |
| Firefox | firefox.com | Required for Instagram browser collector |
| geckodriver | Must match installed Firefox version exactly | Selenium will fail silently if version mismatches |

### Python Dependencies
```
pip install -r requirements.txt
```
**Warning:** `torch` is ~2GB and installation varies by platform:
- Mac Apple Silicon: `pip install torch` (uses MPS)
- Mac Intel / Linux CPU: `pip install torch --index-url https://download.pytorch.org/whl/cpu`
- Windows: additional complexity, not tested

### Configuration (`.env` file)
Copy `.env.example` to `.env` and fill in:
- `YOUTUBE_API_KEY` — requires a Google Cloud project with YouTube Data API v3 enabled (non-trivial for non-technical users)
- `COOKIES_FILE` — export YouTube cookies from their own browser using a browser extension

### First Run
- WhisperX models (~1.5GB) download automatically on first use — slow but one-time
- Alignment models per language download on first use as well

### Instagram
- Must be logged into Instagram in their local Firefox
- Firefox profile path is currently a manual CLI argument (see improvement below)

---

## Known Friction Points

1. **`torch`/`whisperx` installation** — biggest source of setup failures; varies significantly between Mac (Apple Silicon vs Intel), Windows, Linux
2. **YouTube API key** — requires a Google Cloud account; non-trivial for non-technical users
3. **geckodriver version pinning** — must match Firefox version; breaks silently
4. **Windows incompatibility** — `run_pipeline.sh` is bash; won't work on Windows without WSL
5. **Firefox profile path** — user must manually find and type their profile directory
6. **No guided setup** — user must manually install system dependencies, Python, configure `.env`

---

## Improvements Needed for Distribution

### High Priority

- [ ] **Auto-detect Firefox profile** — read Firefox's `profiles.ini` to find the default profile automatically; make `--collector_user_data_dir` optional
- [ ] **`setup.py` or `setup.sh`/`setup.bat`** — guided installer that installs system deps, Python packages, validates versions, runs preflight
- [ ] **Cross-platform entry point** — replace `run_pipeline.sh` bash script with a Python CLI entry point (`python -m src.pipeline` or a console script) that works on Mac, Linux, and Windows
- [ ] **Extend preflight checks to Instagram** — check geckodriver version vs Firefox version, check Firefox profile exists, check Instagram cookies are valid

### Medium Priority

- [ ] **Pin `torch` version** with platform-specific install instructions in `requirements.txt` or a `requirements-gpu.txt` / `requirements-cpu.txt` split
- [ ] **Make YouTube API key optional** — fall back gracefully to WhisperX-only mode if no API key is configured, with a clear message
- [ ] **Geckodriver auto-install** — use `webdriver-manager` library to automatically download the correct geckodriver version
- [ ] **First-run wizard** — interactive setup that walks through `.env` configuration, validates API key, exports cookies

### Low Priority / Future

- [ ] **Docker image** — solves all dependency issues for YouTube pipeline; Instagram browser automation requires display forwarding (complex)
- [ ] **Web UI** — local Flask/FastAPI interface for triggering runs, monitoring progress, downloading results without using the terminal
- [ ] **Headless Instagram mode** — add `--headless` flag to browser collector once confirmed it doesn't affect Instagram's bot detection

---

## Architecture Notes

### Why local-only (not a shared server)
- Instagram uses the user's own browser session (cookies). These cannot be shared or moved to a server without security risk and datacenter IP blocking.
- YouTube cookies are similarly personal.
- Each user runs the tool on their own machine with their own credentials. This is the correct design.

### If a shared web interface is ever needed
The only viable architecture is a "reverse agent" model:
- A lightweight server hosts the web UI and job queue
- Each user's machine runs a local worker agent that picks up jobs, runs the browser locally, and returns results to the server
- This is significantly more complex (Celery/Redis or similar) and only worth building if multiple users need a single shared interface
- Simpler alternative: each user runs the web UI locally on their own machine and accesses it via browser at `localhost`
