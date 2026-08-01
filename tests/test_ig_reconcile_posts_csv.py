import json
from pathlib import Path

import pandas as pd

import src.config.settings as settings
from src.instagram.pipeline import IgPaths, build_posts_csv, reconcile_posts_csv_with_disk


def _mk_out(tmp_path: Path) -> IgPaths:
    profile_dir = tmp_path / "ig_profile"
    out = IgPaths(
        root=tmp_path,
        profile_dir=profile_dir,
        media_dir=profile_dir / "media",
        info_dir=profile_dir / "info",
        whisper_dir=profile_dir / "whisper_json",
        posts_csv=profile_dir / "posts.csv",
        transcripts_csv=profile_dir / "transcripts.csv",
        download_archive=profile_dir / "download_archive.txt",
    )
    for p in (out.profile_dir, out.media_dir, out.info_dir, out.whisper_dir):
        p.mkdir(parents=True, exist_ok=True)
    return out


def test_build_posts_csv_marks_downloaded_when_media_exists(tmp_path, monkeypatch):
    # Avoid writing backups to the real workspace.
    monkeypatch.setattr(settings, "BACKUP_DIR", tmp_path / "backups")

    out = _mk_out(tmp_path)
    (out.media_dir / "X.mp4").write_bytes(b"video")
    info = {"id": "X", "webpage_url": "https://www.instagram.com/p/X/", "ext": "mp4", "timestamp": 123}
    (out.info_dir / "X.info.json").write_text(json.dumps(info), encoding="utf-8")

    build_posts_csv(out=out)
    df = pd.read_csv(out.posts_csv, dtype=str, keep_default_na=False)

    assert len(df) == 1
    assert df.loc[0, "id"] == "X"
    assert df.loc[0, "download_status"] == "downloaded"
    assert df.loc[0, "is_video"] == "1"
    assert df.loc[0, "media_file"].endswith("X.mp4")


def test_reconcile_posts_csv_promotes_existing_media_to_downloaded(tmp_path, monkeypatch):
    # Avoid writing backups to the real workspace.
    monkeypatch.setattr(settings, "BACKUP_DIR", tmp_path / "backups")

    out = _mk_out(tmp_path)
    (out.media_dir / "Y.mp4").write_bytes(b"video")

    # posts.csv claims this failed, but the media exists.
    df = pd.DataFrame(
        [
            {
                "id": "Y",
                "url": "https://www.instagram.com/p/Y/",
                "title": "",
                "timestamp": "",
                "download_status": "download_error",
                "download_error": "previous failure",
                "media_file": ".",
                "ext": "",
                "is_video": "",
                "info_json": "",
            }
        ]
    )
    df.to_csv(out.posts_csv, index=False)

    reconcile_posts_csv_with_disk(out=out, posts_csv=out.posts_csv)
    df2 = pd.read_csv(out.posts_csv, dtype=str, keep_default_na=False)

    assert df2.loc[0, "download_status"] == "downloaded"
    assert df2.loc[0, "is_video"] == "1"
    assert df2.loc[0, "media_file"].endswith("Y.mp4")

