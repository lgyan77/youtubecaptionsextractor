"""
Tests for the closing line of a single-batch run.

It used to log "Pipeline completed" unconditionally, so a run that left 150 of 327 videos
without transcripts still signed off as if it had finished. The summary now has to state
the shortfall.
"""

import sys
import pathlib

sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))

import pandas as pd
import pytest

from src.pipeline import pipeline


@pytest.fixture
def summary_harness(monkeypatch, tmp_path):
    """Run run_pipeline against a fixed 2-video channel with no network or audio work."""
    monkeypatch.setattr(pipeline, "run_preflight_optional", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "_existing_artifacts", lambda: {})
    monkeypatch.setattr(pipeline, "_prompt_existing_action", lambda *a, **k: "continue")
    monkeypatch.setattr(pipeline, "fetch_transcripts", lambda *a, **k: None)

    videos_csv = tmp_path / "videos.csv"
    pd.DataFrame({"videoId": ["A", "B"], "title": ["t1", "t2"]}).to_csv(videos_csv, index=False)
    monkeypatch.setattr(pipeline, "fetch_channel_videos", lambda *a, **k: videos_csv)

    transcripts_csv = tmp_path / "transcripts.csv"
    monkeypatch.setattr(pipeline.settings, "TRANSCRIPTS_CSV", transcripts_csv)

    def run(done_ids):
        rows = [
            {"videoId": vid, "status": "transcript_available", "transcript": "text"}
            for vid in done_ids
        ]
        pd.DataFrame(rows, columns=["videoId", "status", "transcript"]).to_csv(
            transcripts_csv, index=False
        )
        pipeline.run_pipeline(
            channel_url="https://www.youtube.com/channel/UC_FAKE",
            optional_preflight=True,
            download_audio=False,
            whisper_after_audio=True,
        )

    return run


def test_outstanding_work_is_named_instead_of_completion(summary_harness, caplog):
    with caplog.at_level("INFO"):
        summary_harness(done_ids=["A"])

    assert "Pipeline ended with work outstanding: 1/2 videos still lack transcripts" in caplog.text
    assert "Pipeline completed" not in caplog.text


def test_finished_run_reports_completion(summary_harness, caplog):
    with caplog.at_level("INFO"):
        summary_harness(done_ids=["A", "B"])

    assert "Pipeline completed" in caplog.text
    assert "work outstanding" not in caplog.text
