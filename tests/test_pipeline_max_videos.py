import sys
import pathlib

sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))

import pandas as pd

from src.pipeline import pipeline


def test_max_videos_limits_input(monkeypatch, tmp_path):
    # Avoid any network behavior or prompts impacting the test.
    monkeypatch.setattr(pipeline, "run_preflight_optional", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline, "_existing_artifacts", lambda: [])

    # Produce a videos CSV with multiple rows.
    videos_csv = tmp_path / "videos.csv"
    pd.DataFrame(
        {
            "videoId": ["A", "B", "C"],
            "title": ["t1", "t2", "t3"],
        }
    ).to_csv(videos_csv, index=False)

    monkeypatch.setattr(pipeline, "fetch_channel_videos", lambda *_args, **_kwargs: videos_csv)

    seen = {}

    def fake_fetch_transcripts(input_csv, *_args, **_kwargs):
        df = pd.read_csv(input_csv)
        seen["rows"] = len(df)
        seen["videoId0"] = df.iloc[0]["videoId"]

    monkeypatch.setattr(pipeline, "fetch_transcripts", fake_fetch_transcripts)

    pipeline.run_pipeline(
        channel_url="https://www.youtube.com/channel/UC_FAKE",
        download_audio=False,
        optional_preflight=True,
        max_videos=1,
    )

    assert seen["rows"] == 1
    assert seen["videoId0"] == "A"

