# python -m src.pipeline.pipeline --channel_url "https://youtube.com/channel/UC_xxx"
# or run tests with:
# pytest -v  # All 3 tests passing ✅


import argparse
import ast
import errno
import re
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, UTC
from pathlib import Path
import os
from contextlib import contextmanager, ExitStack
from typing import Iterator
import pandas as pd
from src.pipeline.videos import fetch_channel_videos
from src.pipeline.transcripts import fetch_transcripts
from src.pipeline.audio import download_audio_from_csv, RateLimitedStop
from src.pipeline.cookies import ensure_cookies, cookies_present
from src.pipeline.preflight import run_preflight, run_preflight_optional
from src.pipeline.export_transcript_docs import EXCEL_MAX_CELL_CHARS, export_if_needed
from src.pipeline.transcripts_merge import (
    merge_whisperx_json_into_transcripts_csv,
    merge_whisperx_jsons_into_transcripts_csv,
)
from src.config import settings
from src.utils.logging import get_logger

logger = get_logger(__name__)

def _pid_is_running(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        # Signal 0 performs error-checking only and does not actually send a signal.
        os.kill(pid, 0)
        return True
    except PermissionError:
        # We don't have permission to signal it, but it exists.
        return True
    except OSError as e:
        return e.errno != errno.ESRCH


def _read_lock_meta(lock_path: Path) -> dict:
    """
    Best-effort parse of the lock metadata written by this file.

    Historical format is `str(dict)` (single quotes), so we use `ast.literal_eval`.
    If parsing fails, return {}.
    """
    try:
        raw = lock_path.read_text("utf-8", errors="ignore").strip()
    except Exception:
        return {}
    if not raw:
        return {}
    try:
        parsed = ast.literal_eval(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _cleanup_stale_lock_file(lock_path: Path) -> None:
    """
    If a prior run crashed, the lock file may remain on disk even though no process is active.
    That file is harmless (fcntl lock is released on process exit) but confuses humans.

    Delete it only when we can strongly infer staleness (recorded PID not running).
    """
    try:
        if not lock_path.exists():
            return
        meta = _read_lock_meta(lock_path)
        pid = meta.get("pid")
        if isinstance(pid, int) and not _pid_is_running(pid):
            lock_path.unlink()
            logger.warning(f"Removed stale pipeline lock (pid not running): {lock_path}")
    except Exception:
        # Never block a run due to cleanup failures.
        return


@contextmanager
def _pipeline_lock() -> Iterator[None]:
    """
    Prevent accidental concurrent runs in the same workspace.

    Concurrency increases the odds of OS SIGKILL (exit 137) due to memory pressure,
    and also makes progress appear inconsistent.
    """
    lock_path = (settings.DATA_DIR / ".pipeline.lock").resolve()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_lock_file(lock_path)

    try:
        import fcntl  # POSIX only
    except Exception:
        # Best-effort: if we can't lock (e.g., non-POSIX), just proceed.
        yield
        return

    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                existing = Path(lock_path).read_text("utf-8", errors="ignore").strip()
            except Exception:
                existing = ""
            existing_meta = _read_lock_meta(lock_path)
            existing_pid = existing_meta.get("pid") if isinstance(existing_meta, dict) else None
            pid_hint = existing_pid if isinstance(existing_pid, int) else "<PID>"
            msg = (
                "Another pipeline run appears to be active (lock already held).\n"
                f"Lock file: {lock_path}\n"
                + (f"Lock contents:\n{existing}\n" if existing else "")
                + "\nWhat to do:\n"
                + f"1) Check if the recorded PID is running:\n"
                + f"   ps -p {pid_hint} -o pid,stat,etime,command\n"
                + "\n"
                + "2) If it IS running:\n"
                + "   - wait for it to finish, or stop it:\n"
                + f"     kill {pid_hint}\n"
                + "     # if it won't exit after a bit:\n"
                + f"     kill -9 {pid_hint}\n"
                + "\n"
                + "3) If it is NOT running (PID missing):\n"
                + "   - the lock is stale; just re-run (the pipeline will auto-clean it), or delete the file:\n"
                + f"     rm -f {lock_path}\n"
                + "\n"
                + "Note: deleting the lock file does NOT stop an active run; it only removes the on-disk hint."
            )
            raise SystemExit(msg)

        # Record metadata for debugging.
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, 0)
            meta = {
                "pid": os.getpid(),
                "started_at_utc": datetime.now(UTC).isoformat(),
                "argv": sys.argv,
                "cwd": str(Path.cwd()),
            }
            os.write(fd, (str(meta) + "\n").encode("utf-8", errors="ignore"))
        except Exception:
            pass

        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            os.close(fd)
        except Exception:
            pass


@contextmanager
def _keep_awake() -> Iterator[None]:
    """
    Hold an OS sleep-prevention lock for the length of the run.

    A full channel is hours of downloading and transcribing. If the machine sleeps midway
    the network drops and nothing progresses until someone touches the keyboard, so the run
    silently stalls. wakepy wraps the platform mechanism (caffeinate on macOS,
    SetThreadExecutionState on Windows, D-Bus inhibitors on Linux) and releases it on exit.

    The lock is a convenience, never a prerequisite: a missing package or an unsupported
    platform downgrades to a warning so the run still starts.
    """
    try:
        from wakepy import keep
    except ImportError:
        logger.warning(
            "wakepy is not installed, so this machine may sleep mid-run and stall it. "
            "Install it (pip install -r requirements.txt) or prevent sleep manually — "
            "see docs/QUICK_REFERENCE.md \"Keeping the machine awake\"."
        )
        yield
        return

    with ExitStack() as stack:
        mode = None
        try:
            mode = stack.enter_context(keep.running())
        except Exception as exc:
            # Activation failures must not be fatal, but body exceptions must still
            # propagate, hence guarding only the acquisition.
            logger.warning(f"Could not prevent sleep for this run ({exc}); continuing without it.")

        if mode is not None:
            if getattr(mode, "active", False):
                logger.info(
                    f"Sleep prevention active for this run (method={getattr(mode, 'used_method', 'unknown')}). "
                    "The display may still switch off; the machine will not sleep."
                )
            else:
                logger.warning(
                    "Sleep prevention could not be activated on this platform; "
                    "see docs/QUICK_REFERENCE.md \"Keeping the machine awake\"."
                )

        yield


def _channel_slug(channel_url: str) -> str:
    """
    Best-effort stable identifier for backups.
    Examples:
    - https://www.youtube.com/@foo -> foo
    - https://www.youtube.com/channel/UC... -> UC...
    """
    slug = channel_url.strip()
    if "/@" in slug:
        slug = slug.split("/@")[1].split("/")[0]
    elif slug.startswith("@"):
        slug = slug[1:].split("/")[0]
    elif "channel/" in slug:
        slug = slug.split("channel/")[1].split("/")[0]
    slug = slug.strip().strip("@")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", slug) or "channel"
    return slug[:80]


def _existing_artifacts() -> list[Path]:
    """Files/dirs that can mix across runs because they are shared locations."""
    return [
        settings.VIDEOS_CSV,
        settings.TRANSCRIPTS_CSV,
        settings.TRANSCRIPTS_CLEAN_CSV,
        settings.CAPTIONS_METADATA_CSV,
        settings.CAPTIONS_SRT_DIR,
        settings.AUDIO_DIR,
        settings.WHISPER_TRANSCRIPTS_DIR,
    ]


def _latest_mtime(paths: list[Path]) -> float | None:
    mtimes: list[float] = []
    for p in paths:
        try:
            if p.exists():
                mtimes.append(p.stat().st_mtime)
        except OSError:
            continue
    return max(mtimes) if mtimes else None


def _backup_existing(channel_url: str, paths: list[Path]) -> Path | None:
    existing = [p for p in paths if p.exists()]
    if not existing:
        return None

    last_mtime = _latest_mtime(existing)
    ts = (
        datetime.fromtimestamp(last_mtime, tz=UTC).strftime("%Y%m%d-%H%M%S")
        if last_mtime is not None
        else datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    )
    dest_root = settings.RUNS_DIR / _channel_slug(channel_url) / ts
    dest_root.mkdir(parents=True, exist_ok=True)

    def _dest_for(p: Path) -> Path:
        # Prefer keeping the same layout under DATA_DIR for readability.
        try:
            rel = p.resolve().relative_to(settings.DATA_DIR.resolve())
            return dest_root / rel
        except Exception:
            return dest_root / p.name

    for p in existing:
        dest = _dest_for(p)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            if p.is_dir():
                shutil.copytree(p, dest, dirs_exist_ok=True)
            else:
                shutil.copy2(p, dest)
        except Exception as e:
            logger.warning(f"Backup skipped for {p}: {e}")

    logger.info(f"Run backup created: {dest_root}")
    return dest_root


def _delete_existing(paths: list[Path]) -> None:
    for p in paths:
        if not p.exists():
            continue
        try:
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
        except Exception as e:
            logger.warning(f"Delete failed for {p}: {e}")

    # Recreate expected directories for the rest of the pipeline.
    for p in [settings.AUDIO_DIR, settings.CAPTIONS_SRT_DIR, settings.WHISPER_TRANSCRIPTS_DIR]:
        try:
            p.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass


def _prompt_existing_action(channel_url: str, paths: list[Path]) -> str:
    existing = [p for p in paths if p.exists()]
    if not existing:
        return "continue"

    if not sys.stdin.isatty():
        logger.warning("Non-interactive stdin detected; continuing without deleting/backing up existing data.")
        return "continue"

    print("\nExisting run data found (shared across channels):")
    for p in existing:
        print(f"- {p}")
    print("\nChoose what to do before starting this run:")
    print("  [D] Delete   (remove existing shared outputs)")
    print("  [B] Back Up  (copy to data/runs/<channel>/<last_ts>/ then keep working dir as-is)")
    print("  [C] Continue (leave existing files as-is)")
    print("  [A] Abort    (exit without making changes)")

    while True:
        choice = input("Action (D/B/C/A): ").strip().lower()
        if choice in {"d", "delete"}:
            return "delete"
        if choice in {"b", "backup", "back up", "back"}:
            return "backup"
        if choice in {"c", "continue"}:
            return "continue"
        if choice in {"a", "abort", "quit", "exit"}:
            return "abort"
        print("Please enter D, B, C, or A.")


def _limit_videos_csv(videos_csv: Path, max_videos: int) -> Path:
    videos_csv = Path(videos_csv)
    if max_videos <= 0:
        raise ValueError("--max_videos must be >= 1")
    df = pd.read_csv(videos_csv)
    df_limited = df.head(max_videos).copy()
    out_path = videos_csv.parent / f"{videos_csv.stem}_first{max_videos}{videos_csv.suffix}"
    df_limited.to_csv(out_path, index=False, encoding="utf-8-sig")
    logger.info(f"Limiting videos: {len(df)} -> {len(df_limited)} ({out_path})")
    return out_path


def _limit_to_next_unfinished_videos_csv(videos_csv: Path, transcripts_csv: Path, max_videos: int) -> Path:
    """
    In resume mode, select the next N videos that do not yet have a transcript in transcripts.csv.
    This prevents reruns with --max_videos from repeatedly selecting already-finished rows.
    """
    videos_csv = Path(videos_csv)
    transcripts_csv = Path(transcripts_csv)
    if max_videos <= 0:
        raise ValueError("--max_videos must be >= 1")

    vids = pd.read_csv(videos_csv, dtype=str, keep_default_na=False)
    if vids.empty or "videoId" not in vids.columns:
        return _limit_videos_csv(videos_csv, max_videos=max_videos)

    done_transcript_ids: set[str] = set()
    if transcripts_csv.exists() and transcripts_csv.stat().st_size > 0:
        tx = pd.read_csv(transcripts_csv, dtype=str, keep_default_na=False)
        if "videoId" in tx.columns and "transcript" in tx.columns and "status" in tx.columns:
            done_mask = (
                (tx["status"].isin(["transcript_available", "whisperx_available"]) & tx["transcript"].astype(str).str.strip().ne(""))
                | tx["status"].isin(["whisperx_empty", "unavailable"])
            )
            done_transcript_ids = set(tx.loc[done_mask, "videoId"].astype(str))

    remaining = vids[~vids["videoId"].astype(str).isin(done_transcript_ids)].copy()
    limited = remaining.head(max_videos).copy()
    out_path = videos_csv.parent / f"{videos_csv.stem}_next{max_videos}{videos_csv.suffix}"
    limited.to_csv(out_path, index=False, encoding="utf-8-sig")
    logger.info(f"Limiting videos (resume): total={len(vids)} done={len(done_transcript_ids)} -> next={len(limited)} ({out_path})")
    return out_path


def _limit_to_next_unfinished_videos_csv_phase_aware(
    videos_csv: Path,
    transcripts_csv: Path,
    max_videos: int,
    *,
    whisper_enabled: bool,
    audio_dir: Path,
) -> Path:
    """
    Resume batching with phase-aware completion:

    - Always treat videos with completed transcripts as done:
      status in {transcript_available, whisperx_available} and transcript non-empty

    - If whisper is enabled:
      unfinished = transcript missing (even if audio exists) so we can transcribe.

    - If whisper is disabled (--no_whisper):
      unfinished = transcript missing AND audio missing (because audio-only runs can't complete transcripts).
      This allows the batcher to advance to videos that still need downloading.
    """
    videos_csv = Path(videos_csv)
    transcripts_csv = Path(transcripts_csv)
    audio_dir = Path(audio_dir)
    if max_videos <= 0:
        raise ValueError("--max_videos must be >= 1")

    vids = pd.read_csv(videos_csv, dtype=str, keep_default_na=False)
    if vids.empty or "videoId" not in vids.columns:
        return _limit_videos_csv(videos_csv, max_videos=max_videos)

    done_transcript_ids: set[str] = set()
    if transcripts_csv.exists() and transcripts_csv.stat().st_size > 0:
        tx = pd.read_csv(transcripts_csv, dtype=str, keep_default_na=False)
        if {"videoId", "status", "transcript"}.issubset(set(tx.columns)):
            done_mask = (
                (tx["status"].isin(["transcript_available", "whisperx_available"]) & tx["transcript"].astype(str).str.strip().ne(""))
                | tx["status"].isin(["whisperx_empty", "unavailable"])
            )
            done_transcript_ids = set(tx.loc[done_mask, "videoId"].astype(str))

        def audio_exists(video_id: str) -> bool:
            # Don't depend on downloader internals; check common extensions + any prefix match.
            for ext in ("webm", "mp4", "m4a", "mp3"):
                p = audio_dir / f"{video_id}.{ext}"
                if p.exists() and p.is_file() and p.stat().st_size > 0:
                    return True
            matches = sorted(audio_dir.glob(f"{video_id}.*"))
            return any(p.is_file() and p.stat().st_size > 0 for p in matches)

    remaining = vids[~vids["videoId"].astype(str).isin(done_transcript_ids)].copy()
    if not whisper_enabled:
        remaining = remaining[~remaining["videoId"].astype(str).apply(audio_exists)].copy()

    limited = remaining.head(max_videos).copy()
    out_path = videos_csv.parent / f"{videos_csv.stem}_next{max_videos}{videos_csv.suffix}"
    limited.to_csv(out_path, index=False, encoding="utf-8-sig")
    logger.info(
        "Limiting videos (resume, phase-aware): "
        f"total={len(vids)} done_transcripts={len(done_transcript_ids)} whisper_enabled={whisper_enabled} "
        f"-> next={len(limited)} ({out_path})"
    )
    return out_path


def _compute_remaining_for_channel(*, videos_csv: Path, transcripts_csv: Path) -> tuple[int, int]:
    """
    Returns (remaining, total) for the channel based on videos.csv vs transcripts.csv.
    """
    try:
        vids = pd.read_csv(videos_csv, dtype=str, keep_default_na=False)
        target_ids = set(vids["videoId"].astype(str)) if "videoId" in vids.columns else set()
        if not target_ids:
            return (0, 0)
        tx = pd.read_csv(transcripts_csv, dtype=str, keep_default_na=False) if transcripts_csv.exists() and transcripts_csv.stat().st_size > 0 else pd.DataFrame()
        if tx.empty or "videoId" not in tx.columns or "status" not in tx.columns or "transcript" not in tx.columns:
            return (len(target_ids), len(target_ids))
        done = set(
            tx[
                tx["videoId"].astype(str).isin(target_ids)
                & (
                    (tx["status"].isin(["transcript_available", "whisperx_available"]) & tx["transcript"].astype(str).str.strip().ne(""))
                    | tx["status"].isin(["whisperx_empty", "unavailable"])
                )
            ]["videoId"].astype(str)
        )
        remaining = len(target_ids - done)
        return (remaining, len(target_ids))
    except Exception:
        return (0, 0)


def _record_whisper_error(*, transcripts_csv: Path, video_id: str, channel_url: str, error: str) -> None:
    """
    Best-effort: mark a video as having WhisperX failure so auto mode can continue.
    """
    try:
        transcripts_csv = Path(transcripts_csv)
        if transcripts_csv.exists() and transcripts_csv.stat().st_size > 0:
            df = pd.read_csv(transcripts_csv, dtype=str, keep_default_na=False)
        else:
            df = pd.DataFrame(columns=["videoId", "video_url", "transcript", "status"])

        for col in ["videoId", "video_url", "transcript", "status"]:
            if col not in df.columns:
                df[col] = ""
        if "channel_handle" not in df.columns:
            df["channel_handle"] = ""
        if "transcript_source" not in df.columns:
            df["transcript_source"] = ""
        if "whisper_error" not in df.columns:
            df["whisper_error"] = ""

        for col in df.columns:
            df[col] = df[col].astype(str)

        df_idx = df.set_index("videoId", drop=False)
        vid = str(video_id)
        video_url = f"https://www.youtube.com/watch?v={vid}"
        if vid in df_idx.index:
            df_idx.at[vid, "video_url"] = df_idx.at[vid, "video_url"] or video_url
            df_idx.at[vid, "status"] = "whisperx_error"
            df_idx.at[vid, "transcript_source"] = df_idx.at[vid, "transcript_source"] or "whisperx"
            df_idx.at[vid, "whisper_error"] = (error or "")[:2000]
        else:
            df_idx.loc[vid] = {
                "videoId": vid,
                "video_url": video_url,
                "transcript": "",
                "status": "whisperx_error",
                "channel_handle": "",
                "transcript_source": "whisperx",
                "whisper_error": (error or "")[:2000],
            }
        df_idx.reset_index(drop=True).to_csv(transcripts_csv, index=False, encoding="utf-8-sig")
    except Exception:
        return


def _record_unavailable(*, transcripts_csv: Path, video_ids: list[str]) -> None:
    """Mark permanently-failed videos (geo-blocked, removed, private) so they are never re-selected."""
    if not video_ids:
        return
    try:
        transcripts_csv = Path(transcripts_csv)
        if transcripts_csv.exists() and transcripts_csv.stat().st_size > 0:
            df = pd.read_csv(transcripts_csv, dtype=str, keep_default_na=False)
        else:
            df = pd.DataFrame(columns=["videoId", "video_url", "transcript", "status"])
        for col in ["videoId", "video_url", "transcript", "status"]:
            if col not in df.columns:
                df[col] = ""
        for col in df.columns:
            df[col] = df[col].astype(str)
        df_idx = df.set_index("videoId", drop=False)
        for vid in video_ids:
            vid = str(vid)
            video_url = f"https://www.youtube.com/watch?v={vid}"
            if vid in df_idx.index:
                existing = str(df_idx.at[vid, "status"])
                if existing in {"transcript_available", "whisperx_available"}:
                    continue  # don't overwrite a completed transcript
                df_idx.at[vid, "status"] = "unavailable"
                df_idx.at[vid, "video_url"] = df_idx.at[vid, "video_url"] or video_url
            else:
                df_idx.loc[vid] = {**{c: "" for c in df_idx.columns}, "videoId": vid, "video_url": video_url, "status": "unavailable"}
        df_idx.reset_index(drop=True).to_csv(transcripts_csv, index=False, encoding="utf-8-sig")
        logger.info(f"Marked {len(video_ids)} video(s) as unavailable: {video_ids}")
    except Exception:
        return


def _record_whisper_in_progress(*, transcripts_csv: Path, video_id: str, channel_url: str) -> None:
    try:
        transcripts_csv = Path(transcripts_csv)
        if transcripts_csv.exists() and transcripts_csv.stat().st_size > 0:
            df = pd.read_csv(transcripts_csv, dtype=str, keep_default_na=False)
        else:
            df = pd.DataFrame(columns=["videoId", "video_url", "transcript", "status"])

        for col in ["videoId", "video_url", "transcript", "status"]:
            if col not in df.columns:
                df[col] = ""
        if "channel_handle" not in df.columns:
            df["channel_handle"] = ""
        if "transcript_source" not in df.columns:
            df["transcript_source"] = ""
        if "whisper_error" not in df.columns:
            df["whisper_error"] = ""

        for col in df.columns:
            df[col] = df[col].astype(str)

        df_idx = df.set_index("videoId", drop=False)
        vid = str(video_id)
        video_url = f"https://www.youtube.com/watch?v={vid}"
        if vid in df_idx.index:
            df_idx.at[vid, "video_url"] = df_idx.at[vid, "video_url"] or video_url
            # Only set in-progress if we don't already have a completed transcript.
            status = str(df_idx.at[vid, "status"] or "")
            transcript = str(df_idx.at[vid, "transcript"] or "").strip()
            if not (status in {"transcript_available", "whisperx_available"} and transcript):
                df_idx.at[vid, "status"] = "whisperx_in_progress"
                df_idx.at[vid, "transcript_source"] = df_idx.at[vid, "transcript_source"] or "whisperx"
        else:
            df_idx.loc[vid] = {
                "videoId": vid,
                "video_url": video_url,
                "transcript": "",
                "status": "whisperx_in_progress",
                "channel_handle": "",
                "transcript_source": "whisperx",
                "whisper_error": "",
            }
        df_idx.reset_index(drop=True).to_csv(transcripts_csv, index=False, encoding="utf-8-sig")
    except Exception:
        return


def _youtube_is_reachable(host: str = "www.youtube.com") -> bool:
    """
    Resolve YouTube's hostname, used only to explain why a run stalled.

    A machine that cannot resolve the host produces exactly the same "no progress"
    signature as a sign-in wall, but needs a completely different fix, so telling the two
    apart keeps the guidance honest.
    """
    try:
        socket.getaddrinfo(host, 443)
        return True
    except OSError:
        return False


def _stall_diagnosis() -> str:
    if _youtube_is_reachable():
        return (
            "Check data/logs/app.log for the per-video reason — if it is a YouTube "
            "sign-in/age wall, verify your cookies (see docs/QUICK_REFERENCE.md \"Verify\")."
        )
    return (
        "www.youtube.com does not resolve from this machine, so no video could be fetched. "
        "This is a network/DNS problem rather than a cookie problem — restore connectivity "
        "and re-run; nothing else needs changing."
    )


def _resolve_whisper_watchdog_seconds(whisper_watchdog_seconds: int | None, *, device: str) -> int:
    """
    Decide whether WhisperX runs per-file in a subprocess, and for how long.

    In-process CPU transcription keeps the cached model plus the largest file's peak
    allocation in one long-lived process, so resident memory only ratchets upwards and
    one oversized file can get the whole run OOM-killed (SIGKILL, no recovery). Running
    each file in a subprocess returns that memory to the OS on exit and confines a kill
    to a single video, so CPU runs default to it.

    None means "choose for me"; pass 0 explicitly to force in-process transcription.
    """
    if whisper_watchdog_seconds is not None:
        return max(0, int(whisper_watchdog_seconds))
    d = (device or "").lower().strip()
    if d.startswith("cuda") or d == "mps":
        return 0
    return max(0, int(settings.WHISPER_CPU_WATCHDOG_SECONDS))


def _log_whisper_isolation_mode(watchdog_seconds: int, *, device: str) -> None:
    if watchdog_seconds > 0:
        logger.info(
            f"WhisperX isolation: per-file subprocess on {device} (timeout={watchdog_seconds}s). "
            f"Memory is reclaimed after each file; an OOM kill loses one video, not the run."
        )
    else:
        logger.warning(
            f"WhisperX isolation: in-process on {device}. Resident memory accumulates across "
            f"files and an OOM kill ends the whole run. Omit --whisper_watchdog_seconds to isolate."
        )


def _run_whisperx_watchdog(
    audio_file: Path,
    *,
    output_dir: Path,
    model: str,
    device: str,
    compute_type: str,
    languages_hint: str | None,
    timeout_seconds: int,
) -> None:
    """
    Run WhisperX in a separate process so we can enforce a hard timeout.
    This is heavier (model loads per invocation) but is the only reliable way to recover
    from true hangs inside native/ML code without human intervention.
    """
    audio_file = Path(audio_file)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    cmd: list[str] = [
        sys.executable,
        "-m",
        "src.pipeline.whisper_transcribe",
        "--input_files",
        str(audio_file),
        "--output_dir",
        str(output_dir),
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

    try:
        subprocess.run(cmd, check=True, env=env, timeout=max(1, int(timeout_seconds)))
    except subprocess.CalledProcessError as e:
        from src.pipeline.whisper_transcribe import MODEL_UNAVAILABLE_EXIT_CODE, WhisperModelUnavailableError

        if e.returncode == MODEL_UNAVAILABLE_EXIT_CODE:
            # Every file would fail identically, so stop the run instead of churning
            # through the backlog re-attempting a model this machine cannot load.
            raise WhisperModelUnavailableError(
                f"WhisperX could not load model '{model}' in the transcription subprocess "
                f"(see traceback above). Stopping run — videos will be retried next run."
            ) from e
        raise
    except subprocess.TimeoutExpired as e:
        # Best-effort cleanup of partial output file.
        out_json = output_dir / f"{audio_file.stem}.json"
        try:
            if out_json.exists() and out_json.stat().st_size < 50:
                out_json.unlink()
        except Exception:
            pass
        raise TimeoutError(f"whisperx watchdog timeout after {timeout_seconds}s: {audio_file.name}") from e


def _export_docs_after_completion(
    transcripts_csv: Path,
    *,
    enabled: bool,
    max_chars: int,
    trigger_chars: int | None,
) -> None:
    """Write readable Markdown documents once every video has a transcript.

    Runs only on a complete run, so partial output is never mistaken for the
    finished corpus. A failure here cannot fail the run: the transcripts are
    already saved and the export can be repeated on its own.
    """
    if not enabled:
        return
    try:
        export_if_needed(
            transcripts_csv,
            max_chars=max_chars,
            trigger_chars=trigger_chars,
        )
    except Exception as e:
        logger.warning(
            "Transcripts are complete but the Markdown export failed: %s. "
            "Re-run it on its own with: python -m src.pipeline.export_transcript_docs '%s'",
            e,
            transcripts_csv,
        )


def run_pipeline_auto(
    channel_url: str,
    *,
    batch_size: int = 20,
    max_batches: int = 0,
    download_audio: bool = True,
    preferred_langs=None,
    cookies_first: bool = False,
    user_data_dir=None,
    profile=None,
    wait_seconds: int = 45,
    optional_preflight: bool = False,
    strict_preflight: bool = True,
    whisper_after_audio: bool = True,
    whisper_model: str = "medium",
    whisper_device: str = "cpu",
    whisper_compute_type: str = "float32",
    discard_whisper_json: bool = False,
    whisper_fail_mode: str = "skip",
    whisper_watchdog_seconds: int | None = None,
    sleep_on_rate_limit_seconds: int = 3600,
    max_stalled_batches: int = 3,
    export_docs: bool = True,
    docs_max_chars: int | None = None,
    docs_trigger_chars: int | None = None,
) -> None:
    """
    Automated batching: loops over batches until channel is complete (or max_batches reached).

    max_stalled_batches stops the loop after that many consecutive batches clear no videos
    (0 disables the guard).
    """
    if batch_size <= 0:
        raise ValueError("--max_videos/--batch_size must be >= 1")

    whisper_watchdog_seconds = _resolve_whisper_watchdog_seconds(whisper_watchdog_seconds, device=whisper_device)
    if whisper_after_audio:
        _log_whisper_isolation_mode(whisper_watchdog_seconds, device=whisper_device)

    if cookies_first:
        ensure_cookies(settings.COOKIES_FILE, wait_seconds=wait_seconds, user_data_dir=user_data_dir, profile=profile)
        if not cookies_present(settings.COOKIES_FILE):
            raise SystemExit(f"Cookies are required but not available at {settings.COOKIES_FILE}")

    # Preflight once.
    if optional_preflight:
        run_preflight_optional(channel_url)
    else:
        run_preflight(channel_url, strict=strict_preflight)

    # Prompt once.
    artifacts = _existing_artifacts()
    action = _prompt_existing_action(channel_url, artifacts)
    resume_mode = action in {"continue", "backup"}
    if action == "delete":
        _delete_existing(artifacts)
    elif action == "backup":
        _backup_existing(channel_url, artifacts)
    elif action == "abort":
        raise SystemExit("Aborted by user (existing run data found).")

    # Fetch channel video list once; selection is computed per-batch.
    videos_all_csv = fetch_channel_videos(channel_url)
    transcripts_csv = settings.TRANSCRIPTS_CSV

    # Persist transcript API health across batches to avoid re-triggering IpBlocked
    # on every batch. We periodically retry after a cooldown.
    transcript_api_state: dict = {}

    batch_num = 0
    prev_remaining: int | None = None
    stalled_batches = 0

    def _should_stop_for_stall(remaining: int, total: int) -> bool:
        """
        Track batches that clear no videos and report when the loop should give up.

        "Remaining did not fall" is an objective fact rather than a guess about the cause,
        so this catches every stall reason — auth walls, unsupported media, a broken
        transcriber — without false alarms. Without it the loop re-attempts the same
        videos indefinitely, which also risks an IP block.
        """
        nonlocal prev_remaining, stalled_batches

        if prev_remaining is not None and remaining >= prev_remaining:
            stalled_batches += 1
            logger.warning(
                f"[auto] Batch {batch_num} cleared no videos (remaining={remaining}/{total}); "
                f"stall {stalled_batches}/{max_stalled_batches or '∞'}"
            )
        else:
            if stalled_batches:
                logger.info(f"[auto] Progress resumed (remaining={remaining}/{total}); stall counter reset")
            stalled_batches = 0
        prev_remaining = remaining

        if max_stalled_batches and stalled_batches >= max_stalled_batches:
            logger.error(
                f"Auto mode stopped: {stalled_batches} consecutive batches cleared no videos "
                f"(remaining={remaining}/{total}). Progress is saved. {_stall_diagnosis()} "
                "Pass --auto_max_stalled_batches 0 to disable this guard."
            )
            return True
        return False

    # Kept for the closing summary: "Pipeline completed" alone reads as "the work is done"
    # even when the loop bailed out early, which is misleading when videos remain.
    remaining: int | None = None
    total: int | None = None
    stop_reason: str | None = None

    while True:
        if max_batches and batch_num >= max_batches:
            remaining, total = _compute_remaining_for_channel(videos_csv=videos_all_csv, transcripts_csv=transcripts_csv)
            logger.warning(f"Auto mode stopped (max_batches={max_batches}). Remaining={remaining}/{total}.")
            stop_reason = f"batch limit reached (max_batches={max_batches})"
            break

        batch_num += 1
        batch_csv = _limit_to_next_unfinished_videos_csv_phase_aware(
            videos_all_csv,
            transcripts_csv,
            max_videos=batch_size,
            whisper_enabled=whisper_after_audio,
            audio_dir=settings.AUDIO_DIR,
        )
        vids_selected = pd.read_csv(batch_csv, dtype=str, keep_default_na=False)
        if vids_selected.empty:
            remaining, total = _compute_remaining_for_channel(videos_csv=videos_all_csv, transcripts_csv=transcripts_csv)
            if remaining == 0:
                logger.info("All videos processed successfully: transcripts are available for every video (API or WhisperX).")
            else:
                logger.warning(f"No eligible videos selected for current phase. Remaining={remaining}/{total}.")
                stop_reason = "no eligible videos for the current phase"
            break

        logger.info(f"[auto] Batch {batch_num}: selected {len(vids_selected)} videos")

        fetch_transcripts(
            batch_csv,
            transcripts_csv,
            preferred_langs=preferred_langs,
            channel_url=channel_url,
            resume=True,
            api_state=transcript_api_state,
        )

        if not download_audio:
            remaining, total = _compute_remaining_for_channel(videos_csv=videos_all_csv, transcripts_csv=transcripts_csv)
            logger.info(f"[auto] Audio disabled. Remaining={remaining}/{total}.")
            if _should_stop_for_stall(remaining, total):
                stop_reason = f"no progress for {stalled_batches} consecutive batches"
                break
            continue

        allowed_ids = set(vids_selected["videoId"].astype(str)) if "videoId" in vids_selected.columns else None

        def _on_downloaded(audio_file: Path) -> None:
            if not whisper_after_audio:
                return
            try:
                logger.info(f"Running WhisperX transcription for {audio_file.name}")
                _record_whisper_in_progress(
                    transcripts_csv=transcripts_csv,
                    video_id=audio_file.stem,
                    channel_url=channel_url,
                )
                languages_hint = ",".join(preferred_langs) if preferred_langs else None
                if whisper_watchdog_seconds and whisper_watchdog_seconds > 0:
                    _run_whisperx_watchdog(
                        audio_file,
                        output_dir=settings.WHISPER_TRANSCRIPTS_DIR,
                        model=whisper_model,
                        device=whisper_device,
                        compute_type=whisper_compute_type,
                        languages_hint=languages_hint,
                        timeout_seconds=int(whisper_watchdog_seconds),
                    )
                else:
                    from src.pipeline.whisper_transcribe import transcribe_audio_files

                    transcribe_audio_files(
                        [audio_file],
                        output_dir=settings.WHISPER_TRANSCRIPTS_DIR,
                        model_name=whisper_model,
                        device=whisper_device,
                        compute_type=whisper_compute_type,
                        languages_hint=languages_hint,
                        skip_if_exists=True,
                    )
                whisper_json = settings.WHISPER_TRANSCRIPTS_DIR / f"{audio_file.stem}.json"
                if whisper_json.exists():
                    merge_whisperx_json_into_transcripts_csv(
                        transcripts_csv=transcripts_csv,
                        whisper_json=whisper_json,
                        channel_url=channel_url,
                    )
                    if discard_whisper_json:
                        try:
                            whisper_json.unlink()
                        except Exception:
                            pass
            except Exception as e:
                from src.pipeline.whisper_transcribe import WhisperModelUnavailableError
                if isinstance(e, WhisperModelUnavailableError):
                    logger.error(f"WhisperX model unavailable — stopping run: {e}")
                    raise
                msg = str(e)
                logger.error(f"WhisperX failed for {audio_file.name}: {msg}")
                if whisper_fail_mode == "skip":
                    _record_whisper_error(
                        transcripts_csv=transcripts_csv,
                        video_id=audio_file.stem,
                        channel_url=channel_url,
                        error=msg,
                    )
                    return
                raise

        try:
            _, perm_failed = download_audio_from_csv(
                transcripts_csv,
                cookies_file=settings.COOKIES_FILE,
                return_downloaded_files=False,
                on_downloaded=_on_downloaded,
                stop_on_rate_limit=True,
                skip_if_audio_exists=True,
                allowed_video_ids=allowed_ids,
            )
            if perm_failed:
                _record_unavailable(transcripts_csv=transcripts_csv, video_ids=perm_failed)
        except RateLimitedStop as e:
            wait_s = int(getattr(e, "retry_after_seconds", 3600) or 3600)
            wait_s = max(60, min(wait_s, int(sleep_on_rate_limit_seconds)))
            logger.warning(f"[auto] Rate limited. Sleeping {wait_s}s then continuing. Details: {e}")
            time.sleep(wait_s)
            batch_num -= 1  # retry same batch after sleep
            continue

        # Defense-in-depth: merge any JSONs produced so far (even if top-level text is empty).
        if whisper_after_audio:
            try:
                merge_whisperx_jsons_into_transcripts_csv(
                    transcripts_csv=transcripts_csv,
                    whisper_dir=settings.WHISPER_TRANSCRIPTS_DIR,
                    channel_url=channel_url,
                )
            except Exception:
                pass

        remaining, total = _compute_remaining_for_channel(videos_csv=videos_all_csv, transcripts_csv=transcripts_csv)
        logger.info(f"[auto] After batch {batch_num}: remaining={remaining}/{total}")
        if remaining == 0:
            logger.info("All videos processed successfully: transcripts are available for every video (API or WhisperX).")
            break

        if _should_stop_for_stall(remaining, total):
            stop_reason = f"no progress for {stalled_batches} consecutive batches"
            break

    if remaining == 0:
        _export_docs_after_completion(
            transcripts_csv,
            enabled=export_docs,
            max_chars=docs_max_chars if docs_max_chars is not None else settings.TRANSCRIPT_DOCS_MAX_CHARS,
            trigger_chars=docs_trigger_chars,
        )

    if remaining is None:
        logger.info("Pipeline completed")
    elif remaining == 0:
        logger.info(f"Pipeline completed: all {total} videos have transcripts.")
    else:
        logger.warning(
            f"Pipeline stopped early — {stop_reason or 'reason unrecorded'}. "
            f"{remaining}/{total} videos still lack transcripts. "
            "Progress is saved; re-run the same command to continue."
        )


def run_pipeline(
    channel_url: str,
    download_audio: bool = True,
    preferred_langs=None,
    cookies_first: bool = False,
    user_data_dir=None,
    profile=None,
    wait_seconds: int = 45,
    optional_preflight: bool = False,
    strict_preflight: bool = True,
    max_videos: int | None = None,
    whisper_after_audio: bool = True,
    whisper_model: str = "medium",
    whisper_device: str = "cpu",
    whisper_compute_type: str = "float32",
    discard_whisper_json: bool = False,
    whisper_watchdog_seconds: int | None = None,
    export_docs: bool = True,
    docs_max_chars: int | None = None,
    docs_trigger_chars: int | None = None,
):
    whisper_watchdog_seconds = _resolve_whisper_watchdog_seconds(whisper_watchdog_seconds, device=whisper_device)
    if whisper_after_audio:
        _log_whisper_isolation_mode(whisper_watchdog_seconds, device=whisper_device)

    if cookies_first:
        ensure_cookies(settings.COOKIES_FILE, wait_seconds=wait_seconds, user_data_dir=user_data_dir, profile=profile)
        if not cookies_present(settings.COOKIES_FILE):
            msg = (
                f"Cookies are required but not available. "
                f"Tried extracting to {settings.COOKIES_FILE} and failed.\n"
                f"- Ensure you sign in during extraction window (use --wait).\n"
                f"- Optionally pass --user_data_dir and --profile to reuse an existing Chrome session.\n"
                f"- Manual method: see docs/COOKIES_GUIDE.md and save to {settings.COOKIES_FILE}."
            )
            logger.error(msg)
            raise SystemExit(msg)

    # Preflight always runs.
    # - Default: strict (warnings are errors) and fail-fast.
    # - Optional mode: never abort the run; downgrade failures to warnings.
    if optional_preflight:
        run_preflight_optional(channel_url)
    else:
        run_preflight(channel_url, strict=strict_preflight)

    # Preflight: shared outputs can mix across runs/channels. Ask user what to do.
    artifacts = _existing_artifacts()
    action = _prompt_existing_action(channel_url, artifacts)
    resume_mode = action in {"continue", "backup"}
    if action == "delete":
        _delete_existing(artifacts)
    elif action == "backup":
        _backup_existing(channel_url, artifacts)
    elif action == "abort":
        raise SystemExit("Aborted by user (existing run data found).")

    videos_csv = fetch_channel_videos(channel_url)
    # Held before batching narrows videos_csv. The closing summary judges only the
    # batch, which is right for "did this run do its work", but the Markdown export
    # has to judge the whole channel or it would publish a partial corpus.
    videos_all_csv = videos_csv
    if max_videos is not None:
        if resume_mode:
            videos_csv = _limit_to_next_unfinished_videos_csv_phase_aware(
                videos_csv,
                settings.TRANSCRIPTS_CSV,
                max_videos=max_videos,
                whisper_enabled=whisper_after_audio,
                audio_dir=settings.AUDIO_DIR,
            )
        else:
            videos_csv = _limit_videos_csv(videos_csv, max_videos=max_videos)

    # If the batcher selected 0 videos, treat this as a no-op and DO NOT mutate outputs.
    try:
        vids_selected = pd.read_csv(videos_csv, dtype=str, keep_default_na=False)
        if vids_selected.empty:
            if not whisper_after_audio:
                logger.warning(
                    f"No eligible videos selected for this phase (selected=0). "
                    "With --no_whisper, we only pick videos that are missing BOTH transcript and audio. "
                    "This usually means all remaining transcript-missing videos already have audio, so this mode can't make progress.\n"
                    "Re-run without --no_whisper to transcribe existing audio."
                )
            else:
                logger.info("No eligible videos selected for this run (selected=0). Nothing to do.")
            logger.info("Pipeline ended: no work selected for this run.")
            return
    except Exception:
        pass

    transcripts_csv = settings.TRANSCRIPTS_CSV
    fetch_transcripts(
        videos_csv,
        transcripts_csv,
        preferred_langs=preferred_langs,
        channel_url=channel_url,
        resume=resume_mode,
    )
    if download_audio:
        def _on_downloaded(audio_file: Path) -> None:
            if not whisper_after_audio:
                return
            logger.info(f"Running WhisperX transcription for {audio_file.name}")
            _record_whisper_in_progress(
                transcripts_csv=transcripts_csv,
                video_id=audio_file.stem,
                channel_url=channel_url,
            )
            languages_hint = ",".join(preferred_langs) if preferred_langs else None
            if whisper_watchdog_seconds and whisper_watchdog_seconds > 0:
                _run_whisperx_watchdog(
                    audio_file,
                    output_dir=settings.WHISPER_TRANSCRIPTS_DIR,
                    model=whisper_model,
                    device=whisper_device,
                    compute_type=whisper_compute_type,
                    languages_hint=languages_hint,
                    timeout_seconds=int(whisper_watchdog_seconds),
                )
            else:
                from src.pipeline.whisper_transcribe import transcribe_audio_files

                transcribe_audio_files(
                    [audio_file],
                    output_dir=settings.WHISPER_TRANSCRIPTS_DIR,
                    model_name=whisper_model,
                    device=whisper_device,
                    compute_type=whisper_compute_type,
                    languages_hint=languages_hint,
                    skip_if_exists=True,
                )
            whisper_json = settings.WHISPER_TRANSCRIPTS_DIR / f"{audio_file.stem}.json"
            if whisper_json.exists():
                merge_whisperx_json_into_transcripts_csv(
                    transcripts_csv=transcripts_csv,
                    whisper_json=whisper_json,
                    channel_url=channel_url,
                )
                if discard_whisper_json:
                    try:
                        whisper_json.unlink()
                    except Exception:
                        pass

        try:
            vids = pd.read_csv(videos_csv, dtype=str, keep_default_na=False)
            allowed_ids = set(vids["videoId"].astype(str)) if "videoId" in vids.columns else None
            _, perm_failed = download_audio_from_csv(
                transcripts_csv,
                cookies_file=settings.COOKIES_FILE,
                return_downloaded_files=False,
                on_downloaded=_on_downloaded,
                stop_on_rate_limit=True,
                skip_if_audio_exists=resume_mode,
                allowed_video_ids=allowed_ids,
            )
            if perm_failed:
                _record_unavailable(transcripts_csv=transcripts_csv, video_ids=perm_failed)
        except RateLimitedStop as e:
            mins = max(1, int(e.retry_after_seconds // 60))
            raise SystemExit(
                f"Work not completed due to YouTube rate limiting. Progress saved. Repeat after ~{mins} minutes.\n"
                f"Details: {e}"
            )
        except Exception as e:
            # WhisperX or merge errors should stop early (otherwise we'd keep downloading without producing transcripts).
            raise SystemExit(
                "Work not completed due to WhisperX/transcription failure. "
                "Progress saved (downloads/logs). Fix WhisperX or rerun with --no_whisper.\n"
                f"Details: {e}"
            )

    # End-of-run summary. The closing line has to state the shortfall: "Pipeline completed"
    # on its own reads as "all done" and hides the fact that videos were left behind.
    outstanding: tuple[int, int] | None = None
    try:
        vids = pd.read_csv(videos_csv, dtype=str, keep_default_na=False)
        target_ids = set(vids["videoId"].astype(str)) if "videoId" in vids.columns else set()
        tx = pd.read_csv(transcripts_csv, dtype=str, keep_default_na=False)
        done = set(tx[tx["status"].isin(["transcript_available", "whisperx_available"]) & tx["transcript"].astype(str).str.strip().ne("")]["videoId"].astype(str))
        remaining = sorted(target_ids - done)
        if not remaining:
            logger.info("All videos processed successfully: transcripts are available for every video (API or WhisperX).")
        else:
            outstanding = (len(remaining), len(target_ids))
            if not whisper_after_audio:
                logger.warning(
                    "WhisperX is disabled (--no_whisper), so an audio-only run cannot complete "
                    "transcripts. Re-run without --no_whisper to transcribe the downloaded audio."
                )
    except Exception:
        pass

    if outstanding:
        logger.warning(
            f"Pipeline ended with work outstanding: {outstanding[0]}/{outstanding[1]} videos "
            "still lack transcripts. Progress is saved; re-run to continue."
        )
    else:
        channel_remaining, channel_total = _compute_remaining_for_channel(
            videos_csv=videos_all_csv, transcripts_csv=transcripts_csv
        )
        if channel_remaining:
            logger.info(
                f"This run's videos are all transcribed, but {channel_remaining}/{channel_total} "
                "in the channel still are. Skipping the Markdown export until the channel is "
                "complete, so the documents cannot be mistaken for the full corpus."
            )
        else:
            _export_docs_after_completion(
                transcripts_csv,
                enabled=export_docs,
                max_chars=docs_max_chars if docs_max_chars is not None else settings.TRANSCRIPT_DOCS_MAX_CHARS,
                trigger_chars=docs_trigger_chars,
            )
        logger.info("Pipeline completed")


def main():
    parser = argparse.ArgumentParser(description="YouTube pipeline: videos -> transcripts -> audio")
    parser.add_argument('--channel_url', required=True)
    parser.add_argument('--no_audio', action='store_true', help='Skip audio download')
    parser.add_argument('--langs', default=None, help='Comma-separated preferred transcript languages')
    parser.add_argument('--cookies_first', action='store_true', help='Run cookies extractor step before pipeline')
    parser.add_argument('--wait', type=int, default=45, help='Seconds to wait for cookies extractor sign-in')
    parser.add_argument('--user_data_dir', type=str, default=None, help='Chrome user data dir for extractor')
    parser.add_argument('--profile', type=str, default=None, help='Chrome profile directory for extractor (e.g., Default)')
    parser.add_argument('--optional_preflight', action='store_true', help='Do not abort on preflight failures (downgrade to warnings)')
    parser.add_argument('--lenient_preflight', action='store_true', help='Do not treat preflight warnings as errors')
    parser.add_argument('--max_videos', type=int, default=None, help='Limit processing to first N videos (use 1 for a quick test run)')
    parser.add_argument('--first_video_only', action='store_true', help='Shortcut for --max_videos 1')
    parser.add_argument('--auto', action='store_true', help='Automatically run batches until the channel is complete (uses --max_videos as batch size)')
    parser.add_argument('--auto_max_batches', type=int, default=0, help='Stop auto mode after N batches (0 = unlimited)')
    parser.add_argument('--auto_sleep_on_rate_limit_seconds', type=int, default=3600, help='Max sleep time on rate limit in auto mode (seconds)')
    parser.add_argument('--auto_max_stalled_batches', type=int, default=3, help='Stop auto mode after N consecutive batches that clear no videos (0 = never stop)')
    parser.add_argument('--whisper_fail_mode', choices=['stop', 'skip'], default='stop', help='On WhisperX failure: stop the run or mark error and continue (auto mode defaults to skip)')
    parser.add_argument('--no_whisper', action='store_true', help='Do not run WhisperX after downloading audio')
    parser.add_argument('--whisper_model', type=str, default="medium", help='WhisperX model name (default: medium)')
    parser.add_argument('--whisper_device', type=str, default="cpu", help="WhisperX device: cpu or cuda (default: cpu)")
    parser.add_argument('--whisper_compute_type', type=str, default="float32", help="WhisperX compute type (default: float32)")
    parser.add_argument('--discard_whisper_json', action='store_true', help='Delete WhisperX JSON files after merging into transcripts.csv')
    parser.add_argument(
        '--whisper_watchdog_seconds',
        type=int,
        default=None,
        help=(
            'Hard timeout for WhisperX per-audio transcription, which also isolates each file '
            'in its own process. Defaults to WHISPER_CPU_WATCHDOG_SECONDS on CPU (bounds memory) '
            'and to disabled on cuda/mps. Pass 0 to force in-process transcription.'
        ),
    )
    parser.add_argument(
        '--no_docs',
        action='store_true',
        help=(
            'Skip the readable Markdown export at the end of a complete run. By default a '
            'finished run exports transcripts to Markdown documents when the CSV has cells '
            f'above the {EXCEL_MAX_CELL_CHARS:,}-character spreadsheet limit '
            'or is too large to paste into an AI chat in one piece.'
        ),
    )
    parser.add_argument(
        '--docs_max_chars',
        type=int,
        default=None,
        help=(
            'Characters per exported Markdown document '
            f'(default TRANSCRIPT_DOCS_MAX_CHARS, currently {settings.TRANSCRIPT_DOCS_MAX_CHARS:,}). '
            'Transcripts are never split, so documents come out near this size, not exactly on it.'
        ),
    )
    parser.add_argument(
        '--docs_trigger_chars',
        type=int,
        default=None,
        help=(
            'Total transcript characters above which the export runs (defaults to --docs_max_chars). '
            'An over-limit cell triggers the export regardless of this value.'
        ),
    )
    args = parser.parse_args()
    preferred_langs = [l.strip() for l in args.langs.split(',')] if args.langs else None
    max_videos = 1 if args.first_video_only else args.max_videos
    whisper_fail_mode = args.whisper_fail_mode
    if args.auto and whisper_fail_mode == "stop":
        whisper_fail_mode = "skip"

    with _keep_awake(), _pipeline_lock():
        if args.auto:
            run_pipeline_auto(
                args.channel_url,
                batch_size=max_videos or 20,
                max_batches=args.auto_max_batches,
                sleep_on_rate_limit_seconds=args.auto_sleep_on_rate_limit_seconds,
                max_stalled_batches=args.auto_max_stalled_batches,
                download_audio=not args.no_audio,
                preferred_langs=preferred_langs,
                cookies_first=args.cookies_first,
                user_data_dir=Path(args.user_data_dir) if args.user_data_dir else None,
                profile=args.profile,
                wait_seconds=args.wait,
                optional_preflight=args.optional_preflight,
                strict_preflight=not args.lenient_preflight,
                whisper_after_audio=not args.no_whisper,
                whisper_model=args.whisper_model,
                whisper_device=args.whisper_device,
                whisper_compute_type=args.whisper_compute_type,
                discard_whisper_json=args.discard_whisper_json,
                whisper_fail_mode=whisper_fail_mode,
            whisper_watchdog_seconds=args.whisper_watchdog_seconds,
                export_docs=not args.no_docs,
                docs_max_chars=args.docs_max_chars,
                docs_trigger_chars=args.docs_trigger_chars,
            )
        else:
            run_pipeline(
                args.channel_url,
                download_audio=not args.no_audio,
                preferred_langs=preferred_langs,
                cookies_first=args.cookies_first,
                user_data_dir=Path(args.user_data_dir) if args.user_data_dir else None,
                profile=args.profile,
                wait_seconds=args.wait,
                optional_preflight=args.optional_preflight,
                strict_preflight=not args.lenient_preflight,
                max_videos=max_videos,
                whisper_after_audio=not args.no_whisper,
                whisper_model=args.whisper_model,
                whisper_device=args.whisper_device,
                whisper_compute_type=args.whisper_compute_type,
                discard_whisper_json=args.discard_whisper_json,
            whisper_watchdog_seconds=args.whisper_watchdog_seconds,
                export_docs=not args.no_docs,
                docs_max_chars=args.docs_max_chars,
                docs_trigger_chars=args.docs_trigger_chars,
            )

if __name__ == '__main__':
    main()
