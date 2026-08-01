from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import yt_dlp

from src.config import settings
from src.instagram.browser_collector import collect_profile_post_urls_selenium
from src.utils.io import write_csv_with_backup
from src.utils.logging import get_logger

logger = get_logger(__name__)


_VIDEO_EXTS = {".mp4", ".webm", ".m4v", ".mov", ".mkv"}

_POSTS_COLUMNS = [
    "id",
    "url",
    "title",
    "timestamp",
    "download_status",
    "download_error",
    "media_file",
    "ext",
    "is_video",
    "info_json",
]


@dataclass
class DownloadOutcome:
    posts_csv: Path
    blocked_reason: str | None = None   # "auth_required" | "rate_limited" | None
    blocked_at: float | None = None     # time.monotonic() when blocked


def _write_csv_no_backup(df: pd.DataFrame, path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, index=False)
    return path


def _ig_handle_from_url(profile_url: str) -> str:
    u = (profile_url or "").strip().rstrip("/")
    if not u:
        raise ValueError("profile_url is required")
    # supports: https://www.instagram.com/<handle>/
    m = re.search(r"instagram\.com/([A-Za-z0-9._]+)/?$", u)
    if not m:
        raise ValueError(f"Could not parse Instagram handle from URL: {profile_url!r}")
    return m.group(1)


def _safe_slug(s: str) -> str:
    s = (s or "").strip()
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", s) or "profile"
    return s[:80]


@dataclass(frozen=True)
class IgPaths:
    root: Path
    profile_dir: Path
    media_dir: Path
    info_dir: Path
    whisper_dir: Path
    posts_csv: Path
    transcripts_csv: Path
    download_archive: Path


def _paths_for_profile(profile_url: str, *, root: Path | None = None) -> IgPaths:
    root = (root or (settings.DATA_DIR / "ig")).resolve()
    handle = _safe_slug(_ig_handle_from_url(profile_url))
    profile_dir = root / handle
    media_dir = profile_dir / "media"
    info_dir = profile_dir / "info"
    whisper_dir = profile_dir / "whisper_json"
    posts_csv = profile_dir / "posts.csv"
    transcripts_csv = profile_dir / "transcripts.csv"
    download_archive = profile_dir / "download_archive.txt"
    for p in (profile_dir, media_dir, info_dir, whisper_dir):
        p.mkdir(parents=True, exist_ok=True)
    return IgPaths(
        root=root,
        profile_dir=profile_dir,
        media_dir=media_dir,
        info_dir=info_dir,
        whisper_dir=whisper_dir,
        posts_csv=posts_csv,
        transcripts_csv=transcripts_csv,
        download_archive=download_archive,
    )


_COOLDOWN_FILE = ".last_download_session"


def _read_cooldown(profile_dir: Path) -> float | None:
    """Return the epoch timestamp of the last download session end, or None."""
    p = profile_dir / _COOLDOWN_FILE
    try:
        return float(p.read_text().strip())
    except Exception:
        return None


def _write_cooldown(profile_dir: Path) -> None:
    """Record the current time as the end of a download session."""
    p = profile_dir / _COOLDOWN_FILE
    p.write_text(str(time.time()))


def _check_cooldown(profile_dir: Path, min_hours: float) -> str | None:
    """Return a user-facing message if cooldown is still active, else None."""
    if min_hours <= 0:
        return None
    last = _read_cooldown(profile_dir)
    if last is None:
        return None
    elapsed_h = (time.time() - last) / 3600.0
    if elapsed_h >= min_hours:
        return None
    remaining_h = min_hours - elapsed_h
    if remaining_h < 1:
        remaining_str = f"{remaining_h * 60:.0f} minutes"
    else:
        remaining_str = f"{remaining_h:.1f} hours"
    from datetime import datetime, timezone
    resume_at = datetime.fromtimestamp(last + min_hours * 3600, tz=timezone.utc).astimezone()
    return (
        f"[ig] Download cooldown active — last session ended {elapsed_h:.1f}h ago.\n"
        f"     To avoid Instagram detection, downloads are paused for {remaining_str}.\n"
        f"     Next download window opens at: {resume_at.strftime('%Y-%m-%d %H:%M %Z')}\n"
        f"     Transcription of already-downloaded media will still proceed.\n"
        f"     Override with --min_hours_between_sessions 0"
    )


def _effective_session_cap(configured: int) -> int:
    """Apply ±20 % jitter to the configured session cap."""
    if configured <= 0:
        return 0
    lo = max(1, int(configured * 0.8))
    hi = int(configured * 1.2)
    return random.randint(lo, hi)


def _is_auth_error(msg: str) -> bool:
    m = (msg or "").lower()
    return any(
        s in m
        for s in (
            "login required",
            "checkpoint required",
            "challenge_required",
            "consent_required",
            "two-factor",
            "2fa",
        )
    )


def _is_rate_limit_error(msg: str) -> bool:
    m = (msg or "").lower()
    return any(s in m for s in ("http error 429", "too many requests", "please wait a few minutes"))


def _cookies_from_browser_value(browser: str) -> tuple[str] | None:
    b = (browser or "").strip().lower()
    if not b or b == "none":
        return None
    # yt-dlp expects ('firefox',) or ('chrome',) etc.
    return (b,)


def _apply_cookie_opts(ydl_opts: dict, cookies_file: str | Path | None, cookies_from_browser: str) -> None:
    """
    Wire cookie sources into yt-dlp options in place.

    The file option must be 'cookiefile'; yt-dlp silently ignores an unknown 'cookies'
    key, which downgrades every request to anonymous and breaks login-only content.
    """
    cf = _cookies_from_browser_value(cookies_from_browser)
    if cf is not None:
        ydl_opts["cookiesfrombrowser"] = cf
    if cookies_file and Path(cookies_file).exists():
        ydl_opts["cookiefile"] = str(Path(cookies_file))


def _export_cookies_to_netscape(cookies_sqlite: Path, out_file: Path) -> bool:
    """
    Export Instagram cookies from a Firefox cookies.sqlite to a Netscape cookies.txt
    that yt-dlp can read without the browser being open.
    Returns True if at least one cookie was exported.
    """
    if not cookies_sqlite.exists():
        return False
    try:
        con = sqlite3.connect(f"file:{cookies_sqlite}?mode=ro&immutable=1", uri=True, timeout=5)
        rows = con.execute(
            "SELECT host, path, isSecure, expiry, name, value "
            "FROM moz_cookies WHERE host LIKE '%instagram.com'"
        ).fetchall()
        con.close()
        if not rows:
            return False
        out_file.parent.mkdir(parents=True, exist_ok=True)
        with out_file.open("w", encoding="utf-8") as f:
            f.write("# Netscape HTTP Cookie File\n")
            for host, path, is_secure, expiry, name, value in rows:
                secure = "TRUE" if is_secure else "FALSE"
                include_subdomains = "TRUE" if host.startswith(".") else "FALSE"
                exp = str(int(expiry)) if expiry else "0"
                f.write(f"{host}\t{include_subdomains}\t{path}\t{secure}\t{exp}\t{name}\t{value}\n")
        return True
    except Exception as exc:
        logger.warning(f"[ig] Could not export cookies to Netscape format: {exc}")
        return False


def _prompt_enumeration_mode(posts_csv: Path, profile_url: str) -> str:
    """
    When posts.csv already exists from a previous run, ask the user what to do.
    Returns one of: 'continue', 'reindex', 'delete', 'abort'.
    Uses '--skip_enumeration' env var or non-interactive fallback when stdin is not a tty.
    """
    if not posts_csv.exists() or posts_csv.stat().st_size <= 0:
        return "reindex"
    try:
        df = pd.read_csv(posts_csv, dtype=str, keep_default_na=False)
    except Exception:
        return "reindex"
    total = len(df)
    done = (df.get("download_status", pd.Series(dtype=str)) == "downloaded").sum() if total else 0
    try:
        summary = _ig_compute_status_summary(profile_dir=posts_csv.parent, posts_df=df)
        print(_format_ig_status_summary(profile_url, summary), flush=True)
    except Exception:
        summary = None
    print(
        f"\n[ig] Previous run found for: {profile_url}\n"
        f"     {total} posts indexed, {done} already downloaded.\n"
        "  [1] Continue  — skip re-indexing, resume downloads (default)\n"
        "  [2] Re-index  — open browser again and refresh the post list, keep existing downloads\n"
        "  [3] Delete    — wipe ALL data for this profile and start from scratch\n"
        "  [4] Abort     — exit without doing anything\n",
        flush=True,
    )
    if not sys.stdin.isatty():
        print("[ig] Non-interactive mode — defaulting to 'continue'.", flush=True)
        return "continue"
    try:
        choice = input("Choice [1/2/3/4, default=1]: ").strip()
    except (EOFError, KeyboardInterrupt):
        return "abort"
    if choice == "2":
        return "reindex"
    if choice == "3":
        return "delete"
    if choice == "4":
        return "abort"
    return "continue"


