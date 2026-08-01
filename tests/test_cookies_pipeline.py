import sys, pathlib
sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))
from pathlib import Path
import pandas as pd
from src.pipeline import pipeline

class Dummy:
    called = False

def fake_ensure_cookies(path, *args, **kwargs):
    Dummy.called = True
    Path(path).write_text(
        "# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tstub\n"
    )
    return Path(path)

def test_cookies_first(monkeypatch, tmp_path):
    # Redirect COOKIES_FILE into tmp_path so the real cookies_present() check
    # runs against the stub the fake extractor writes, not the developer's own
    # config/cookies.txt (which is gitignored and absent in CI).
    cookies_file = tmp_path / 'cookies.txt'
    monkeypatch.setattr(pipeline.settings, 'COOKIES_FILE', cookies_file)
    # monkeypatch ensure_cookies to avoid launching Selenium
    monkeypatch.setattr(pipeline, 'ensure_cookies', fake_ensure_cookies)
    # monkeypatch fetch_channel_videos to avoid external API and produce a small CSV
    def fake_fetch(channel_url, output_csv=pipeline.settings.VIDEOS_CSV):
        p = tmp_path / 'videos.csv'
        pd.DataFrame({'videoId':['TEST123'], 'title':['Test Video']}).to_csv(p, index=False)
        return p
    monkeypatch.setattr(pipeline, 'fetch_channel_videos', fake_fetch)
    # Run pipeline with cookies_first=True but skip audio to keep it fast
    pipeline.run_pipeline(
        channel_url='https://www.youtube.com/channel/UC_FAKE',
        download_audio=False,
        cookies_first=True,
        optional_preflight=True,
    )
    assert Dummy.called is True
    assert cookies_file.exists()
