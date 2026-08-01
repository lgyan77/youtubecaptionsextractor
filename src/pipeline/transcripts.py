from pathlib import Path
import time
import pandas as pd
from youtube_transcript_api import (
    YouTubeTranscriptApi,
    NoTranscriptFound,
    IpBlocked,
    RequestBlocked,
    PoTokenRequired,
    YouTubeRequestFailed,
)
from src.config.settings import TRANSCRIPTS_CSV
from src.utils.io import write_csv_with_backup
from src.utils.logging import get_logger
from src.pipeline.transcripts_merge import channel_handle_from_url

logger = get_logger(__name__)

_EXC_SUMMARY: dict[type, str] = {
    IpBlocked: "IP blocked by YouTube",
    RequestBlocked: "request blocked by YouTube",
    PoTokenRequired: "PoToken required (bot detection)",
}

def _short_exc(e: Exception, max_len: int = 220) -> str:
    summary = _EXC_SUMMARY.get(type(e))
    if summary:
        return summary
    msg = str(e).strip()
    if not msg:
        return type(e).__name__
    first_line = msg.splitlines()[0].strip()
    if len(first_line) > max_len:
        return first_line[: max_len - 1] + "…"
    return first_line


def _snippet_text(snippet) -> str:
    # youtube-transcript-api versions differ:
    # - older versions returned list[dict] with {'text': ...}
    # - v1.2.x returns FetchedTranscriptSnippet dataclass with .text
    if isinstance(snippet, dict):
        return snippet.get("text", "") or ""
    return getattr(snippet, "text", "") or ""


