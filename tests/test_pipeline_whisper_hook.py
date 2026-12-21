import sys
import pathlib

sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))

from pathlib import Path
import pandas as pd

from src.pipeline import pipeline


def test_whisper_runs_only_when_audio_downloaded(monkeypatch, tmp_path):
    # Avoid preflight/prompt.
    monkeypatch.setattr(pipeline, "run_preflight_optional", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline, "_existing_artifacts", lambda: [])

    # Minimal videos CSV.
    videos_csv = tmp_path / "videos.csv"
    pd.DataFrame({"videoId": ["A"], "title": ["t1"]}).to_csv(videos_csv, index=False)
    monkeypatch.setattr(pipeline, "fetch_channel_videos", lambda *_args, **_kwargs: videos_csv)

    # Avoid real transcript work.
    monkeypatch.setattr(pipeline, "fetch_transcripts", lambda *_args, **_kwargs: None)

    # Fake audio downloader calls the callback once.
    downloaded = tmp_path / "A.webm"
    downloaded.write_bytes(b"fake")

    def fake_download_audio(*_args, **kwargs):
        cb = kwargs.get("on_downloaded")
        if cb:
            cb(downloaded)
        # download_audio_from_csv returns (audio_folder, permanently_failed) when
        # return_downloaded_files=False (the pipeline uses this form).
        return (Path("data/audio"), [])

    monkeypatch.setattr(pipeline, "download_audio_from_csv", fake_download_audio)

    called = {"n": 0}

    def fake_transcribe(files, **_kwargs):
        called["n"] += len(files)

    def fake_watchdog(_audio_file, **_kwargs):
        called["n"] += 1

    # Monkeypatch the imported function by patching module attribute after import.
    import src.pipeline.whisper_transcribe as wt

    monkeypatch.setattr(wt, "transcribe_audio_files", fake_transcribe)
    # CPU runs isolate each file in a subprocess by default, so stub that route as well:
    # this test is about the hook firing once per download, not which route it takes.
    monkeypatch.setattr(pipeline, "_run_whisperx_watchdog", fake_watchdog)
    monkeypatch.setattr(pipeline, "merge_whisperx_json_into_transcripts_csv", lambda *_args, **_kwargs: None)

    pipeline.run_pipeline(
        channel_url="https://www.youtube.com/channel/UC_FAKE",
        optional_preflight=True,
        download_audio=True,
        whisper_after_audio=True,
    )

    assert called["n"] == 1

