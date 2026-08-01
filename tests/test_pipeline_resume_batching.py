import sys
import pathlib

sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))

from pathlib import Path
import pandas as pd

from src.pipeline import pipeline


def test_resume_batching_picks_next_unfinished(tmp_path: Path):
    videos_csv = tmp_path / "videos.csv"
    pd.DataFrame({"videoId": ["A", "B", "C"], "title": ["t1", "t2", "t3"]}).to_csv(videos_csv, index=False)

    transcripts_csv = tmp_path / "transcripts.csv"
    pd.DataFrame(
        [
            {"videoId": "A", "video_url": "uA", "transcript": "api", "status": "transcript_available"},
            {"videoId": "B", "video_url": "uB", "transcript": "", "status": "no_transcript"},
        ]
    ).to_csv(transcripts_csv, index=False)

    out = pipeline._limit_to_next_unfinished_videos_csv_phase_aware(
        videos_csv,
        transcripts_csv,
        max_videos=1,
        whisper_enabled=True,
        audio_dir=tmp_path / "audio",
    )
    df = pd.read_csv(out, dtype=str, keep_default_na=False)
    assert list(df["videoId"]) == ["B"]


def test_resume_batching_no_whisper_skips_audio_existing(tmp_path: Path):
    videos_csv = tmp_path / "videos.csv"
    pd.DataFrame({"videoId": ["A", "B", "C"], "title": ["t1", "t2", "t3"]}).to_csv(videos_csv, index=False)

    transcripts_csv = tmp_path / "transcripts.csv"
    pd.DataFrame(
        [
            {"videoId": "A", "video_url": "uA", "transcript": "api", "status": "transcript_available"},
            {"videoId": "B", "video_url": "uB", "transcript": "", "status": "api_disabled"},
        ]
    ).to_csv(transcripts_csv, index=False)

    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    (audio_dir / "B.webm").write_bytes(b"audio")

    out = pipeline._limit_to_next_unfinished_videos_csv_phase_aware(
        videos_csv,
        transcripts_csv,
        max_videos=1,
        whisper_enabled=False,
        audio_dir=audio_dir,
    )
    df = pd.read_csv(out, dtype=str, keep_default_na=False)
    assert list(df["videoId"]) == ["C"]