def _parse_shortcode_from_url(url: str) -> str:
    u = (url or "").strip()
    if not u:
        return ""
    m = re.search(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)/", u)
    return (m.group(1) if m else "").strip()


def _load_csv_or_empty(path: Path, columns: list[str]) -> pd.DataFrame:
    path = Path(path)
    if path.exists() and path.stat().st_size > 0:
        try:
            df = pd.read_csv(path, dtype=str, keep_default_na=False)
        except Exception:
            df = pd.DataFrame(columns=columns)
    else:
        df = pd.DataFrame(columns=columns)
    for c in columns:
        if c not in df.columns:
            df[c] = ""
    for c in df.columns:
        df[c] = df[c].astype(str)
    return df


def _ig_done_ids_from_transcripts(transcripts_df: pd.DataFrame) -> set[str]:
    if transcripts_df.empty:
        return set()
    if not {"id", "status", "transcript"}.issubset(set(transcripts_df.columns)):
        return set()
    tx = transcripts_df.copy()
    tx["id"] = tx["id"].astype(str)
    tx["status"] = tx["status"].astype(str)
    tx["transcript"] = tx["transcript"].astype(str)
    done = tx[
        (tx["status"].isin({"whisperx_available", "whisperx_empty", "whisperx_no_audio"}))
        & (tx["transcript"].str.strip().ne("") | tx["status"].isin({"whisperx_empty", "whisperx_no_audio"}))
    ]["id"].astype(str)
    return set(done)


def _ig_compute_status_summary(*, profile_dir: Path, posts_df: pd.DataFrame | None = None) -> dict:
    """
    Human-friendly summary derived from posts.csv + transcripts.csv + filesystem existence.
    """
    profile_dir = Path(profile_dir)
    posts_csv = profile_dir / "posts.csv"
    transcripts_csv = profile_dir / "transcripts.csv"

    posts_df = posts_df if posts_df is not None else _load_csv_or_empty(posts_csv, _POSTS_COLUMNS)
    tx_df = _load_csv_or_empty(
        transcripts_csv,
        ["id", "url", "media_file", "whisper_json", "transcript", "status", "error", "updated_at_utc"],
    )

    total = int(len(posts_df))
    is_video = posts_df.get("is_video", pd.Series([""] * total)).astype(str).eq("1") if total else pd.Series([], dtype=bool)
    status = posts_df.get("download_status", pd.Series([""] * total)).astype(str) if total else pd.Series([], dtype=str)

    # Downloaded-as-recorded in posts.csv
    downloaded_mask = status.eq("downloaded") if total else pd.Series([], dtype=bool)
    pending_download_mask = status.isin(["discovered", "download_error", "auth_required", "rate_limited"]) if total else pd.Series([], dtype=bool)

    done_ids = _ig_done_ids_from_transcripts(tx_df)
    downloaded_video_ids = set(posts_df[is_video & downloaded_mask]["id"].astype(str)) if total and "id" in posts_df.columns else set()
    pending_video_download_ids = set(posts_df[is_video & pending_download_mask]["id"].astype(str)) if total and "id" in posts_df.columns else set()
    remaining_to_transcribe = len(downloaded_video_ids - done_ids)

    # Cross-reference transcript issues with posts.csv to separate retryable
    # from non-applicable (e.g. whisperx_missing_output for photo posts).
    tx_retryable_missing = 0
    tx_retryable_error = 0
    tx_non_video_stale = 0
    if not tx_df.empty and total and "id" in posts_df.columns:
        video_downloaded_set = downloaded_video_ids
        for _, trow in tx_df.iterrows():
            tid = str(trow.get("id", ""))
            tst = str(trow.get("status", ""))
            if tst == "whisperx_missing_output":
                if tid in video_downloaded_set:
                    tx_retryable_missing += 1
                else:
                    tx_non_video_stale += 1
            elif tst == "whisperx_error":
                if tid in video_downloaded_set:
                    tx_retryable_error += 1
                else:
                    tx_non_video_stale += 1

    return {
        "indexed_total": total,
        "indexed_video": int(is_video.sum()) if total else 0,
        "video_downloaded": int(len(downloaded_video_ids)),
        "video_pending_download": int(len(pending_video_download_ids)),
        "download_status_counts": status.value_counts(dropna=False).to_dict() if total else {},
        "transcript_status_counts": tx_df.get("status", pd.Series(dtype=str)).astype(str).value_counts(dropna=False).to_dict(),
        "tx_retryable_missing": tx_retryable_missing,
        "tx_retryable_error": tx_retryable_error,
        "tx_non_video_stale": tx_non_video_stale,
        "transcripts_done": len(done_ids),
        "remaining_to_transcribe": int(remaining_to_transcribe),
        "posts_csv": str(posts_csv),
        "transcripts_csv": str(transcripts_csv),
    }


def _format_ig_status_summary(profile_url: str, summary: dict) -> str:
    dc = summary.get("download_status_counts") or {}
    tc = summary.get("transcript_status_counts") or {}

    def g(d: dict, k: str) -> int:
        try:
            return int(d.get(k, 0) or 0)
        except Exception:
            return 0

    lines = [
        f"\n[ig] Status summary for: {profile_url}",
        f"     Indexed: {summary.get('indexed_total', 0)} (video: {summary.get('indexed_video', 0)})",
        f"     Video: downloaded={summary.get('video_downloaded', 0)} pending_download={summary.get('video_pending_download', 0)}",
        "     Downloads (posts.csv): "
        f"downloaded={g(dc,'downloaded')} "
        f"not_video={g(dc,'not_video_or_unavailable')} "
        f"auth_required={g(dc,'auth_required')} "
        f"rate_limited={g(dc,'rate_limited')} "
        f"errors={g(dc,'download_error')} "
        f"discovered={g(dc,'discovered')}",
        "     Transcripts (transcripts.csv): "
        f"ok={g(tc,'whisperx_available')} "
        f"empty(no speech)={g(tc,'whisperx_empty')} "
        f"no_audio={g(tc,'whisperx_no_audio')} "
        f"errors={summary.get('tx_retryable_error', 0)} "
        f"missing_output={summary.get('tx_retryable_missing', 0)}"
        + (f" stale(non-video)={summary.get('tx_non_video_stale', 0)}" if int(summary.get("tx_non_video_stale", 0) or 0) else ""),
        f"     Remaining (downloaded video but not transcribed): {summary.get('remaining_to_transcribe', 0)}",
    ]
    guidance = _ig_rerun_guidance(summary)
    if guidance:
        lines.append("")
        lines.extend(guidance)
    return "\n".join(lines) + "\n"


def _ig_rerun_guidance(summary: dict) -> list[str]:
    """Return actionable next-step lines based on summary counts, or empty list if all done."""
    dc = summary.get("download_status_counts") or {}
    tc = summary.get("transcript_status_counts") or {}

    def g(d: dict, k: str) -> int:
        try:
            return int(d.get(k, 0) or 0)
        except Exception:
            return 0

    hints: list[str] = []

    n_auth = g(dc, "auth_required")
    n_rate = g(dc, "rate_limited")
    n_derr = g(dc, "download_error")
    n_disc = g(dc, "discovered")
    n_tx_miss = int(summary.get("tx_retryable_missing", 0) or 0)
    n_tx_err = int(summary.get("tx_retryable_error", 0) or 0)
    remaining = int(summary.get("remaining_to_transcribe", 0) or 0)

    needs_download = n_disc + n_derr + n_auth + n_rate
    needs_transcribe = remaining + n_tx_miss + n_tx_err

    if needs_download == 0 and needs_transcribe == 0:
        return []

    hints.append("     What to do next:")

    if n_auth > 0:
        hints.append(
            f"     - {n_auth} posts blocked by Instagram login/rate-limit wall.\n"
            "       Fix: quit your browser, log into Instagram in it, quit it again,\n"
            "       then re-run with --cookies_from_browser <browser> (e.g. firefox).\n"
            "       If already using that flag, your session may have expired — log in again."
        )

    if n_rate > 0:
        hints.append(
            f"     - {n_rate} posts were rate-limited by Instagram.\n"
            "       Fix: wait 15-30 min, then re-run — they will be retried automatically."
        )

    if n_derr > 0:
        hints.append(
            f"     - {n_derr} downloads failed with errors. "
            "Re-run to retry them (transient failures often resolve)."
        )

    if n_disc > 0:
        hints.append(
            f"     - {n_disc} posts are indexed but not yet downloaded. "
            "Re-run to download them."
        )

    if remaining > 0:
        hints.append(
            f"     - {remaining} downloaded videos still need transcription. "
            "Re-run to transcribe them."
        )

    if n_tx_miss > 0:
        hints.append(
            f"     - {n_tx_miss} transcriptions produced no output (whisperx_missing_output). "
            "Re-run to retry."
        )

    if n_tx_err > 0:
        hints.append(
            f"     - {n_tx_err} transcriptions hit errors. "
            "Re-run to retry (may succeed on second attempt)."
        )

    if needs_download > 0 or needs_transcribe > 0:
        hints.append(
            "     To re-run, use the same command — "
            "already-completed items will be skipped automatically."
        )

    return hints


