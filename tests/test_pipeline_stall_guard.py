"""
Tests for the auto-mode no-progress guard.

Without it, a batch whose videos can never succeed is re-selected forever: the loop only
exited on remaining==0, so three blocked videos kept it running indefinitely and hammering
YouTube. The guard keys off "remaining did not fall", which is an objective fact and so
cannot false-alarm on a healthy run.
"""

import sys
import pathlib

sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))

import pandas as pd
import pytest

from src.pipeline import pipeline


@pytest.fixture
def auto_harness(monkeypatch, tmp_path):
    """
    Neutralise everything around the batching loop so only its control flow is exercised.

    Returns a helper that runs auto mode against a scripted sequence of remaining counts.
    """
    videos_csv = tmp_path / "videos.csv"
    pd.DataFrame({"videoId": ["A"], "title": ["t"]}).to_csv(videos_csv, index=False)

    batch_csv = tmp_path / "batch.csv"
    pd.DataFrame({"videoId": ["A"], "title": ["t"]}).to_csv(batch_csv, index=False)

    monkeypatch.setattr(pipeline, "run_preflight", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "run_preflight_optional", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "_existing_artifacts", lambda: {})
    monkeypatch.setattr(pipeline, "_prompt_existing_action", lambda *a, **k: "continue")
    monkeypatch.setattr(pipeline, "fetch_channel_videos", lambda *a, **k: videos_csv)
    monkeypatch.setattr(
        pipeline, "_limit_to_next_unfinished_videos_csv_phase_aware", lambda *a, **k: batch_csv
    )
    monkeypatch.setattr(pipeline, "fetch_transcripts", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "_record_unavailable", lambda *a, **k: None)
    # Default to "network is fine" so the stall diagnosis is deterministic and the suite
    # never performs a real DNS lookup.
    monkeypatch.setattr(pipeline, "_youtube_is_reachable", lambda *a, **k: True)
    monkeypatch.setattr(
        pipeline, "download_audio_from_csv", lambda *a, **k: (tmp_path / "audio", [])
    )

    def run(remaining_sequence, **kwargs):
        """remaining_sequence: remaining count reported after each batch."""
        calls = {"n": 0}

        def fake_remaining(**_kw):
            i = min(calls["n"], len(remaining_sequence) - 1)
            calls["n"] += 1
            return remaining_sequence[i], 10

        monkeypatch.setattr(pipeline, "_compute_remaining_for_channel", fake_remaining)
        pipeline.run_pipeline_auto(
            "https://www.youtube.com/channel/UC_FAKE",
            batch_size=1,
            whisper_after_audio=False,
            optional_preflight=True,
            **kwargs,
        )
        return calls["n"]

    return run


def test_stall_guard_stops_a_loop_that_makes_no_progress(auto_harness, caplog):
    """The bug this fixes: remaining never falls, so the loop would never exit."""
    with caplog.at_level("ERROR"):
        batches = auto_harness([5], max_stalled_batches=3)

    # First batch sets the baseline, then 3 stalls trip the guard.
    assert batches == 4
    assert "Auto mode stopped" in caplog.text
    assert "cleared no videos" in caplog.text


def test_stall_guard_respects_its_threshold(auto_harness):
    batches = auto_harness([5], max_stalled_batches=1)

    assert batches == 2


def test_stall_counter_resets_when_progress_resumes(auto_harness):
    """A slow batch must not accumulate toward the limit once progress returns."""
    # stall, stall, progress, then stalls again until the guard trips.
    batches = auto_harness([5, 5, 5, 4, 4, 4, 4], max_stalled_batches=3)

    assert batches == 7


def test_completed_run_never_trips_the_guard(auto_harness, caplog):
    with caplog.at_level("INFO"):
        batches = auto_harness([3, 2, 1, 0], max_stalled_batches=3)

    assert batches == 4
    assert "Auto mode stopped" not in caplog.text
    assert "All videos processed successfully" in caplog.text


def test_guard_can_be_disabled(auto_harness):
    """max_stalled_batches=0 keeps the old unlimited behaviour, bounded here by max_batches."""
    batches = auto_harness([5], max_stalled_batches=0, max_batches=6)

    assert batches == 7  # 6 batches plus the max_batches exit check


def test_guard_also_covers_the_audio_disabled_path(auto_harness, caplog):
    """That branch has its own `continue`, which used to bypass the guard entirely."""
    with caplog.at_level("ERROR"):
        auto_harness([5], max_stalled_batches=2, download_audio=False)

    assert "Auto mode stopped" in caplog.text


class TestStallDiagnosis:
    """
    A stall caused by an unreachable network looks identical to one caused by a sign-in
    wall, so the message must not send the user off to re-export cookies for a DNS outage.
    """

    def test_names_the_network_when_youtube_does_not_resolve(self, monkeypatch, auto_harness, caplog):
        monkeypatch.setattr(pipeline, "_youtube_is_reachable", lambda *a, **k: False)
        with caplog.at_level("ERROR"):
            auto_harness([5], max_stalled_batches=1)

        assert "network/DNS problem" in caplog.text
        assert "does not resolve" in caplog.text
        assert "verify your cookies" not in caplog.text

    def test_points_at_cookies_when_the_network_is_fine(self, auto_harness, caplog):
        with caplog.at_level("ERROR"):
            auto_harness([5], max_stalled_batches=1)

        assert "verify your cookies" in caplog.text
        assert "network/DNS problem" not in caplog.text


class TestReachabilityProbe:
    def test_resolution_failure_reports_unreachable(self, monkeypatch):
        def boom(*_a, **_k):
            raise OSError("nodename nor servname provided, or not known")

        monkeypatch.setattr(pipeline.socket, "getaddrinfo", boom)
        assert pipeline._youtube_is_reachable() is False

    def test_successful_resolution_reports_reachable(self, monkeypatch):
        monkeypatch.setattr(pipeline.socket, "getaddrinfo", lambda *a, **k: [("addr",)])
        assert pipeline._youtube_is_reachable() is True


class TestClosingSummary:
    def test_early_exit_reports_the_shortfall_instead_of_completion(self, auto_harness, caplog):
        with caplog.at_level("INFO"):
            auto_harness([5], max_stalled_batches=1)

        assert "Pipeline stopped early" in caplog.text
        assert "5/10 videos still lack transcripts" in caplog.text
        assert "no progress for 1 consecutive batches" in caplog.text

    def test_batch_limit_is_named_as_the_reason(self, auto_harness, caplog):
        with caplog.at_level("INFO"):
            auto_harness([5], max_stalled_batches=0, max_batches=2)

        assert "Pipeline stopped early" in caplog.text
        assert "batch limit reached (max_batches=2)" in caplog.text

    def test_finished_run_still_reports_completion(self, auto_harness, caplog):
        with caplog.at_level("INFO"):
            auto_harness([3, 2, 1, 0], max_stalled_batches=3)

        assert "Pipeline completed: all 10 videos have transcripts." in caplog.text
        assert "stopped early" not in caplog.text
