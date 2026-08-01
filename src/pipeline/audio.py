from pathlib import Path
import pandas as pd
import yt_dlp
import shutil
import time
import random
from typing import Callable, Iterable
from src.config.settings import AUDIO_DIR
from src.utils.logging import get_logger

logger = get_logger(__name__)

_NEEDS_AUDIO_STATUSES = {
    "no_transcript",
    "api_blocked",
    "api_disabled",
    "transcript_error",
    "transcript_request_failed",
}

def _js_runtimes_config():
    # yt-dlp increasingly requires a JS runtime for YouTube extraction.
    # Prefer deno (yt-dlp default), then node, then bun/quickjs if installed.
    for rt in ("deno", "node", "bun", "quickjs"):
        if shutil.which(rt):
            return {rt: {}}
    return {"deno": {}}  # keep default; yt-dlp will warn if missing


def _is_rate_limited_error(exc: Exception) -> bool:
    msg = str(exc)
    return ("HTTP Error 429" in msg) or ("Too Many Requests" in msg)

def _is_session_cooldown_error(exc: Exception) -> bool:
    msg = str(exc)
    return "rate-limited by YouTube for up to an hour" in msg

# Walls the user can clear by re-exporting cookies. These must never count as permanent:
# pipeline._record_unavailable writes status="unavailable", which retires a video from every
# future run, so misclassifying an expired login silently discards fetchable videos.
_AUTH_RECOVERABLE_MARKERS = (
    "sign in to confirm your age",
    "confirm your age",
    "age-restricted",
    "this video may be inappropriate",
    "sign in to confirm you're not a bot",
    "sign in to confirm you are not a bot",
    "members-only",
    "join this channel",
)
# Deliberately not matched here: yt-dlp appends its generic "Use --cookies..." login hint to
# private-video errors too, so keying off that hint would make unfixable videos retry forever.

# Errors that indicate a video can never be downloaded — no point retrying.
_PERMANENT_FAILURE_MARKERS = (
    "video unavailable",
    "this video is private",
    # YouTube reports this as "Private video. Sign in if you've been granted access",
    # which the phrasing above does not match.
    "private video",
    "has been removed",
    "blocked it in your country",
    "copyright",
    # YouTube's geo message is "The uploader has not made this video available in your
    # country"; the shorter phrasing below never matched it, so geo-blocked videos were
    # retried forever instead of being retired.
    "not made this video available in your country",
    "not available in your country",
    "due to geo restriction",
    "this video has been removed",
    "account associated with this video has been terminated",
)

def _is_auth_recoverable_failure(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _AUTH_RECOVERABLE_MARKERS)

def _is_permanent_failure(exc: Exception) -> bool:
    # An authentication wall wins over the permanent markers. YouTube's age-gate wording
    # has historically included phrases like "video unavailable", so testing permanence
    # first would retire videos that a fresh login would download.
    if _is_auth_recoverable_failure(exc):
        return False
    msg = str(exc).lower()
    return any(marker in msg for marker in _PERMANENT_FAILURE_MARKERS)


class RateLimitedStop(RuntimeError):
    def __init__(self, message: str, retry_after_seconds: int = 3600):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