def fetch_transcripts(
    input_csv: Path,
    output_csv: Path = TRANSCRIPTS_CSV,
    preferred_langs=None,
    *,
    channel_url: str | None = None,
    resume: bool = True,
    api_state: dict | None = None,
) -> Path:
    input_csv = Path(input_csv)
    output_csv = Path(output_csv)
    if not input_csv.exists():
        raise FileNotFoundError(f"Input CSV not found: {input_csv}")

    df = pd.read_csv(input_csv, dtype=str, keep_default_na=False)
    if df.empty:
        logger.warning(f"{input_csv} empty – nothing to process")
        # IMPORTANT: do not overwrite an existing transcripts.csv with an empty file.
        # This can happen in resume mode when the phase-aware batcher selects 0 videos.
        if output_csv.exists() and output_csv.stat().st_size > 0:
            return output_csv
        write_csv_with_backup(pd.DataFrame(columns=["videoId", "video_url", "transcript", "status"]), output_csv)
        return output_csv

    if 'videoId' not in df.columns:
        raise ValueError("Input CSV must contain 'videoId'")

    logger.info(f"Processing {len(df)} videos for transcripts")

    ch = channel_handle_from_url(channel_url or "")

    # Load existing CSV (if any) so reruns can skip already completed work.
    if output_csv.exists() and output_csv.stat().st_size > 0:
        out_df = pd.read_csv(output_csv, dtype=str, keep_default_na=False)
    else:
        out_df = pd.DataFrame(columns=["videoId", "video_url", "transcript", "status"])

    # Ensure required columns exist; preserve extras.
    for col in ["videoId", "video_url", "transcript", "status"]:
        if col not in out_df.columns:
            out_df[col] = ""
    for col in ["channel_handle", "transcript_source", "whisper_json", "audio_file"]:
        if col not in out_df.columns:
            out_df[col] = ""

    # Make all columns string to avoid NaN/float inference.
    for col in out_df.columns:
        out_df[col] = out_df[col].astype(str)

    out_idx = out_df.set_index("videoId", drop=False)

    # youtube-transcript-api v1.x uses an instance API (e.g., YouTubeTranscriptApi().list(video_id))
    # rather than the older classmethod-style API (e.g., YouTubeTranscriptApi.list_transcripts(video_id)).
    ytt_api = YouTubeTranscriptApi()

    API_BLOCK_COOLDOWN_BASE_S = 30 * 60
    API_BLOCK_COOLDOWN_MAX_S = 6 * 60 * 60

    # Allow callers (notably --auto mode) to share API health state across batches.
    api_state = api_state if isinstance(api_state, dict) else None
    now = time.time()
    disabled_until = float(api_state.get("disabled_until", 0.0)) if api_state is not None else 0.0
    api_disabled_reason: str | None = (
        (str(api_state.get("disabled_reason", "")).strip() or None) if api_state is not None else None
    )

    api_enabled = disabled_until <= now
    consecutive_api_errors = 0
    global_block_errors = (IpBlocked, RequestBlocked, PoTokenRequired)
    if not api_enabled:
        wait_s = int(max(0.0, disabled_until - now))
        logger.warning(
            "Transcript API temporarily disabled (cooldown active, %ss remaining). Reason: %s",
            wait_s,
            api_disabled_reason or "unknown",
        )

    batch_ids = [str(v) for v in df["videoId"].astype(str).tolist()]

    for _, row in df.iterrows():
        video_id = row['videoId']
        video_url = f"https://www.youtube.com/watch?v={video_id}"
        languages_field = row.get('languages', '')
        langs = preferred_langs or ([l.strip() for l in languages_field.split(',')] if languages_field else ['en'])

        existing = out_idx.loc[video_id] if video_id in out_idx.index else None
        if resume and existing is not None:
            existing_status = str(existing.get("status", ""))
            existing_text = str(existing.get("transcript", "")).strip()
            if existing_status in {"transcript_available", "whisperx_available"} and existing_text:
                continue

        full_transcript = ""
        status = "no_transcript"
        transcript_source = ""

        try:
            if not api_enabled:
                status = "api_disabled"
                logger.warning(f"{video_id}: transcript skipped (API disabled: {api_disabled_reason or 'unknown'})")
                # Do not overwrite an already-completed whisperx or API transcript.
                if video_id in out_idx.index:
                    existing_status = str(out_idx.at[video_id, "status"])
                    existing_text = str(out_idx.at[video_id, "transcript"]).strip()
                    if (existing_status in {"transcript_available", "whisperx_available"} and existing_text) or existing_status in {"whisperx_empty", "unavailable"}:
                        continue
                # update row and skip further API calls
                if video_id in out_idx.index:
                    out_idx.at[video_id, "video_url"] = out_idx.at[video_id, "video_url"] or video_url
                    out_idx.at[video_id, "status"] = status
                    out_idx.at[video_id, "channel_handle"] = out_idx.at[video_id, "channel_handle"] or ch
                else:
                    out_idx.loc[video_id] = {
                        **{c: "" for c in out_df.columns},
                        "videoId": video_id,
                        "video_url": video_url,
                        "transcript": "",
                        "status": status,
                        "channel_handle": ch,
                        "transcript_source": "",
                    }
                continue

            transcript_list = ytt_api.list(video_id)
            transcript = None
            # generated transcripts first
            for lang in langs:
                try:
                    transcript = transcript_list.find_generated_transcript([lang])
                    break
                except NoTranscriptFound:
                    continue
            if not transcript:
                try:
                    transcript = transcript_list.find_transcript(langs)
                except NoTranscriptFound:
                    transcript = None
            if transcript:
                fetched = transcript.fetch()
                full_transcript = ' '.join(_snippet_text(seg) for seg in fetched)
                status = 'transcript_available'
                transcript_source = "api"
                consecutive_api_errors = 0
                logger.info(f"{video_id}: transcript_available lang={transcript.language_code} chars={len(full_transcript)}")
            else:
                consecutive_api_errors = 0
                logger.info(f"{video_id}: no_transcript")
        except global_block_errors as e:
            api_enabled = False
            api_disabled_reason = f"{type(e).__name__}: {_short_exc(e)}"
            status = "api_blocked"
            logger.error(f"{video_id}: transcript API blocked ({api_disabled_reason}); disabling transcript API for remaining videos")
            if api_state is not None:
                prior = float(api_state.get("cooldown_s", 0.0) or 0.0)
                next_cd = prior if prior > 0 else float(API_BLOCK_COOLDOWN_BASE_S)
                next_cd = min(API_BLOCK_COOLDOWN_MAX_S, max(float(API_BLOCK_COOLDOWN_BASE_S), next_cd))
                api_state["cooldown_s"] = min(API_BLOCK_COOLDOWN_MAX_S, next_cd * 2.0)
                api_state["disabled_until"] = time.time() + next_cd
                api_state["disabled_reason"] = api_disabled_reason
        except YouTubeRequestFailed as e:
            consecutive_api_errors += 1
            status = "transcript_request_failed"
            logger.error(f"{video_id}: transcript request failed (#{consecutive_api_errors}): {_short_exc(e)}")
            if consecutive_api_errors >= 5:
                api_enabled = False
                api_disabled_reason = f"too_many_request_failures({consecutive_api_errors})"
                logger.error("Too many transcript API request failures; disabling transcript API for remaining videos")
                if api_state is not None:
                    api_state["disabled_until"] = time.time() + float(API_BLOCK_COOLDOWN_BASE_S)
                    api_state["disabled_reason"] = api_disabled_reason
        except Exception as e:
            consecutive_api_errors += 1
            status = "transcript_error"
            logger.error(f"{video_id}: transcript error (#{consecutive_api_errors}): {_short_exc(e)}")
            if consecutive_api_errors >= 10:
                api_enabled = False
                api_disabled_reason = f"too_many_errors({consecutive_api_errors})"
                logger.error("Too many transcript API errors; disabling transcript API for remaining videos")
                if api_state is not None:
                    api_state["disabled_until"] = time.time() + float(API_BLOCK_COOLDOWN_BASE_S)
                    api_state["disabled_reason"] = api_disabled_reason

        if video_id in out_idx.index:
            out_idx.at[video_id, "video_url"] = out_idx.at[video_id, "video_url"] or video_url
            if full_transcript.strip():
                out_idx.at[video_id, "transcript"] = full_transcript.strip()
            out_idx.at[video_id, "status"] = status
            out_idx.at[video_id, "channel_handle"] = out_idx.at[video_id, "channel_handle"] or ch
            if transcript_source:
                out_idx.at[video_id, "transcript_source"] = transcript_source
        else:
            out_idx.loc[video_id] = {
                **{c: "" for c in out_df.columns},
                "videoId": video_id,
                "video_url": video_url,
                "transcript": full_transcript.strip(),
                "status": status,
                "channel_handle": ch,
                "transcript_source": transcript_source,
            }

    out_df2 = out_idx.reset_index(drop=True)
    write_csv_with_backup(out_df2, output_csv)
    try:
        batch = out_df2[out_df2["videoId"].astype(str).isin(batch_ids)]
        logger.info(
            "Transcript batch summary: "
            f"available={(batch['status']=='transcript_available').sum()} "
            f"whisper={(batch['status']=='whisperx_available').sum()} "
            f"none={(batch['status']=='no_transcript').sum()} "
            f"blocked={(batch['status']=='api_blocked').sum()} "
            f"disabled={(batch['status']=='api_disabled').sum()} "
            f"errors={(batch['status'].isin(['transcript_error','transcript_request_failed'])).sum()}"
        )
    except Exception:
        pass
    logger.info(
        "Transcript summary: "
        f"available={(out_df2['status']=='transcript_available').sum()} "
        f"whisper={(out_df2['status']=='whisperx_available').sum()} "
        f"none={(out_df2['status']=='no_transcript').sum()} "
        f"blocked={(out_df2['status']=='api_blocked').sum()} "
        f"disabled={(out_df2['status']=='api_disabled').sum()} "
        f"errors={(out_df2['status'].isin(['transcript_error','transcript_request_failed'])).sum()}"
    )
    return output_csv