def _looks_like_ydlp_instagram_broken(msg: str) -> bool:
    m = (msg or "").lower()
    return ("marked as broken" in m) or ("unable to extract data" in m)


def _normalize_ig_url(u: str) -> str:
    u = (u or "").strip()
    if not u:
        return ""
    if u.startswith("http://") or u.startswith("https://"):
        return u
    u = u.lstrip("/")
    return f"https://www.instagram.com/{u}"


def enumerate_profile_posts(
    profile_url: str,
    *,
    out: IgPaths,
    max_items: int = 0,
    cookies_from_browser: str = "firefox",
    cookies_file: Path | None = None,
    min_expected_items_for_success: int = 0,
) -> Path:
    """
    Enumerate a profile into posts.csv (discovery stage).
    This keeps a record of items even if download/transcribe fails later.
    """
    class _YdlLogger:
        def __init__(self) -> None:
            self.warnings: list[str] = []
            self.errors: list[str] = []

        def debug(self, msg: str) -> None:
            return

        def warning(self, msg: str) -> None:
            self.warnings.append(str(msg))

        def error(self, msg: str) -> None:
            self.errors.append(str(msg))

    ylogger = _YdlLogger()

    ydl_opts: dict = {
        "quiet": True,
        "noprogress": True,
        "skip_download": True,
        "extract_flat": True,
        "ignoreerrors": True,
        "logger": ylogger,
    }
    _apply_cookie_opts(ydl_opts, cookies_file, cookies_from_browser)
    if max_items and int(max_items) > 0:
        ydl_opts["playlistend"] = int(max_items)

    profile_url = (profile_url or "").strip()
    if profile_url and not profile_url.endswith("/"):
        # Instagram is picky; canonicalize to trailing slash.
        profile_url = profile_url + "/"

    logger.info(f"[ig] Enumerating profile posts: {profile_url}")
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(profile_url, download=False)
    except Exception as e:
        msg = str(e)
        raise SystemExit(
            "[ig] Failed to enumerate profile posts with yt-dlp.\n"
            "This often happens when Instagram changes their site or requires a checkpoint.\n"
            "- Make sure you're logged into Instagram in Firefox.\n"
            "- Try updating yt-dlp: `./venv/bin/python -m pip install -U yt-dlp`\n"
            f"Details: {e}"
        ) from e

    combined = "\n".join((ylogger.warnings or []) + (ylogger.errors or []))
    if _looks_like_ydlp_instagram_broken(combined):
        raise SystemExit(
            "[ig] yt-dlp reports Instagram extraction is broken for this profile right now.\n"
            "Next steps:\n"
            "- Update yt-dlp: `./venv/bin/python -m pip install -U yt-dlp`\n"
            "- Ensure you are logged into Instagram in Firefox (cookies are required).\n"
            "- If it still fails, wait for a yt-dlp fix or use an alternate enumerator.\n"
            "Raw yt-dlp messages:\n"
            + combined.strip()
        )

    entries = []
    if isinstance(info, dict):
        entries = info.get("entries") or []
    recs: list[dict] = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        pid = str(e.get("id") or "").strip()
        url = _normalize_ig_url(str(e.get("webpage_url") or e.get("url") or "").strip())
        title = str(e.get("title") or "").strip()
        ts = e.get("timestamp")
        recs.append(
            {
                "id": pid,
                "url": url,
                "title": title,
                "timestamp": ts if ts is not None else "",
                "download_status": "discovered",
                "download_error": "",
                "media_file": "",
                "ext": "",
                "is_video": "",
                "info_json": "",
            }
        )
    df = pd.DataFrame(recs, columns=_POSTS_COLUMNS)
    if not df.empty:
        df = df[df["url"].astype(str).str.strip().ne("")].copy()
        df = df.drop_duplicates(subset=["id", "url"], keep="last")
    else:
        # Keep headers so downstream never crashes with EmptyDataError.
        df = pd.DataFrame(columns=_POSTS_COLUMNS)

    # Heuristic guard against false "success" returning only a small subset.
    if min_expected_items_for_success and len(df) < int(min_expected_items_for_success):
        logger.warning(
            f"[ig] yt-dlp enumeration returned {len(df)} items (<{int(min_expected_items_for_success)}). "
            "This may be incomplete due to infinite scroll/extractor limitations."
        )
    return write_csv_with_backup(df, out.posts_csv)


def download_posts_from_csv(
    *,
    out: IgPaths,
    posts_csv: Path,
    max_items: int = 0,
    cookies_from_browser: str = "firefox",
    cookies_file: Path | None = None,
    sleep_requests_seconds: float = 2.0,
    retries: int = 3,
    delay_range: tuple[float, float] = (4.0, 12.0),
    max_downloads_per_session: int = 0,
) -> DownloadOutcome:
    """
    Download media per-post and record status/error back into posts.csv.

    Anti-detection measures:
    - Randomized delay between each post (delay_range).
    - Progressive slowdown: delay grows ~50 % after every 20 posts.
    - Per-session download cap (max_downloads_per_session, 0 = unlimited).
    """
    try:
        df = pd.read_csv(posts_csv, dtype=str, keep_default_na=False)
    except pd.errors.EmptyDataError:
        df = pd.DataFrame(columns=_POSTS_COLUMNS)
    if df.empty:
        logger.warning("[ig] posts.csv empty; nothing to download.")
        return DownloadOutcome(posts_csv=posts_csv)
    if max_items and int(max_items) > 0:
        df = df.head(int(max_items)).copy()

    for col in [
        "id",
        "url",
        "title",
        "timestamp",
        "download_status",
        "download_error",
        "media_file",
        "ext",
        "is_video",
        "info_json",
    ]:
        if col not in df.columns:
            df[col] = ""
    for col in df.columns:
        df[col] = df[col].astype(str)

    ydl_opts: dict = {
        "quiet": True,
        "noprogress": True,
        "retries": 1,
        "extractor_retries": 0,
        "fragment_retries": max(0, int(retries)),
        "sleep_interval_requests": float(max(0.0, sleep_requests_seconds)),
        "sleep_interval": float(max(0.0, sleep_requests_seconds)),
        "overwrites": False,
        "download_archive": str(out.download_archive),
        "format": "bv*+ba/b",
        "outtmpl": {"default": str(out.media_dir / "%(id)s.%(ext)s")},
        "paths": {"infojson": str(out.info_dir)},
        "writeinfojson": True,
        "ignoreerrors": False,
        "noplaylist": True,
    }
    _apply_cookie_opts(ydl_opts, cookies_file, cookies_from_browser)

    out.media_dir.mkdir(parents=True, exist_ok=True)
    out.info_dir.mkdir(parents=True, exist_ok=True)

    blocked_reason: str | None = None
    blocked_at: float | None = None
    processed = 0
    downloaded_this_session = 0
    delay_lo, delay_hi = max(1.0, delay_range[0]), max(1.0, delay_range[1])
    if delay_lo > delay_hi:
        delay_lo, delay_hi = delay_hi, delay_lo
    session_cap = _effective_session_cap(max_downloads_per_session)

    # Shuffle pending rows to avoid sequential access patterns.
    pending_indices = [
        i for i, row in df.iterrows()
        if str(row.get("url") or "").strip()
        and str(row.get("download_status") or "") not in ("downloaded", "not_video_or_unavailable")
    ]
    random.shuffle(pending_indices)
    # Re-insert already-done rows in original order, pending in shuffled order.
    done_indices = [i for i in df.index if i not in set(pending_indices)]
    ordered_indices = done_indices + pending_indices

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        for i in ordered_indices:
            row = df.loc[i]
            url = str(row.get("url") or "").strip()
            if not url:
                continue
            status = str(row.get("download_status") or "")
            if status == "downloaded":
                continue
            if status == "not_video_or_unavailable":
                continue
            if session_cap and downloaded_this_session >= session_cap:
                logger.info(
                    f"[ig] Reached session download limit ({session_cap}). "
                    "Re-run later to continue downloading remaining posts."
                )
                break

            # Randomized inter-post delay with progressive slowdown.
            # After every 20 actual downloads, the delay window grows ~50 %.
            if downloaded_this_session > 0:
                tier = downloaded_this_session // 20
                scale = 1.0 + 0.5 * tier
                lo = delay_lo * scale
                hi = delay_hi * scale
                sleep_sec = random.uniform(lo, hi)
                logger.debug(f"[ig] Throttle: sleeping {sleep_sec:.1f}s before next download")
                time.sleep(sleep_sec)

            try:
                info = ydl.extract_info(url, download=False)
                if not isinstance(info, dict):
                    raise RuntimeError("yt-dlp returned non-dict info")
                if info.get("duration") is None:
                    df.at[i, "download_status"] = "not_video_or_unavailable"
                    df.at[i, "download_error"] = "duration missing (likely non-video or unavailable)"
                    processed += 1
                    continue

                ydl.download([url])
                vid = str(info.get("id") or row.get("id") or "").strip()
                ext = str(info.get("ext") or "").strip().lower()
                media_file = ""
                if vid and ext:
                    media_file = str(out.media_dir / f"{vid}.{ext}")
                df.at[i, "id"] = vid or df.at[i, "id"]
                df.at[i, "ext"] = ext
                df.at[i, "media_file"] = media_file
                df.at[i, "is_video"] = "1"
                df.at[i, "download_status"] = "downloaded"
                df.at[i, "download_error"] = ""
                processed += 1
                downloaded_this_session += 1
            except Exception as e:
                msg = str(e)
                if "no video formats" in msg.lower():
                    df.at[i, "download_status"] = "not_video_or_unavailable"
                    df.at[i, "download_error"] = "no video formats (photo post)"
                    processed += 1
                    continue
                if _is_auth_error(msg):
                    df.at[i, "download_status"] = "auth_required"
                    df.at[i, "download_error"] = msg[:2000]
                    _write_csv_no_backup(df, posts_csv)
                    blocked_reason = "auth_required"
                    blocked_at = time.monotonic()
                    logger.warning(
                        "[ig] Instagram auth/checkpoint — stopping downloads; "
                        "will retry after cooldown during transcription.\n"
                        f"Last URL: {url}\nDetails: {e}"
                    )
                    break
                if _is_rate_limit_error(msg):
                    df.at[i, "download_status"] = "rate_limited"
                    df.at[i, "download_error"] = msg[:2000]
                    _write_csv_no_backup(df, posts_csv)
                    blocked_reason = "rate_limited"
                    blocked_at = time.monotonic()
                    logger.warning(
                        "[ig] Rate limited by Instagram — stopping downloads; "
                        "will retry after cooldown during transcription.\n"
                        f"Last URL: {url}\nDetails: {e}"
                    )
                    break
                df.at[i, "download_status"] = "download_error"
                df.at[i, "download_error"] = msg[:2000]
                processed += 1

            # periodic checkpoint without backups
            if processed and processed % 10 == 0:
                _write_csv_no_backup(df, posts_csv)

    # final write with backup
    write_csv_with_backup(df, posts_csv)
    if downloaded_this_session > 0:
        _write_cooldown(out.profile_dir)
    return DownloadOutcome(posts_csv=posts_csv, blocked_reason=blocked_reason, blocked_at=blocked_at)


