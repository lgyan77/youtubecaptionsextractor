"""
Regression tests for the yt-dlp cookie option name.

yt-dlp's Python API reads the cookie jar path from 'cookiefile'. An unknown 'cookies'
key is accepted silently, so passing it makes every request anonymous and age-restricted
downloads fail with "Sign in to confirm your age" even though a valid cookie file exists.
"""

import sys
import pathlib

sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))

import pandas as pd

from src.instagram.pipeline import _apply_cookie_opts
from src.pipeline import audio


def _write_needs_audio_csv(path: pathlib.Path, video_id: str = "TEST123") -> pathlib.Path:
    pd.DataFrame(
        {
            "videoId": [video_id],
            "title": ["Test Video"],
            "status": ["no_transcript"],
        }
    ).to_csv(path, index=False)
    return path


class _CapturingYoutubeDL:
    """Stand-in for yt_dlp.YoutubeDL that records the options it was constructed with."""

    last_opts: dict | None = None

    def __init__(self, opts):
        type(self).last_opts = dict(opts)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_download_audio_passes_cookiefile_not_cookies(monkeypatch, tmp_path):
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    csv_path = _write_needs_audio_csv(tmp_path / "transcripts.csv")

    # Pre-create the audio file so the row is skipped and no network call happens;
    # options are captured at YoutubeDL construction time regardless.
    audio_folder = tmp_path / "audio"
    audio_folder.mkdir()
    (audio_folder / "TEST123.webm").write_bytes(b"stub")

    monkeypatch.setattr(audio.yt_dlp, "YoutubeDL", _CapturingYoutubeDL)
    audio.download_audio_from_csv(csv_path, audio_folder=audio_folder, cookies_file=cookies)

    opts = _CapturingYoutubeDL.last_opts
    assert opts is not None, "YoutubeDL was never constructed"
    assert opts.get("cookiefile") == str(cookies)
    assert "cookies" not in opts


def test_download_audio_omits_cookiefile_when_file_missing(monkeypatch, tmp_path):
    csv_path = _write_needs_audio_csv(tmp_path / "transcripts.csv")
    audio_folder = tmp_path / "audio"
    audio_folder.mkdir()
    (audio_folder / "TEST123.webm").write_bytes(b"stub")

    monkeypatch.setattr(audio.yt_dlp, "YoutubeDL", _CapturingYoutubeDL)
    audio.download_audio_from_csv(
        csv_path, audio_folder=audio_folder, cookies_file=tmp_path / "absent.txt"
    )

    assert _CapturingYoutubeDL.last_opts.get("cookiefile") is None


def test_download_audio_extractor_args_use_yt_dlp_schema(monkeypatch, tmp_path):
    """extractor_args values must be lists; a bare string is parsed as unknown keys."""
    csv_path = _write_needs_audio_csv(tmp_path / "transcripts.csv")
    audio_folder = tmp_path / "audio"
    audio_folder.mkdir()
    (audio_folder / "TEST123.webm").write_bytes(b"stub")

    monkeypatch.setattr(audio.yt_dlp, "YoutubeDL", _CapturingYoutubeDL)
    audio.download_audio_from_csv(csv_path, audio_folder=audio_folder)

    youtube_args = _CapturingYoutubeDL.last_opts["extractor_args"]["youtube"]
    assert isinstance(youtube_args, dict)
    assert youtube_args["player_client"] == ["default"]


def test_instagram_cookie_opts_use_cookiefile(tmp_path):
    cookies = tmp_path / "ig_cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    opts: dict = {}
    _apply_cookie_opts(opts, cookies, "firefox")

    assert opts["cookiefile"] == str(cookies)
    assert opts["cookiesfrombrowser"] == ("firefox",)
    assert "cookies" not in opts


def test_instagram_cookie_opts_skip_absent_file_and_no_browser(tmp_path):
    opts: dict = {}
    _apply_cookie_opts(opts, tmp_path / "absent.txt", "none")

    assert opts == {}


def test_no_source_file_passes_cookies_key_to_ytdlp():
    """
    Guard every current and future call site: nothing under src/ may build yt-dlp
    options with the ignored 'cookies' key.
    """
    src = pathlib.Path(__file__).resolve().parents[1] / "src"
    offenders = []
    for py in src.rglob("*.py"):
        for lineno, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if '"cookies":' in stripped or "'cookies':" in stripped or '["cookies"]' in stripped:
                offenders.append(f"{py.relative_to(src.parent)}:{lineno}: {stripped}")

    assert not offenders, "use 'cookiefile' for yt-dlp cookie paths:\n" + "\n".join(offenders)
