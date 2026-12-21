import os
from pathlib import Path
from dotenv import load_dotenv

# Load .env if present
load_dotenv()

ROOT_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = Path(os.getenv("DATA_DIR", ROOT_DIR / "data"))
RAW_DIR = DATA_DIR / "raw"
PROCESSED_DIR = DATA_DIR / "processed"
LOG_DIR = DATA_DIR / "logs"
BACKUP_DIR = LOG_DIR / "backups"
RUNS_DIR = DATA_DIR / "runs"
AUDIO_DIR = DATA_DIR / "audio"
CAPTIONS_SRT_DIR = DATA_DIR / "captions" / "srt"
WHISPER_TRANSCRIPTS_DIR = DATA_DIR / "transcripts"

VIDEOS_CSV = RAW_DIR / "videos" / "videos.csv"
CAPTIONS_METADATA_CSV = RAW_DIR / "captions" / "captions_metadata.csv"
TRANSCRIPTS_CSV = RAW_DIR / "transcripts" / "transcripts.csv"
TRANSCRIPTS_CLEAN_CSV = PROCESSED_DIR / "transcripts" / "transcripts_clean.csv"

COOKIES_FILE = Path(os.getenv("COOKIES_FILE", ROOT_DIR / "config" / "cookies.txt"))
CLIENT_SECRETS_FILE = Path(os.getenv("CLIENT_SECRETS_FILE", ROOT_DIR / "config" / "client_secrets.json"))
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

# Preflight probes this video to prove cookies actually unlock age-restricted content.
# It must be a video that yt-dlp cannot reach anonymously; preflight verifies that
# itself and reports the check as inconclusive rather than passing if it can.
# Override if YouTube removes it or lifts its age restriction.
AGE_GATE_CANARY_VIDEO_ID = os.getenv("AGE_GATE_CANARY_VIDEO_ID", "Tq92D6wQ1mg")

# Warn when session cookies are this close to expiring, so a long run does not
# lose authentication midway.
COOKIES_EXPIRY_WARN_DAYS = int(os.getenv("COOKIES_EXPIRY_WARN_DAYS", "7"))

# Per-file timeout applied when CPU transcription runs in its own subprocess (the
# default — see _resolve_whisper_watchdog_seconds). Generous enough for multi-hour
# audio at roughly 0.3x realtime, since exceeding it discards that video's output.
WHISPER_CPU_WATCHDOG_SECONDS = int(os.getenv("WHISPER_CPU_WATCHDOG_SECONDS", "7200"))

# Transcript characters per exported Markdown document, chosen so the rendered
# document — transcripts plus headings and per-video metadata — stays under
# 300,000 characters, roughly 75,000 tokens. Also the threshold above which a
# completed run exports at all. A single transcript longer than this still gets a
# document of its own rather than being split, so it can exceed the limit.
TRANSCRIPT_DOCS_MAX_CHARS = int(os.getenv("TRANSCRIPT_DOCS_MAX_CHARS", "290000"))

for p in [RAW_DIR / "videos", RAW_DIR / "captions", RAW_DIR / "transcripts", PROCESSED_DIR / "transcripts", LOG_DIR, BACKUP_DIR, RUNS_DIR, AUDIO_DIR, CAPTIONS_SRT_DIR, WHISPER_TRANSCRIPTS_DIR]:
    p.mkdir(parents=True, exist_ok=True)
