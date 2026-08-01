"""
Tests for how download failures are classified.

Getting this wrong is expensive in one direction: pipeline._record_unavailable writes
status="unavailable", which retires a video from every future run. An expired login must
therefore never be classified as permanent.
"""

import sys
import pathlib

sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))

import pandas as pd

from src.pipeline import audio

# Verbatim yt-dlp output seen when cookies are missing or unauthenticated.
AGE_GATE_ERROR = (
    "ERROR: [youtube] mkbIeHxhg2c: Sign in to confirm your age. This video may be "
    "inappropriate for some users. Use --cookies-from-browser or --cookies for the "
    "authentication."
)


def test_age_gate_is_not_permanent():
    """The regression that matters: an age wall must stay eligible for retry."""
    exc = Exception(AGE_GATE_ERROR)

    assert audio._is_auth_recoverable_failure(exc) is True
    assert audio._is_permanent_failure(exc) is False


def test_bare_age_restricted_wording_is_not_permanent():
    """yt-dlp wording varies; any age phrasing must stay recoverable."""
    exc = Exception("ERROR: [youtube] X: This video is age-restricted and only available on YouTube")

    assert audio._is_permanent_failure(exc) is False


def test_bot_check_is_not_permanent():
    exc = Exception("ERROR: [youtube] X: Sign in to confirm you're not a bot")

    assert audio._is_auth_recoverable_failure(exc) is True
    assert audio._is_permanent_failure(exc) is False


def test_auth_wall_wins_over_permanent_markers():
    """A message carrying both signals must be treated as recoverable, not permanent."""
    exc = Exception("Video unavailable. Sign in to confirm your age.")

    assert audio._is_permanent_failure(exc) is False


def test_genuinely_permanent_failures_still_classified():
    for msg in (
        "ERROR: [youtube] X: Video unavailable",
        "ERROR: [youtube] X: This video is private",
        "ERROR: [youtube] X: This video has been removed by the uploader",
        "ERROR: [youtube] X: This video contains content from Sony, who has blocked it in your country",
        "ERROR: [youtube] X: The account associated with this video has been terminated",
    ):
        assert audio._is_permanent_failure(Exception(msg)) is True, msg


def test_youtube_geo_block_wording_is_permanent():
    """yt-dlp raises this subreason verbatim; the old marker did not match it."""
    exc = Exception(
        "ERROR: [youtube] X: The uploader has not made this video available in your country"
    )

    assert audio._is_permanent_failure(exc) is True


def test_generic_geo_restriction_is_permanent():
    exc = Exception("ERROR: This video is not available from your location due to geo restriction")

    assert audio._is_permanent_failure(exc) is True


def test_private_video_stays_permanent_despite_the_cookies_hint():
    """
    yt-dlp appends its generic "Use --cookies..." login hint to private-video errors, so the
    auth classifier must not key off that hint or these would retry forever.
    """
    exc = Exception(
        "ERROR: [youtube] X: Private video. Sign in if you've been granted access to this "
        "video. Use --cookies-from-browser or --cookies for the authentication."
    )

    assert audio._is_auth_recoverable_failure(exc) is False
    assert audio._is_permanent_failure(exc) is True


def test_unknown_errors_are_neither():
    exc = Exception("ERROR: unable to write data: [Errno 28] No space left on device")

    assert audio._is_auth_recoverable_failure(exc) is False
    assert audio._is_permanent_failure(exc) is False


class _FailingYoutubeDL:
    """Stand-in for yt_dlp.YoutubeDL whose extraction always raises a fixed error."""

    error = AGE_GATE_ERROR

    def __init__(self, _opts):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, *_args, **_kwargs):
        raise Exception(type(self).error)


def _run_download(monkeypatch, tmp_path, error: str):
    csv_path = tmp_path / "transcripts.csv"
    pd.DataFrame(
        {"videoId": ["VID1"], "title": ["t"], "status": ["no_transcript"]}
    ).to_csv(csv_path, index=False)

    monkeypatch.setattr(_FailingYoutubeDL, "error", error)
    monkeypatch.setattr(audio.yt_dlp, "YoutubeDL", _FailingYoutubeDL)

    audio_folder = tmp_path / "audio"
    _, permanently_failed = audio.download_audio_from_csv(
        csv_path, audio_folder=audio_folder, skip_if_audio_exists=False
    )
    return permanently_failed


def test_age_gated_video_is_not_recorded_as_unavailable(monkeypatch, tmp_path):
    """End to end: an age wall must not reach the caller's permanently-failed list."""
    permanently_failed = _run_download(monkeypatch, tmp_path, AGE_GATE_ERROR)

    assert permanently_failed == []


def test_removed_video_is_recorded_as_unavailable(monkeypatch, tmp_path):
    permanently_failed = _run_download(
        monkeypatch, tmp_path, "ERROR: [youtube] VID1: This video has been removed by the uploader"
    )

    assert permanently_failed == ["VID1"]


def test_auth_block_is_reported_to_the_user(monkeypatch, tmp_path, caplog):
    """The user must be told why nothing downloaded, since retrying alone will not fix it."""
    with caplog.at_level("WARNING"):
        _run_download(monkeypatch, tmp_path, AGE_GATE_ERROR)

    messages = " ".join(r.message for r in caplog.records)
    assert "blocked by YouTube authentication" in messages
    assert "VID1" in messages
