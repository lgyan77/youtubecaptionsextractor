"""
Tests for the Markdown export that closes a completed run.

The export must fire only when every video has a transcript. Exporting from a
partial CSV would produce documents that look like the finished corpus while
silently missing videos, which is worse than not exporting at all.

It also must not be able to fail the run. Transcription is the expensive part
and it is already saved by the time the export runs, so a fault here is a
warning and a re-run instruction, never a failure.
"""

import pathlib
import sys

sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))

import pandas as pd
import pytest

from src.pipeline import pipeline


@pytest.fixture
def harness(monkeypatch, tmp_path):
    """Run run_pipeline over a fixed 2-video channel with no network or audio work."""
    monkeypatch.setattr(pipeline, "run_preflight_optional", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "_existing_artifacts", lambda: {})
    monkeypatch.setattr(pipeline, "_prompt_existing_action", lambda *a, **k: "continue")
    monkeypatch.setattr(pipeline, "fetch_transcripts", lambda *a, **k: None)

    videos_csv = tmp_path / "videos.csv"
    pd.DataFrame({"videoId": ["A", "B"], "title": ["t1", "t2"]}).to_csv(videos_csv, index=False)
    monkeypatch.setattr(pipeline, "fetch_channel_videos", lambda *a, **k: videos_csv)

    transcripts_csv = tmp_path / "transcripts.csv"
    monkeypatch.setattr(pipeline.settings, "TRANSCRIPTS_CSV", transcripts_csv)

    calls = []

    def spy(csv_path, **kwargs):
        calls.append({"csv_path": csv_path, **kwargs})
        return []

    monkeypatch.setattr(pipeline, "export_if_needed", spy)

    def run(done_ids, **kwargs):
        rows = [
            {"videoId": vid, "status": "transcript_available", "transcript": "Some words."}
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
            **kwargs,
        )
        return calls

    run.transcripts_csv = transcripts_csv
    return run


def test_complete_run_exports(harness, caplog):
    with caplog.at_level("INFO"):
        calls = harness(done_ids=["A", "B"])

    assert len(calls) == 1
    assert calls[0]["csv_path"] == harness.transcripts_csv
    assert "Pipeline completed" in caplog.text


def test_incomplete_run_does_not_export(harness, caplog):
    with caplog.at_level("INFO"):
        calls = harness(done_ids=["A"])

    assert calls == []
    assert "work outstanding" in caplog.text


def test_export_can_be_switched_off(harness):
    assert harness(done_ids=["A", "B"], export_docs=False) == []


def test_document_size_is_passed_through(harness):
    calls = harness(done_ids=["A", "B"], docs_max_chars=123_456, docs_trigger_chars=99)

    assert calls[0]["max_chars"] == 123_456
    assert calls[0]["trigger_chars"] == 99


def test_document_size_defaults_to_settings(harness, monkeypatch):
    monkeypatch.setattr(pipeline.settings, "TRANSCRIPT_DOCS_MAX_CHARS", 777_000)

    calls = harness(done_ids=["A", "B"])

    assert calls[0]["max_chars"] == 777_000
    assert calls[0]["trigger_chars"] is None


def test_finished_batch_does_not_export_while_the_channel_is_incomplete(
    monkeypatch, tmp_path, caplog
):
    """A --max_videos batch reports completion for its own slice only.

    Reusing that signal alone let a 2-of-5 run publish documents that looked like
    the whole channel, so the export is gated on the channel instead.
    """
    monkeypatch.setattr(pipeline, "run_preflight_optional", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "_existing_artifacts", lambda: {})
    monkeypatch.setattr(pipeline, "_prompt_existing_action", lambda *a, **k: "continue")

    videos_csv = tmp_path / "videos.csv"
    pd.DataFrame({"videoId": list("ABCDE"), "title": [f"t{i}" for i in range(5)]}).to_csv(
        videos_csv, index=False
    )
    monkeypatch.setattr(pipeline, "fetch_channel_videos", lambda *a, **k: videos_csv)

    transcripts_csv = tmp_path / "transcripts.csv"
    pd.DataFrame(columns=["videoId", "status", "transcript"]).to_csv(transcripts_csv, index=False)
    monkeypatch.setattr(pipeline.settings, "TRANSCRIPTS_CSV", transcripts_csv)

    def transcribe_the_batch(selected_csv, target_csv, *a, **k):
        selected = pd.read_csv(selected_csv, dtype=str)
        existing = pd.read_csv(target_csv, dtype=str, keep_default_na=False)
        fresh = pd.DataFrame(
            [
                {"videoId": v, "status": "transcript_available", "transcript": "Words here."}
                for v in selected["videoId"]
            ]
        )
        pd.concat([existing, fresh]).to_csv(target_csv, index=False)

    monkeypatch.setattr(pipeline, "fetch_transcripts", transcribe_the_batch)

    calls = []
    monkeypatch.setattr(pipeline, "export_if_needed", lambda p, **k: calls.append(p) or [])

    def run_batch():
        pipeline.run_pipeline(
            channel_url="https://www.youtube.com/channel/UC_FAKE",
            optional_preflight=True,
            download_audio=False,
            whisper_after_audio=True,
            max_videos=2,
        )

    with caplog.at_level("INFO"):
        run_batch()
    assert calls == [], "a 2-of-5 batch must not export"
    assert "3/5 in the channel still are" in caplog.text
    assert "Pipeline completed" in caplog.text

    run_batch()
    assert calls == [], "4 of 5 transcribed is still incomplete"

    # Final batch clears the channel, so the export runs once.
    run_batch()
    assert len(calls) == 1
    assert len(pd.read_csv(transcripts_csv, dtype=str)) == 5


def test_export_failure_warns_but_the_run_still_completes(harness, monkeypatch, caplog):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(pipeline, "export_if_needed", boom)

    with caplog.at_level("INFO"):
        harness(done_ids=["A", "B"])

    assert "the Markdown export failed: disk full" in caplog.text
    assert "python -m src.pipeline.export_transcript_docs" in caplog.text
    assert "Pipeline completed" in caplog.text