def download_profile_media(
    profile_url: str,
    *,
    out: IgPaths,
    max_items: int = 0,
    cookies_from_browser: str = "firefox",
    cookies_file: Path | None = None,
    sleep_requests_seconds: float = 6.0,
    retries: int = 3,
) -> None:
    """
    Download media for a profile via yt-dlp (playlist download).

    Robustness features:
    - download_archive: prevents re-downloading already fetched items
    - writeinfojson: captures metadata for later indexing
    - ignoreerrors: continues past non-video posts / transient failures
    """
    out.media_dir.mkdir(parents=True, exist_ok=True)
    out.info_dir.mkdir(parents=True, exist_ok=True)

    ydl_opts: dict = {
        "quiet": True,
        "noprogress": True,
        "retries": max(0, int(retries)),
        "extractor_retries": max(0, int(retries)),
        "fragment_retries": max(0, int(retries)),
        "sleep_interval_requests": float(max(0.0, sleep_requests_seconds)),
        "ignoreerrors": True,
        "overwrites": False,
        "download_archive": str(out.download_archive),
        # Prefer a video+audio format when available (reels/posts).
        "format": "bv*+ba/b",
        "outtmpl": {
            "default": str(out.media_dir / "%(id)s.%(ext)s"),
        },
        "paths": {
            "infojson": str(out.info_dir),
        },
        "writeinfojson": True,
    }

    _apply_cookie_opts(ydl_opts, cookies_file, cookies_from_browser)

    if max_items and int(max_items) > 0:
        ydl_opts["playlistend"] = int(max_items)

    logger.info(f"[ig] Downloading profile media: {profile_url}")
    logger.info(f"[ig] Media dir: {out.media_dir}")
    logger.info(f"[ig] Info dir: {out.info_dir}")

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([profile_url])
    except Exception as e:
        msg = str(e)
        if _is_auth_error(msg):
            raise SystemExit(
                "[ig] Instagram authentication required or session checkpoint.\n"
                "Log into Instagram in your browser (or refresh cookies), then rerun.\n"
                f"Details: {e}"
            ) from e
        if _is_rate_limit_error(msg):
            raise SystemExit(
                "[ig] Rate limited by Instagram. Wait and rerun (resume will continue).\n"
                f"Details: {e}"
            ) from e
        raise


def _load_info_jsons(*dirs: Path) -> list[dict]:
    """
    Load yt-dlp *.info.json objects from one or more directories.

    Notes:
    - Current pipeline writes infojsons to `out.info_dir`
    - Older runs (or manual downloads) may have `*.info.json` sitting next to media in `out.media_dir`
    """
    seen: set[Path] = set()
    rows: list[dict] = []
    for d in [Path(p) for p in dirs if p]:
        try:
            if not d.exists() or not d.is_dir():
                continue
        except OSError:
            continue
        for p in sorted(d.glob("*.info.json")):
            if p in seen:
                continue
            seen.add(p)
            try:
                obj = json.loads(p.read_text("utf-8", errors="ignore") or "{}")
                if isinstance(obj, dict):
                    obj["_info_path"] = str(p)
                    rows.append(obj)
            except Exception:
                continue
    return rows


def build_posts_csv(*, out: IgPaths) -> Path:
    """
    Build/refresh posts.csv from yt-dlp *.info.json files.
    """
    infos = _load_info_jsons(out.info_dir, out.media_dir)
    recs: list[dict] = []
    for obj in infos:
        vid = str(obj.get("id") or "").strip()
        if not vid:
            continue
        url = str(obj.get("webpage_url") or obj.get("original_url") or "").strip()
        title = str(obj.get("title") or "").strip()
        timestamp = obj.get("timestamp")
        ext = str(obj.get("ext") or "").strip().lower()
        filename = str(obj.get("_filename") or "").strip()
        if not filename:
            # Derive from our output template if yt-dlp didn't store it.
            if ext:
                filename = str(out.media_dir / f"{vid}.{ext}")
        suffix = f".{ext}" if ext else ""
        is_video = bool(suffix and suffix in _VIDEO_EXTS)
        media_path = Path(filename) if filename else Path()
        media_ok = False
        try:
            media_ok = bool(media_path and media_path.exists() and media_path.is_file() and media_path.stat().st_size > 0)
        except OSError:
            media_ok = False

        if not suffix:
            download_status = "download_error"
            download_error = "missing ext in infojson"
        elif not is_video:
            download_status = "not_video_or_unavailable"
            download_error = "non-video (photo post)"
        elif media_ok:
            download_status = "downloaded"
            download_error = ""
        else:
            download_status = "download_error"
            download_error = "media file missing on disk"
        recs.append(
            {
                "id": vid,
                "url": url,
                "title": title,
                "timestamp": timestamp if timestamp is not None else "",
                "download_status": download_status,
                "download_error": download_error,
                "ext": ext,
                "media_file": filename,
                "is_video": "1" if is_video else "0",
                "info_json": str(obj.get("_info_path") or ""),
            }
        )

    df = pd.DataFrame(recs, columns=_POSTS_COLUMNS)
    if not df.empty:
        df = df.drop_duplicates(subset=["id"], keep="last")
        df = df.sort_values(by=["timestamp", "id"], ascending=[False, True], kind="stable")
    return write_csv_with_backup(df, out.posts_csv)


