import sys, pathlib
sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))
from src.pipeline import pipeline

class Dummy:
    ensure_called = False

def fake_ensure(*args, **kwargs):
    Dummy.ensure_called = True


def fake_present(path):
    return False


def test_cookies_required_abort(monkeypatch):
    # cookies_first requested; ensure_cookies called but cookies_present returns False
    monkeypatch.setattr(pipeline, 'ensure_cookies', fake_ensure)
    monkeypatch.setattr(pipeline, 'cookies_present', fake_present)
    # prevent external API calls
    monkeypatch.setattr(pipeline, 'fetch_channel_videos', lambda *a, **k: 'dummy.csv')
    monkeypatch.setattr(pipeline, 'fetch_transcripts', lambda *a, **k: None)
    monkeypatch.setattr(pipeline, 'download_audio_from_csv', lambda *a, **k: None)

    try:
        pipeline.run_pipeline(channel_url='https://www.youtube.com/channel/UC_FAKE', cookies_first=True, download_audio=False)
        assert False, "Expected SystemExit when cookies are missing"
    except SystemExit as e:
        assert Dummy.ensure_called is True
        assert 'Cookies are required but not available' in str(e)

