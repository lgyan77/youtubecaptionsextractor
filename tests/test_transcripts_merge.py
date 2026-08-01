import sys
import pathlib

sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))

import json
from pathlib import Path

import pandas as pd

from src.pipeline.transcripts_merge import merge_whisperx_jsons_into_transcripts_csv


def test_merge_whisperx_updates_existing_row(tmp_path: Path):
    transcripts_csv = tmp_path / "transcripts.csv"
    whisper_dir = tmp_path / "whisper"
    whisper_dir.mkdir()

    # Existing row: no transcript yet
    pd.DataFrame(
        [
            {
                "videoId": "VID123",
                "video_url": "https://www.youtube.com/watch?v=VID123",
                "transcript": "",
                "status": "no_transcript",
            }
        ]
    ).to_csv(transcripts_csv, index=False)

    (whisper_dir / "VID123.json").write_text(json.dumps({"text": "hello world"}), encoding="utf-8")

    stats = merge_whisperx_jsons_into_transcripts_csv(
        transcripts_csv=transcripts_csv,
        whisper_dir=whisper_dir,
        channel_url="https://www.youtube.com/@example",
    )

    out = pd.read_csv(transcripts_csv)
    assert stats.updated_rows == 1
    assert out.loc[0, "transcript"] == "hello world"
    assert out.loc[0, "status"] == "whisperx_available"
    assert out.loc[0, "channel_handle"] == "@example"
    assert out.loc[0, "transcript_source"] == "whisperx"


def test_merge_whisperx_does_not_override_api_transcript(tmp_path: Path):
    transcripts_csv = tmp_path / "transcripts.csv"
    whisper_dir = tmp_path / "whisper"
    whisper_dir.mkdir()

    pd.DataFrame(
        [
            {
                "videoId": "VID123",
                "video_url": "https://www.youtube.com/watch?v=VID123",
                "transcript": "api text",
                "status": "transcript_available",
            }
        ]
    ).to_csv(transcripts_csv, index=False)

    (whisper_dir / "VID123.json").write_text(json.dumps({"text": "whisper text"}), encoding="utf-8")

    merge_whisperx_jsons_into_transcripts_csv(
        transcripts_csv=transcripts_csv,
        whisper_dir=whisper_dir,
        channel_url="https://www.youtube.com/@example",
    )

    out = pd.read_csv(transcripts_csv)
    assert out.loc[0, "transcript"] == "api text"
    assert out.loc[0, "status"] == "transcript_available"