def reconcile_posts_csv_with_disk(*, out: IgPaths, posts_csv: Path | None = None) -> Path:
    """
    Reconcile posts.csv with what's actually present on disk.

    This is critical for "resume with minimal interaction" because:
    - users may have legacy downloads (media/*.mp4 + media/*.info.json) not reflected in current posts.csv
    - a short test run (e.g. --max_posts 25) can leave posts.csv too small to describe the library
    - yt-dlp download_archive can skip downloads without rewriting per-row status
    """
    posts_csv = Path(posts_csv) if posts_csv else out.posts_csv
    df = _load_csv_or_empty(posts_csv, _POSTS_COLUMNS)
    if df.empty:
        return posts_csv

    # Build an in-memory index of existing media files by shortcode/id.
    media_by_id: dict[str, Path] = {}
    for p in out.media_dir.glob("*.*"):
        try:
            if not p.is_file() or p.stat().st_size <= 0:
                continue
        except OSError:
            continue
        sid = p.stem
        if not sid:
            continue
        prev = media_by_id.get(sid)
        if prev is None:
            media_by_id[sid] = p
        else:
            try:
                if p.stat().st_size > prev.stat().st_size:
                    media_by_id[sid] = p
            except OSError:
                continue

    for i, row in df.iterrows():
        pid = str(row.get("id") or "").strip()
        url = str(row.get("url") or "").strip()
        if not pid and url:
            pid = _parse_shortcode_from_url(url)
            if pid:
                df.at[i, "id"] = pid

        media_str = str(row.get("media_file") or "").strip()
        media_path = None
        if media_str and media_str != ".":
            try:
                media_path = Path(media_str)
            except Exception:
                media_path = None

        # Prefer an on-disk media file if present.
        picked = None
        if pid and pid in media_by_id:
            picked = media_by_id[pid]
        elif media_path is not None:
            try:
                if media_path.exists() and media_path.is_file() and media_path.stat().st_size > 0:
                    picked = media_path
            except OSError:
                picked = None

        if picked is not None:
            suf = picked.suffix.lower()
            ext = suf.lstrip(".")
            is_video = bool(suf and suf in _VIDEO_EXTS)
            df.at[i, "media_file"] = str(picked)
            df.at[i, "ext"] = ext
            df.at[i, "is_video"] = "1" if is_video else "0"
            if is_video:
                df.at[i, "download_status"] = "downloaded"
                df.at[i, "download_error"] = ""
            else:
                df.at[i, "download_status"] = "not_video_or_unavailable"
                if not str(df.at[i, "download_error"] or "").strip():
                    df.at[i, "download_error"] = "non-video (photo post)"
            continue

        # If we can infer non-video by ext, reflect that even if no media file.
        ext = str(row.get("ext") or "").strip().lower()
        if ext and f".{ext}" not in _VIDEO_EXTS:
            df.at[i, "is_video"] = "0"
            if not str(row.get("download_status") or "").strip():
                df.at[i, "download_status"] = "not_video_or_unavailable"
            if str(df.at[i, "download_status"] or "") == "not_video_or_unavailable" and not str(df.at[i, "download_error"] or "").strip():
                df.at[i, "download_error"] = "non-video (photo post)"
        else:
            if not str(row.get("download_status") or "").strip():
                df.at[i, "download_status"] = "discovered"

    return write_csv_with_backup(df, posts_csv)


def _load_or_init_transcripts_csv(path: Path) -> pd.DataFrame:
    if path.exists() and path.stat().st_size > 0:
        df = pd.read_csv(path, dtype=str, keep_default_na=False)
    else:
        df = pd.DataFrame(
            columns=[
                "id",
                "url",
                "media_file",
                "whisper_json",
                "transcript",
                "status",
                "error",
                "updated_at_utc",
            ]
        )
    for col in ["id", "url", "media_file", "whisper_json", "transcript", "status", "error", "updated_at_utc"]:
        if col not in df.columns:
            df[col] = ""
    for col in df.columns:
        df[col] = df[col].astype(str)
    return df


def _update_transcripts_row(
    *,
    out: IgPaths,
    post_id: str,
    url: str,
    media_file: str,
    whisper_json: str,
    status: str,
    transcript: str = "",
    error: str = "",
) -> None:
    df = _load_or_init_transcripts_csv(out.transcripts_csv)
    idx = df.set_index("id", drop=False)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    post_id = str(post_id)
    if post_id in idx.index:
        idx.at[post_id, "url"] = idx.at[post_id, "url"] or url
        idx.at[post_id, "media_file"] = idx.at[post_id, "media_file"] or media_file
        if whisper_json:
            idx.at[post_id, "whisper_json"] = whisper_json
        idx.at[post_id, "status"] = status
        if transcript.strip():
            idx.at[post_id, "transcript"] = transcript
        if error:
            idx.at[post_id, "error"] = error[:4000]
        idx.at[post_id, "updated_at_utc"] = now
    else:
        idx.loc[post_id] = {
            "id": post_id,
            "url": url,
            "media_file": media_file,
            "whisper_json": whisper_json,
            "transcript": transcript,
            "status": status,
            "error": error[:4000] if error else "",
            "updated_at_utc": now,
        }
    write_csv_with_backup(idx.reset_index(drop=True), out.transcripts_csv)


def _read_whisper_text(whisper_json: Path) -> str:
    try:
        obj = json.loads(whisper_json.read_text("utf-8", errors="ignore") or "{}")
        if not isinstance(obj, dict):
            return ""
        text = str(obj.get("text") or "").strip()
        return text
    except Exception:
        return ""


