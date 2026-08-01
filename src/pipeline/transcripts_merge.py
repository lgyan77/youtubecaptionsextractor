from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re

import pandas as pd

from src.utils.logging import get_logger

logger = get_logger(__name__)


def channel_handle_from_url(channel_url: str) -> str:
    """
    Returns a stable-ish channel identifier for attribution in exports.
    - https://www.youtube.com/@foo -> @foo
    - @foo -> @foo
    - https://www.youtube.com/channel/UC... -> UC...
    """
    s = (channel_url or "").strip()
    if not s:
        return ""
    if "/@" in s:
        handle = s.split("/@")[1].split("/")[0]
        return "@" + handle.lstrip("@")
    if s.startswith("@"):
        return "@" + s[1:].split("/")[0]
    if "channel/" in s:
        return s.split("channel/")[1].split("/")[0]
    # fallback: safe slug
    s = re.sub(r"[^A-Za-z0-9@._/-]+", "", s)
    return s[:120]


@dataclass(frozen=True)
class MergeStats:
    updated_rows: int
    added_rows: int
    skipped_files: int


def merge_whisperx_json_into_transcripts_csv(
    *,
    transcripts_csv: Path,
    whisper_json: Path,
    channel_url: str,
) -> MergeStats:
    """
    Merge a single WhisperX JSON into the transcripts CSV (more efficient for streaming mode).
    """
    transcripts_csv = Path(transcripts_csv)
    whisper_json = Path(whisper_json)
    if not whisper_json.exists() or whisper_json.suffix.lower() != ".json":
        return MergeStats(updated_rows=0, added_rows=0, skipped_files=1)

    try:
        obj = json.loads(whisper_json.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"Skipping unreadable WhisperX JSON {whisper_json.name}: {e}")
        return MergeStats(updated_rows=0, added_rows=0, skipped_files=1)

    video_id = whisper_json.stem
    text = (obj.get("text") or "").strip()
    if not text:
        # Some WhisperX outputs provide word-level content but leave top-level text empty.
        # Reconstruct a readable transcript from segments.
        segs = obj.get("segments") or []
        words: list[str] = []
        if isinstance(segs, list):
            for seg in segs:
                if not isinstance(seg, dict):
                    continue
                w = (seg.get("word") or seg.get("text") or "").strip()
                if w:
                    words.append(w)
        text = " ".join(words).strip()
    if not text:
        return MergeStats(updated_rows=0, added_rows=0, skipped_files=1)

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
    if "whisper_json" not in df.columns:
        df["whisper_json"] = ""

    for col in df.columns:
        df[col] = df[col].astype(str)

    ch = channel_handle_from_url(channel_url)
    df_idx = df.set_index("videoId", drop=False)

    video_url = f"https://www.youtube.com/watch?v={video_id}"
    if video_id in df_idx.index:
        row = df_idx.loc[video_id]
        if str(row.get("status", "")) == "transcript_available" and str(row.get("transcript", "")).strip():
            return MergeStats(updated_rows=0, added_rows=0, skipped_files=0)
        df_idx.at[video_id, "video_url"] = row.get("video_url") or video_url
        df_idx.at[video_id, "transcript"] = text
        df_idx.at[video_id, "status"] = "whisperx_available"
        df_idx.at[video_id, "channel_handle"] = row.get("channel_handle") or ch
        df_idx.at[video_id, "transcript_source"] = "whisperx"
        df_idx.at[video_id, "whisper_json"] = str(whisper_json)
        out_df = df_idx.reset_index(drop=True)
        out_df.to_csv(transcripts_csv, index=False, encoding="utf-8-sig")
        return MergeStats(updated_rows=1, added_rows=0, skipped_files=0)

    df_idx.loc[video_id] = {
        "videoId": video_id,
        "video_url": video_url,
        "transcript": text,
        "status": "whisperx_available",
        "channel_handle": ch,
        "transcript_source": "whisperx",
        "whisper_json": str(whisper_json),
    }
    out_df = df_idx.reset_index(drop=True)
    out_df.to_csv(transcripts_csv, index=False, encoding="utf-8-sig")
    return MergeStats(updated_rows=0, added_rows=1, skipped_files=0)