def download_audio_from_csv(
    csv_path: Path,
    audio_folder: Path = AUDIO_DIR,
    cookies_file: Path = None,
    *,
    return_downloaded_files: bool = False,
    on_downloaded: Callable[[Path], None] | None = None,
    stop_on_rate_limit: bool = True,
    skip_if_audio_exists: bool = True,
    audio_extensions: Iterable[str] = ("webm", "mp4", "m4a", "mp3"),
    allowed_video_ids: set[str] | None = None,
):
    csv_path = Path(csv_path)
    audio_folder = Path(audio_folder)
    audio_folder.mkdir(parents=True, exist_ok=True)

    if not csv_path.exists():
        raise FileNotFoundError(f"Transcripts CSV not found: {csv_path}")

    df = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
    if df.empty:
        logger.warning(f"{csv_path} empty – nothing to download")
        return (audio_folder, [], []) if return_downloaded_files else (audio_folder, [])

    if allowed_video_ids is not None and "videoId" in df.columns:
        df = df[df["videoId"].astype(str).isin(allowed_video_ids)].copy()

    if "status" in df.columns:
        df = df[df["status"].isin(_NEEDS_AUDIO_STATUSES)].copy()
    else:
        df = df.copy()
    if df.empty:
        logger.info("No rows requiring audio download")
        return (audio_folder, [], []) if return_downloaded_files else (audio_folder, [])

    if 'video_url' not in df.columns:
        df['video_url'] = df['videoId'].apply(lambda vid: f"https://www.youtube.com/watch?v={vid}")

    logger.info(f"Downloading audio for {len(df)} videos")

    ydl_opts = {
        'format': 'bestaudio/best',
        'outtmpl': f'{audio_folder}/%(id)s.%(ext)s',
        'noplaylist': True,
        'quiet': True,
        'noprogress': True,
        # yt-dlp's Python API names this 'cookiefile'; 'cookies' is silently ignored,
        # which makes every age-restricted download fail as an anonymous request.
        'cookiefile': str(cookies_file) if cookies_file and Path(cookies_file).exists() else None,
        'extractor_args': {'youtube': {'player_client': ['default']}},
        'js_runtimes': _js_runtimes_config(),
        # Allow fetching the recommended EJS challenge solver script if yt-dlp needs it.
        # (yt-dlp expects a list of allowed remote components, e.g. ['ejs:github']).
        'remote_components': ['ejs:github'],
        # Reduce rate limiting likelihood; YouTube is sensitive to bursty traffic.
        'sleep_interval_requests': 2.0,
        'retries': 3,
        'extractor_retries': 3,
        'fragment_retries': 3,
    }

    log_rows = []
    downloaded_files: list[Path] = []
    permanently_failed: list[str] = []
    auth_blocked: list[str] = []

    def _find_existing_audio(video_id: str) -> Path | None:
        for ext in audio_extensions:
            p = audio_folder / f"{video_id}.{ext}"
            if p.exists() and p.stat().st_size > 0:
                return p
        # fallback: any matching prefix
        matches = sorted(audio_folder.glob(f"{video_id}.*"))
        for p in matches:
            if p.is_file() and p.stat().st_size > 0:
                return p
        return None

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        for _, row in df.iterrows():
            video_id = str(row['videoId'])
            video_url = str(row['video_url'])
            title = row.get('title', 'Untitled')

            if skip_if_audio_exists:
                existing_audio = _find_existing_audio(video_id)
                if existing_audio is not None:
                    logger.info(f"Skipping download (audio exists): {existing_audio.name}")
                    downloaded_files.append(existing_audio)
                    if on_downloaded:
                        try:
                            on_downloaded(existing_audio)
                        except Exception as e:
                            raise RuntimeError(f"Post-download processing failed for {existing_audio.name}: {e}") from e
                    continue

            attempt = 0
            backoff = 5.0
            while True:
                attempt += 1
                try:
                    info = ydl.extract_info(video_url, download=False)
                    if info.get('duration') is None:
                        raise ValueError("Video unavailable or private")
                    ydl.download([video_url])
                    ext = info.get('ext', 'webm')
                    audio_file = audio_folder / f"{video_id}.{ext}"
                    if not audio_file.exists() or audio_file.stat().st_size <= 0:
                        raise ValueError("Download failed – file missing")
                    log_rows.append({'videoId': video_id,'title': title,'audio_file': str(audio_file),'duration_sec': info.get('duration',0),'status':'Downloaded'})
                    downloaded_files.append(audio_file)
                    logger.info(f"Downloaded {audio_file} duration={info.get('duration',0)}")
                    if on_downloaded:
                        try:
                            on_downloaded(audio_file)
                        except Exception as e:
                            raise RuntimeError(f"Post-download processing failed for {audio_file.name}: {e}") from e
                    # Light jitter to avoid bursty patterns.
                    time.sleep(0.8 + random.random() * 0.6)
                    break
                except Exception as e:
                    if stop_on_rate_limit and _is_session_cooldown_error(e):
                        raise RateLimitedStop(
                            f"YouTube rate-limited this session for up to an hour. Stopping immediately after partial progress. Last video: {video_id}",
                            retry_after_seconds=3600,
                        ) from e
                    if _is_rate_limited_error(e) and attempt < 5:
                        sleep_s = backoff + random.random() * 1.5
                        logger.warning(f"{video_id}: rate limited (429). Backing off {sleep_s:.1f}s then retrying (attempt {attempt}/5)")
                        time.sleep(sleep_s)
                        backoff *= 2
                        continue
                    logger.error(f"Skipped {video_id}: {e}")
                    log_rows.append({'videoId': video_id,'title': title,'audio_file': '', 'duration_sec':0,'status':f"Error: {e}"})
                    if _is_auth_recoverable_failure(e):
                        logger.warning(
                            f"{video_id}: blocked by a YouTube sign-in/age wall — left for retry, "
                            "not marked unavailable (fixable with fresh cookies)"
                        )
                        auth_blocked.append(video_id)
                    elif _is_permanent_failure(e):
                        logger.warning(f"{video_id}: permanent failure (geo-blocked/removed/private) — marking unavailable")
                        permanently_failed.append(video_id)
                    if stop_on_rate_limit and _is_rate_limited_error(e) and attempt >= 5:
                        raise RateLimitedStop(
                            f"Persistent HTTP 429 rate limiting. Stopping immediately after partial progress. Last video: {video_id}",
                            retry_after_seconds=3600,
                        ) from e
                    break

    pd.DataFrame(log_rows).to_csv(audio_folder / 'download_log.csv', index=False)
    logger.info(f"Audio download log written: {audio_folder / 'download_log.csv'}")
    if auth_blocked:
        shown = ", ".join(auth_blocked[:10]) + ("…" if len(auth_blocked) > 10 else "")
        logger.warning(
            f"{len(auth_blocked)} video(s) blocked by YouTube authentication: {shown}. "
            "These stay eligible for retry. Verify your cookies (see docs/QUICK_REFERENCE.md "
            "\"Verify\") and re-run; without working cookies they cannot be downloaded."
        )
    if return_downloaded_files:
        return (audio_folder, downloaded_files, permanently_failed)
    return (audio_folder, permanently_failed)
