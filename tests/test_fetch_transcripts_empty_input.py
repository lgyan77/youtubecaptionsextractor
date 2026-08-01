import sys
import pathlib

sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))

from pathlib import Path
import pandas as pd

from src.pipeline.transcripts import fetch_transcripts
import src.utils.io as io_utils


def test_fetch_transcripts_empty_input_does_not_overwrite_existing(tmp_path: Path, monkeypatch):
    # Keep backups inside the test temp dir (avoid polluting workspace backups)
    monkeypatch.setattr(io_utils.settings, "BACKUP_DIR", tmp_path / "backups")

    input_csv = tmp_path / "videos_empty.csv"
    pd.DataFrame({"videoId": []}).to_csv(input_csv, index=False)

    output_csv = tmp_path / "transcripts.csv"
    pd.DataFrame(
        [
            {"videoId": "A", "video_url": "uA", "transcript": "t", "status": "transcript_available"},
        ]
    ).to_csv(output_csv, index=False)

    before = output_csv.read_text(encoding="utf-8")
    fetch_transcripts(input_csv, output_csv, channel_url="https://example.com", resume=True)
    after = output_csv.read_text(encoding="utf-8")

    assert after == before
    assert not (tmp_path / "backups").exists()