def merge_whisperx_jsons_into_transcripts_csv(
    *,
    transcripts_csv: Path,
    whisper_dir: Path,
    channel_url: str,
) -> MergeStats:
    """
    Merge WhisperX JSON outputs (one per video) into the single transcripts CSV.

    - Keeps existing schema, but may add columns: channel_handle, transcript_source, whisper_json
    - Updates rows matching videoId (whisper JSON stem). Adds row if missing.
    """
    transcripts_csv = Path(transcripts_csv)
    whisper_dir = Path(whisper_dir)

    if not whisper_dir.exists():
        return MergeStats(updated_rows=0, added_rows=0, skipped_files=0)

    json_files = sorted([p for p in whisper_dir.iterdir() if p.is_file() and p.suffix.lower() == ".json"])
    if not json_files:
        return MergeStats(updated_rows=0, added_rows=0, skipped_files=0)

    if transcripts_csv.exists() and transcripts_csv.stat().st_size > 0:
        # Use string dtype to avoid NaN/float inference for empty transcript cells.
        df = pd.read_csv(transcripts_csv, dtype=str, keep_default_na=False)
    else:
        df = pd.DataFrame(columns=["videoId", "video_url", "transcript", "status"])

    for col in ["videoId", "video_url", "transcript", "status"]:
        if col not in df.columns:
            df[col] = ""

    # Optional metadata columns (safe additions; keep core columns unchanged)
    if "channel_handle" not in df.columns:
        df["channel_handle"] = ""
    if "transcript_source" not in df.columns:
        df["transcript_source"] = ""
    if "whisper_json" not in df.columns:
        df["whisper_json"] = ""

    ch = channel_handle_from_url(channel_url)
    updated = 0
    added = 0
    skipped = 0

    # Index for fast updates
    # Ensure core columns are string dtype.
    for col in df.columns:
        df[col] = df[col].astype(str)

    df_indexed = df.set_index("videoId", drop=False)

    for jf in json_files:
        video_id = jf.stem
        try:
            obj = json.loads(jf.read_text(encoding="utf-8"))
        except Exception as e:
            skipped += 1
            logger.warning(f"Skipping unreadable WhisperX JSON {jf.name}: {e}")
            continue

        text = (obj.get("text") or "").strip()
        if not text:
            segs = obj.get("segments") or []
            words: list[str] = []
            if isinstance(segs, list):
                for seg in segs:
                    if not isinstance(seg, dict):
                        continue
                    w = (seg.get("word") or seg.get("text") or "").strip()
                    if w:
                        words.append(w)
            text = " ".join(words).strip()
        video_url = f"https://www.youtube.com/watch?v={video_id}"

        if not text:
            # No speech detected — mark as terminal so the pipeline stops re-selecting it.
            if video_id in df_indexed.index:
                existing_status = str(df_indexed.at[video_id, "status"])
                if existing_status not in {"transcript_available", "whisperx_available"}:
                    df_indexed.at[video_id, "status"] = "whisperx_empty"
                    df_indexed.at[video_id, "video_url"] = df_indexed.at[video_id, "video_url"] or video_url
                    df_indexed.at[video_id, "channel_handle"] = ch
            else:
                df_indexed.loc[video_id] = {
                    **{c: "" for c in df_indexed.columns},
                    "videoId": video_id,
                    "video_url": video_url,
                    "status": "whisperx_empty",
                    "channel_handle": ch,
                    "transcript_source": "whisperx",
                    "whisper_json": str(jf),
                }
            skipped += 1
            continue

        if video_id in df_indexed.index:
            # Only fill if transcript isn't already from API
            row = df_indexed.loc[video_id]
            if str(row.get("status", "")) == "transcript_available" and str(row.get("transcript", "")).strip():
                # keep API transcript
                continue
            df_indexed.at[video_id, "video_url"] = row.get("video_url") or video_url
            df_indexed.at[video_id, "transcript"] = text
            df_indexed.at[video_id, "status"] = "whisperx_available"
            df_indexed.at[video_id, "channel_handle"] = ch
            df_indexed.at[video_id, "transcript_source"] = "whisperx"
            df_indexed.at[video_id, "whisper_json"] = str(jf)
            updated += 1
        else:
            df_indexed.loc[video_id] = {
                "videoId": video_id,
                "video_url": video_url,
                "transcript": text,
                "status": "whisperx_available",
                "channel_handle": ch,
                "transcript_source": "whisperx",
                "whisper_json": str(jf),
            }
            added += 1

    out_df = df_indexed.reset_index(drop=True)
    out_df.to_csv(transcripts_csv, index=False, encoding="utf-8-sig")
    logger.info(
        f"Merged WhisperX transcripts into {transcripts_csv}: updated={updated} added={added} skipped={skipped}"
    )
    return MergeStats(updated_rows=updated, added_rows=added, skipped_files=skipped)

