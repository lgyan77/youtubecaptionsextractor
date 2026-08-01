import sys, pathlib
sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))
from src.config import settings

def test_paths_exist():
    assert settings.AUDIO_DIR.exists()
    assert settings.TRANSCRIPTS_CSV.parent.exists()
    assert settings.VIDEOS_CSV.parent.exists()