def _run_whisperx_subprocess(
    media_file: Path,
    *,
    out_dir: Path,
    model: str,
    device: str,
    compute_type: str,
    languages_hint: str | None,
    timeout_seconds: int,
) -> None:
    cmd: list[str] = [
        sys.executable,
        "-m",
        "src.pipeline.whisper_transcribe",
        "--input_files",
        str(media_file),
        "--output_dir",
        str(out_dir),
        "--whisper_model",
        str(model),
        "--whisper_device",
        str(device),
        "--whisper_compute_type",
        str(compute_type),
        "--skip_if_exists",
    ]
    if languages_hint:
        cmd.extend(["--languages_hint", languages_hint])

    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")

    result = subprocess.run(
        cmd, env=env, timeout=max(1, int(timeout_seconds)),
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        raise RuntimeError(
            f"WhisperX subprocess exited with code {result.returncode}"
            + (f": {detail[-2000:]}" if detail else "")
        )


def _transcribe_single_post(
    *,
    out: IgPaths,
    post_id: str,
    url: str,
    media_file: Path,
    whisper_model: str,
    whisper_device: str,
    whisper_compute_type: str,
    whisper_watchdog_seconds: int,
    languages_hint: str | None,
) -> str:
    """Transcribe a single post. Returns the final status string."""
    if not media_file.exists() or media_file.stat().st_size <= 0:
        matches = sorted(out.media_dir.glob(f"{post_id}.*"))
        media_file = next((p for p in matches if p.is_file() and p.stat().st_size > 0), media_file)

    if not media_file.exists() or media_file.stat().st_size <= 0:
        _update_transcripts_row(
            out=out, post_id=post_id, url=url,
            media_file=str(media_file), whisper_json="",
            status="media_missing", error="media file missing after download",
        )
        return "media_missing"

    whisper_json = out.whisper_dir / f"{post_id}.json"
    _update_transcripts_row(
        out=out, post_id=post_id, url=url,
        media_file=str(media_file), whisper_json=str(whisper_json),
        status="whisperx_in_progress",
    )

    try:
        _run_whisperx_subprocess(
            media_file,
            out_dir=out.whisper_dir,
            model=whisper_model,
            device=whisper_device,
            compute_type=whisper_compute_type,
            languages_hint=languages_hint,
            timeout_seconds=int(whisper_watchdog_seconds),
        )
    except subprocess.TimeoutExpired:
        _update_transcripts_row(
            out=out, post_id=post_id, url=url,
            media_file=str(media_file), whisper_json=str(whisper_json),
            status="whisperx_timeout",
            error=f"watchdog timeout after {whisper_watchdog_seconds}s",
        )
        return "whisperx_timeout"
    except Exception as e:
        err_msg = str(e)
        if "does not contain any stream" in err_msg or "no audio" in err_msg.lower():
            _update_transcripts_row(
                out=out, post_id=post_id, url=url,
                media_file=str(media_file), whisper_json=str(whisper_json),
                status="whisperx_no_audio", error="media file has no audio stream",
            )
            return "whisperx_no_audio"
        _update_transcripts_row(
            out=out, post_id=post_id, url=url,
            media_file=str(media_file), whisper_json=str(whisper_json),
            status="whisperx_error", error=err_msg,
        )
        return "whisperx_error"

    if whisper_json.exists() and whisper_json.stat().st_size > 0:
        text = _read_whisper_text(whisper_json)
        if text.strip():
            _update_transcripts_row(
                out=out, post_id=post_id, url=url,
                media_file=str(media_file), whisper_json=str(whisper_json),
                status="whisperx_available", transcript=text.strip(),
            )
            return "whisperx_available"
        _update_transcripts_row(
            out=out, post_id=post_id, url=url,
            media_file=str(media_file), whisper_json=str(whisper_json),
            status="whisperx_empty", error="whisper json produced but text was empty",
        )
        return "whisperx_empty"

    _update_transcripts_row(
        out=out, post_id=post_id, url=url,
        media_file=str(media_file), whisper_json=str(whisper_json),
        status="whisperx_missing_output", error="whisper json was not created",
    )
    return "whisperx_missing_output"


def transcribe_downloaded_media(
    *,
    profile_url: str,
    out: IgPaths,
    posts_csv: Path,
    whisper_model: str,
    whisper_device: str,
    whisper_compute_type: str,
    whisper_watchdog_seconds: int,
    languages_hint: str | None,
    max_items: int = 0,
    after_each_callback: object | None = None,
) -> None:
    df_posts = pd.read_csv(posts_csv, dtype=str, keep_default_na=False)
    if df_posts.empty:
        logger.warning("[ig] posts.csv is empty; nothing to transcribe.")
        return
    if max_items and int(max_items) > 0:
        df_posts = df_posts.head(int(max_items)).copy()

    tx = _load_or_init_transcripts_csv(out.transcripts_csv)
    _TERMINAL_STATUSES = {"whisperx_available", "whisperx_empty", "whisperx_no_audio"}
    done = set(
        tx[
            (tx["status"].isin(_TERMINAL_STATUSES))
            & (
                tx["transcript"].astype(str).str.strip().ne("")
                | tx["status"].isin({"whisperx_empty", "whisperx_no_audio"})
            )
        ]["id"].astype(str)
    )

    todo = df_posts[df_posts.get("is_video", "").astype(str) == "1"].copy() if "is_video" in df_posts.columns else df_posts.copy()
    if "download_status" in todo.columns:
        todo = todo[todo["download_status"].astype(str).eq("downloaded")].copy()
    todo = todo[~todo["id"].astype(str).isin(done)].copy()
    logger.info(f"[ig] Transcribing media: remaining={len(todo)}/{len(df_posts)}")

    for _, row in todo.iterrows():
        post_id = str(row.get("id", "")).strip()
        url = str(row.get("url", "")).strip()
        media_file = Path(str(row.get("media_file", "")).strip())

        _transcribe_single_post(
            out=out, post_id=post_id, url=url, media_file=media_file,
            whisper_model=whisper_model, whisper_device=whisper_device,
            whisper_compute_type=whisper_compute_type,
            whisper_watchdog_seconds=whisper_watchdog_seconds,
            languages_hint=languages_hint,
        )

        if callable(after_each_callback):
            after_each_callback()


def _interleaved_download_transcribe(
    *,
    out: IgPaths,
    posts_csv: Path,
    max_items: int = 0,
    cookies_from_browser: str = "firefox",
    cookies_file: Path | None = None,
    delay_range: tuple[float, float] = (4.0, 12.0),
    max_downloads_per_session: int = 50,
    whisper_model: str = "small",
    whisper_device: str = "cpu",
    whisper_compute_type: str = "int8",
    whisper_watchdog_seconds: int = 7200,
    languages_hint: str | None = None,
) -> DownloadOutcome:
    """
    Per-post cycle: download → transcribe → enforce min throttle.

    Transcription time naturally spaces out Instagram requests.  If the cycle
    (download + transcribe) is faster than the computed throttle delay, the
    remaining time is spent sleeping — same progressive jitter as the
    download-only path.
    """
    try:
        df = pd.read_csv(posts_csv, dtype=str, keep_default_na=False)
    except pd.errors.EmptyDataError:
        df = pd.DataFrame(columns=_POSTS_COLUMNS)
    if df.empty:
        logger.warning("[ig] posts.csv empty; nothing to process.")
        return DownloadOutcome(posts_csv=posts_csv)
    if max_items and int(max_items) > 0:
        df = df.head(int(max_items)).copy()

    for col in ["id", "url", "title", "timestamp", "download_status",
                "download_error", "media_file", "ext", "is_video", "info_json"]:
        if col not in df.columns:
            df[col] = ""
    for col in df.columns:
        df[col] = df[col].astype(str)

    # Build set of already-transcribed post IDs.
    tx = _load_or_init_transcripts_csv(out.transcripts_csv)
    _TERMINAL = {"whisperx_available", "whisperx_empty", "whisperx_no_audio"}
    done_ids = set(
        tx[
            (tx["status"].isin(_TERMINAL))
            & (tx["transcript"].astype(str).str.strip().ne("") | tx["status"].isin({"whisperx_empty", "whisperx_no_audio"}))
        ]["id"].astype(str)
    )

    # ------------------------------------------------------------------
    # Phase 1: transcribe backlog (already downloaded, not yet transcribed).
    # No Instagram requests needed — no throttle.
    # ------------------------------------------------------------------
    backlog = df[
        (df["download_status"].eq("downloaded"))
        & (df.get("is_video", "").astype(str).eq("1"))
        & (~df["id"].astype(str).isin(done_ids))
    ]
    if not backlog.empty:
        logger.info(f"[ig] Phase 1: transcribing {len(backlog)} already-downloaded videos...")
        for _, row in backlog.iterrows():
            pid = str(row.get("id", "")).strip()
            _transcribe_single_post(
                out=out, post_id=pid,
                url=str(row.get("url", "")).strip(),
                media_file=Path(str(row.get("media_file", "")).strip()),
                whisper_model=whisper_model, whisper_device=whisper_device,
                whisper_compute_type=whisper_compute_type,
                whisper_watchdog_seconds=whisper_watchdog_seconds,
                languages_hint=languages_hint,
            )
            done_ids.add(pid)

    # ------------------------------------------------------------------
    # Phase 2: interleaved download + transcribe for pending posts.
    # ------------------------------------------------------------------
    pending = df[
        df["download_status"].isin({"discovered", "download_error", "auth_required", "rate_limited"})
    ]
    if pending.empty:
        logger.info("[ig] No pending downloads.")
        return DownloadOutcome(posts_csv=posts_csv)

    logger.info(f"[ig] Phase 2: interleaved download+transcribe for {len(pending)} pending posts...")

    sleep_requests_seconds = 2.0
    ydl_opts: dict = {
        "quiet": True,
        "noprogress": True,
        "retries": 1,
        "extractor_retries": 0,
        "fragment_retries": 3,
        "sleep_interval_requests": sleep_requests_seconds,
        "sleep_interval": sleep_requests_seconds,
        "overwrites": False,
        "download_archive": str(out.download_archive),
        "format": "bv*+ba/b",
        "outtmpl": {"default": str(out.media_dir / "%(id)s.%(ext)s")},
        "paths": {"infojson": str(out.info_dir)},
        "writeinfojson": True,
        "ignoreerrors": False,
        "noplaylist": True,
    }
    _apply_cookie_opts(ydl_opts, cookies_file, cookies_from_browser)

    out.media_dir.mkdir(parents=True, exist_ok=True)
    out.info_dir.mkdir(parents=True, exist_ok=True)

    delay_lo, delay_hi = max(1.0, delay_range[0]), max(1.0, delay_range[1])
    if delay_lo > delay_hi:
        delay_lo, delay_hi = delay_hi, delay_lo
    session_cap = _effective_session_cap(max_downloads_per_session)

    blocked_reason: str | None = None
    blocked_at: float | None = None
    downloaded_this_session = 0
    processed = 0

    # Shuffle pending rows to avoid sequential access patterns.
    pending_indices = [
        i for i, row in df.iterrows()
        if str(row.get("url") or "").strip()
        and str(row.get("download_status") or "") not in ("downloaded", "not_video_or_unavailable")
    ]
    random.shuffle(pending_indices)
    done_indices = [i for i in df.index if i not in set(pending_indices)]
    ordered_indices = done_indices + pending_indices

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        for i in ordered_indices:
            row = df.loc[i]
            url = str(row.get("url") or "").strip()
            if not url:
                continue
            status = str(row.get("download_status") or "")
            if status in ("downloaded", "not_video_or_unavailable"):
                continue
            if session_cap and downloaded_this_session >= session_cap:
                logger.info(
                    f"[ig] Reached session download limit ({session_cap}). "
                    "Re-run later to continue."
                )
                break

            cycle_start = time.monotonic()

            # --- Download ---
            try:
                info = ydl.extract_info(url, download=False)
                if not isinstance(info, dict):
                    raise RuntimeError("yt-dlp returned non-dict info")
                if info.get("duration") is None:
                    df.at[i, "download_status"] = "not_video_or_unavailable"
                    df.at[i, "download_error"] = "duration missing (likely non-video or unavailable)"
                    processed += 1
                    continue

                ydl.download([url])
                vid = str(info.get("id") or row.get("id") or "").strip()
                ext = str(info.get("ext") or "").strip().lower()
                media_file_str = ""
                if vid and ext:
                    media_file_str = str(out.media_dir / f"{vid}.{ext}")
                df.at[i, "id"] = vid or df.at[i, "id"]
                df.at[i, "ext"] = ext
                df.at[i, "media_file"] = media_file_str
                df.at[i, "is_video"] = "1"
                df.at[i, "download_status"] = "downloaded"
                df.at[i, "download_error"] = ""
                processed += 1
                downloaded_this_session += 1

                # --- Transcribe immediately ---
                post_id = vid or str(row.get("id", "")).strip()
                if post_id and post_id not in done_ids and media_file_str:
                    tx_status = _transcribe_single_post(
                        out=out, post_id=post_id,
                        url=url, media_file=Path(media_file_str),
                        whisper_model=whisper_model, whisper_device=whisper_device,
                        whisper_compute_type=whisper_compute_type,
                        whisper_watchdog_seconds=whisper_watchdog_seconds,
                        languages_hint=languages_hint,
                    )
                    done_ids.add(post_id)
                    logger.info(f"[ig] {post_id}: download+transcribe done ({tx_status})")

            except Exception as e:
                msg = str(e)
                if "no video formats" in msg.lower():
                    df.at[i, "download_status"] = "not_video_or_unavailable"
                    df.at[i, "download_error"] = "no video formats (photo post)"
                    processed += 1
                    continue
                if _is_auth_error(msg):
                    df.at[i, "download_status"] = "auth_required"
                    df.at[i, "download_error"] = msg[:2000]
                    _write_csv_no_backup(df, posts_csv)
                    blocked_reason = "auth_required"
                    blocked_at = time.monotonic()
                    logger.warning(
                        "[ig] Instagram auth/checkpoint — stopping downloads.\n"
                        f"Last URL: {url}\nDetails: {e}"
                    )
                    break
                if _is_rate_limit_error(msg):
                    df.at[i, "download_status"] = "rate_limited"
                    df.at[i, "download_error"] = msg[:2000]
                    _write_csv_no_backup(df, posts_csv)
                    blocked_reason = "rate_limited"
                    blocked_at = time.monotonic()
                    logger.warning(
                        "[ig] Rate limited by Instagram — stopping downloads.\n"
                        f"Last URL: {url}\nDetails: {e}"
                    )
                    break
                df.at[i, "download_status"] = "download_error"
                df.at[i, "download_error"] = msg[:2000]
                processed += 1

            # --- Enforce minimum throttle ---
            cycle_elapsed = time.monotonic() - cycle_start
            tier = downloaded_this_session // 20
            scale = 1.0 + 0.5 * tier
            required = random.uniform(delay_lo * scale, delay_hi * scale)
            remaining_wait = required - cycle_elapsed
            if remaining_wait > 0:
                logger.debug(f"[ig] Throttle top-up: {remaining_wait:.1f}s (cycle took {cycle_elapsed:.1f}s)")
                time.sleep(remaining_wait)

            if processed and processed % 10 == 0:
                _write_csv_no_backup(df, posts_csv)

    write_csv_with_backup(df, posts_csv)
    if downloaded_this_session > 0:
        _write_cooldown(out.profile_dir)
    return DownloadOutcome(posts_csv=posts_csv, blocked_reason=blocked_reason, blocked_at=blocked_at)


def run_ig_pipeline(
    profile_url: str,
    *,
    data_root: Path | None = None,
    max_posts: int = 0,
    cookies_from_browser: str = "firefox",
    cookies_file: Path | None = None,
    enumerator: str = "auto",
    prefer_browser_collector: bool = True,
    collector_browser: str = "firefox",
    collector_user_data_dir: Path | None = None,
    collector_profile: str | None = None,
    collector_max_scrolls: int = 0,
    collector_stable_scrolls_to_stop: int = 10,
    collector_scroll_wait_seconds: float = 2.0,
    collector_max_runtime_seconds: int = 0,
    min_expected_items_for_ytdlp: int = 30,
    whisper_model: str = "small",
    whisper_device: str = "cpu",
    whisper_compute_type: str = "int8",
    whisper_watchdog_seconds: int = 7200,
    languages_hint: str | None = None,
    download_only: bool = False,
    transcribe_only: bool = False,
    skip_enumeration: bool = False,
    delay_range: tuple[float, float] = (4.0, 12.0),
    max_downloads_per_session: int = 50,
    min_hours_between_sessions: float = 4.0,
) -> IgPaths:
    out = _paths_for_profile(profile_url, root=data_root)

    # ------------------------------------------------------------------ #
    # Cookie export: write a Netscape cookies file once at the start of   #
    # the run so yt-dlp can authenticate without a live browser session.  #
    # ------------------------------------------------------------------ #
    effective_cookies_file = cookies_file
    if effective_cookies_file is None and collector_user_data_dir is not None:
        cookies_sqlite = Path(collector_user_data_dir) / "cookies.sqlite"
        exported = out.profile_dir / "cookies.txt"
        if _export_cookies_to_netscape(cookies_sqlite, exported):
            effective_cookies_file = exported
            logger.info(f"[ig] Exported Instagram cookies to {exported}")
        else:
            logger.warning("[ig] Could not export cookies from Firefox profile; yt-dlp may be unauthenticated.")

    dl_outcome = DownloadOutcome(posts_csv=out.posts_csv)

    if not transcribe_only:
        # ------------------------------------------------------------------ #
        # Decide whether to re-index or continue from previous run.          #
        # ------------------------------------------------------------------ #
        do_enumerate = not skip_enumeration
        if do_enumerate and out.posts_csv.exists() and out.posts_csv.stat().st_size > 0:
            # Best-effort: ensure the prompt reflects actual on-disk media presence.
            try:
                reconcile_posts_csv_with_disk(out=out, posts_csv=out.posts_csv)
            except Exception:
                pass
            mode = _prompt_enumeration_mode(out.posts_csv, profile_url)
            if mode == "abort":
                raise SystemExit("[ig] Aborted by user.")
            if mode == "delete":
                logger.info(f"[ig] Deleting all data for profile at {out.profile_dir}")
                shutil.rmtree(out.profile_dir, ignore_errors=True)
                out = _paths_for_profile(profile_url, root=data_root)
                # Re-export cookies after profile dir was recreated.
                if effective_cookies_file is None and collector_user_data_dir is not None:
                    cookies_sqlite = Path(collector_user_data_dir) / "cookies.sqlite"
                    exported = out.profile_dir / "cookies.txt"
                    if _export_cookies_to_netscape(cookies_sqlite, exported):
                        effective_cookies_file = exported
            elif mode == "continue":
                do_enumerate = False

        # Robust path: enumerate -> per-item download with explicit status tracking.
        enum = (enumerator or "auto").strip().lower()

        def _write_discovered_urls(urls: set[str]) -> None:
            recs = []
            for u in sorted(urls):
                recs.append(
                    {
                        "id": "",
                        "url": u,
                        "title": "",
                        "timestamp": "",
                        "download_status": "discovered",
                        "download_error": "",
                        "media_file": "",
                        "ext": "",
                        "is_video": "",
                        "info_json": "",
                    }
                )
            df = pd.DataFrame(recs, columns=_POSTS_COLUMNS)
            write_csv_with_backup(df, out.posts_csv)

        if do_enumerate:
            ytdlp_ok = False
            if enum in {"auto", "ytdlp"}:
                try:
                    enumerate_profile_posts(
                        profile_url,
                        out=out,
                        max_items=max_posts,
                        cookies_from_browser=cookies_from_browser,
                        cookies_file=effective_cookies_file,
                        min_expected_items_for_success=(min_expected_items_for_ytdlp if enum == "auto" else 0),
                    )
                    try:
                        posts_df = pd.read_csv(out.posts_csv, dtype=str, keep_default_na=False)
                    except pd.errors.EmptyDataError:
                        posts_df = pd.DataFrame()
                    if not posts_df.empty:
                        if enum == "ytdlp":
                            ytdlp_ok = True
                        else:
                            ytdlp_ok = len(posts_df) >= int(min_expected_items_for_ytdlp)
                except SystemExit:
                    ytdlp_ok = False

            # For maximum completeness, run the browser collector by default (or when ytdlp is suspicious/failed).
            if enum in {"browser"} or (prefer_browser_collector and not ytdlp_ok) or (enum == "auto" and prefer_browser_collector):
                try:
                    res = collect_profile_post_urls_selenium(
                        profile_url,
                        browser=collector_browser,
                        user_data_dir=collector_user_data_dir,
                        profile=collector_profile,
                        work_dir=out.profile_dir / ".collector",
                        max_posts=max_posts,
                        max_scrolls=collector_max_scrolls,
                        stable_scrolls_to_stop=collector_stable_scrolls_to_stop,
                        scroll_wait_seconds=collector_scroll_wait_seconds,
                        max_runtime_seconds=collector_max_runtime_seconds,
                    )
                    # Merge with any existing discovered URLs to avoid losing work.
                    existing_urls: set[str] = set()
                    try:
                        existing = pd.read_csv(out.posts_csv, dtype=str, keep_default_na=False)
                        if "url" in existing.columns:
                            existing_urls = set(existing["url"].astype(str).str.strip())
                    except Exception:
                        existing_urls = set()
                    merged = {u for u in (existing_urls | res.urls) if u}
                    _write_discovered_urls(merged)
                    # Export cookies after collector session (cookies may have refreshed).
                    if collector_user_data_dir is not None:
                        cookies_sqlite = Path(collector_user_data_dir) / "cookies.sqlite"
                        exported = out.profile_dir / "cookies.txt"
                        if _export_cookies_to_netscape(cookies_sqlite, exported):
                            effective_cookies_file = exported
                            logger.info(f"[ig] Re-exported cookies after browser collector to {exported}")
                except Exception as e:
                    log_hint = out.profile_dir / ".collector" / "geckodriver.log"
                    raise SystemExit(
                        "[ig] Browser collector failed.\n"
                        "This can happen if Selenium cannot start a browser, or if Instagram shows a bot-check/login wall.\n"
                        "If the log mentions Cloudflare/Turnstile, you must complete that challenge in a real browser session.\n"
                        "Try:\n"
                        "- Open Instagram in your normal Firefox profile and ensure you can view the profile.\n"
                        "- Rerun with a logged-in profile directory.\n"
                        f"Geckodriver log (if created): {log_hint}\n"
                        f"Details: {e}"
                    ) from e

        # If no posts.csv yet, stop early with a clear message.
        if not out.posts_csv.exists() or out.posts_csv.stat().st_size <= 0:
            raise SystemExit(
                "[ig] No posts were discovered (posts.csv is empty).\n"
                "This usually means yt-dlp could not extract the profile (upstream breakage or auth/checkpoint).\n"
                "Try:\n"
                "- Ensure you're logged into Instagram in your browser\n"
                "- Try browser collector mode: --enumerator browser\n"
                "- Update yt-dlp: `./venv/bin/python -m pip install -U yt-dlp`\n"
                f"posts.csv: {out.posts_csv}"
            )
        cooldown_msg = _check_cooldown(out.profile_dir, min_hours_between_sessions)
        if cooldown_msg:
            logger.warning(cooldown_msg)
            # Skip downloads but still allow transcription of existing media.
        elif download_only:
            dl_outcome = download_posts_from_csv(
                out=out,
                posts_csv=out.posts_csv,
                max_items=max_posts,
                cookies_from_browser="none" if effective_cookies_file else cookies_from_browser,
                cookies_file=effective_cookies_file,
                delay_range=delay_range,
                max_downloads_per_session=max_downloads_per_session,
            )
        else:
            try:
                reconcile_posts_csv_with_disk(out=out, posts_csv=out.posts_csv)
            except Exception:
                pass
            dl_outcome = _interleaved_download_transcribe(
                out=out,
                posts_csv=out.posts_csv,
                max_items=max_posts,
                cookies_from_browser="none" if effective_cookies_file else cookies_from_browser,
                cookies_file=effective_cookies_file,
                delay_range=delay_range,
                max_downloads_per_session=max_downloads_per_session,
                whisper_model=whisper_model,
                whisper_device=whisper_device,
                whisper_compute_type=whisper_compute_type,
                whisper_watchdog_seconds=whisper_watchdog_seconds,
                languages_hint=languages_hint,
            )
        try:
            reconcile_posts_csv_with_disk(out=out, posts_csv=out.posts_csv)
        except Exception:
            pass

    if not download_only:
        if transcribe_only:
            build_posts_csv(out=out)
            try:
                reconcile_posts_csv_with_disk(out=out, posts_csv=out.posts_csv)
            except Exception:
                pass
        elif not out.posts_csv.exists() or out.posts_csv.stat().st_size <= 0:
            build_posts_csv(out=out)

        # Final transcription pass: picks up anything the interleaved loop missed
        # (e.g. posts downloaded in prior runs but never transcribed).
        transcribe_downloaded_media(
            profile_url=profile_url,
            out=out,
            posts_csv=out.posts_csv,
            whisper_model=whisper_model,
            whisper_device=whisper_device,
            whisper_compute_type=whisper_compute_type,
            whisper_watchdog_seconds=whisper_watchdog_seconds,
            languages_hint=languages_hint,
            max_items=max_posts,
        )

    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Instagram profile -> download media -> WhisperX transcripts (separate from YouTube).")
    parser.add_argument("--profile_url", required=True, help="Instagram profile URL, e.g. https://www.instagram.com/somehandle/")
    parser.add_argument("--data_root", default=None, help="Root output directory (default: data/ig)")
    parser.add_argument("--max_posts", type=int, default=0, help="Limit to first N items (0 = no limit).")
    parser.add_argument(
        "--cookies_from_browser",
        default="firefox",
        help="Browser to read cookies from for authenticated downloads (default: firefox). Use 'none' to disable.",
    )
    parser.add_argument("--cookies_file", default=None, help="Optional cookies.txt path (used if provided).")
    parser.add_argument("--download_only", action="store_true", help="Only download media (no transcription).")
    parser.add_argument("--transcribe_only", action="store_true", help="Only transcribe existing downloads (no downloading).")
    parser.add_argument(
        "--skip_enumeration",
        action="store_true",
        help="Skip re-indexing posts entirely (no browser, no yt-dlp enumeration). Useful for resuming a run that already indexed posts.",
    )

    parser.add_argument(
        "--enumerator",
        choices=["auto", "ytdlp", "browser"],
        default="auto",
        help="How to discover post URLs. 'auto' uses yt-dlp and falls back to browser collector for completeness.",
    )
    parser.add_argument(
        "--no_browser_collector",
        action="store_true",
        help="Disable browser collector in auto mode (yt-dlp only; may be incomplete).",
    )
    parser.add_argument("--collector_browser", default="firefox", help="Browser for collector: firefox or chrome.")
    parser.add_argument(
        "--collector_user_data_dir",
        default=None,
        help="Browser profile directory for collector (recommended: reuse a logged-in session).",
    )
    parser.add_argument(
        "--collector_profile",
        default=None,
        help="Chrome profile directory name (only for chrome collector).",
    )
    parser.add_argument("--collector_max_scrolls", type=int, default=0, help="Max scroll iterations (0 = unlimited).")
    parser.add_argument(
        "--collector_stable_scrolls_to_stop",
        type=int,
        default=10,
        help="Stop after this many scrolls with no new URLs.",
    )
    parser.add_argument("--collector_scroll_wait_seconds", type=float, default=2.0, help="Wait after each scroll.")
    parser.add_argument("--collector_max_runtime_seconds", type=int, default=0, help="Max collector runtime seconds (0 = unlimited).")
    parser.add_argument(
        "--min_expected_items_for_ytdlp",
        type=int,
        default=30,
        help="In auto mode, treat fewer than this many yt-dlp items as suspicious/incomplete and use browser collector.",
    )

    parser.add_argument(
        "--delay_min", type=float, default=4.0,
        help="Minimum seconds between download requests (default: 4). Randomized with --delay_max.",
    )
    parser.add_argument(
        "--delay_max", type=float, default=12.0,
        help="Maximum seconds between download requests (default: 12). Randomized with --delay_min.",
    )
    parser.add_argument(
        "--max_downloads_per_session", type=int, default=50,
        help="Max downloads per run to avoid detection (default: 50, 0 = unlimited). Re-run to continue.",
    )
    parser.add_argument(
        "--min_hours_between_sessions", type=float, default=4.0,
        help="Minimum hours between download sessions (default: 4). Set to 0 to disable cooldown.",
    )

    parser.add_argument("--whisper_model", default="small", help="WhisperX model name (default: small).")
    parser.add_argument("--whisper_device", default="cpu", help="WhisperX device (default: cpu).")
    parser.add_argument("--whisper_compute_type", default="int8", help="WhisperX compute type (default: int8).")
    parser.add_argument("--whisper_watchdog_seconds", type=int, default=7200, help="Per-file hard timeout (seconds).")
    parser.add_argument("--languages_hint", default=None, help="Optional comma-separated language hints, e.g. en,it")

    args = parser.parse_args()
    exit_error: SystemExit | None = None
    out: IgPaths | None = None
    try:
        out = run_ig_pipeline(
            args.profile_url,
            data_root=Path(args.data_root) if args.data_root else None,
            max_posts=int(args.max_posts or 0),
            cookies_from_browser=str(args.cookies_from_browser),
            cookies_file=Path(args.cookies_file) if args.cookies_file else None,
            enumerator=str(args.enumerator),
            prefer_browser_collector=not bool(args.no_browser_collector),
            collector_browser=str(args.collector_browser),
            collector_user_data_dir=Path(args.collector_user_data_dir) if args.collector_user_data_dir else None,
            collector_profile=str(args.collector_profile) if args.collector_profile else None,
            collector_max_scrolls=int(args.collector_max_scrolls or 0),
            collector_stable_scrolls_to_stop=int(args.collector_stable_scrolls_to_stop or 0),
            collector_scroll_wait_seconds=float(args.collector_scroll_wait_seconds),
            collector_max_runtime_seconds=int(args.collector_max_runtime_seconds or 0),
            min_expected_items_for_ytdlp=int(args.min_expected_items_for_ytdlp or 0),
            whisper_model=str(args.whisper_model),
            whisper_device=str(args.whisper_device),
            whisper_compute_type=str(args.whisper_compute_type),
            whisper_watchdog_seconds=int(args.whisper_watchdog_seconds or 0),
            languages_hint=str(args.languages_hint) if args.languages_hint else None,
            download_only=bool(args.download_only),
            transcribe_only=bool(args.transcribe_only),
            skip_enumeration=bool(args.skip_enumeration),
            delay_range=(float(args.delay_min), float(args.delay_max)),
            max_downloads_per_session=int(args.max_downloads_per_session),
            min_hours_between_sessions=float(args.min_hours_between_sessions),
        )
    except SystemExit as exc:
        exit_error = exc
        logger.error(str(exc))

    profile_dir = out.profile_dir if out else _paths_for_profile(args.profile_url, root=Path(args.data_root) if args.data_root else None).profile_dir
    try:
        summary = _ig_compute_status_summary(profile_dir=profile_dir)
        logger.info(_format_ig_status_summary(args.profile_url, summary).rstrip("\n"))
        guidance = _ig_rerun_guidance(summary)
        if not guidance:
            logger.info("[ig] COMPLETE — all indexed videos are downloaded and transcribed.")
    except Exception:
        pass

    posts_csv = profile_dir / "posts.csv"
    transcripts_csv = profile_dir / "transcripts.csv"
    logger.info(f"[ig] Done. posts={posts_csv} transcripts={transcripts_csv}")
    if exit_error is not None:
        raise exit_error


if __name__ == "__main__":
    main()

