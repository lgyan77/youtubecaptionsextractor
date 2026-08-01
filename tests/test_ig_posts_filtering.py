import pandas as pd


def test_ig_transcribe_filters_downloaded_and_not_done(tmp_path):
    # Minimal simulation of the filtering logic used by the IG pipeline.
    posts = pd.DataFrame(
        [
            {"id": "a", "download_status": "downloaded", "is_video": "1"},
            {"id": "b", "download_status": "download_error", "is_video": "1"},
            {"id": "c", "download_status": "downloaded", "is_video": "0"},
            {"id": "d", "download_status": "downloaded", "is_video": "1"},
        ]
    )
    tx = pd.DataFrame(
        [
            {"id": "a", "status": "whisperx_available", "transcript": "hello"},
            {"id": "d", "status": "whisperx_error", "transcript": ""},
        ]
    )

    done = set(
        tx[(tx["status"] == "whisperx_available") & tx["transcript"].astype(str).str.strip().ne("")]["id"].astype(str)
    )
    todo = posts[posts["is_video"].astype(str) == "1"].copy()
    todo = todo[todo["download_status"].astype(str).eq("downloaded")].copy()
    todo = todo[~todo["id"].astype(str).isin(done)].copy()

    assert set(todo["id"].astype(str)) == {"d"}

