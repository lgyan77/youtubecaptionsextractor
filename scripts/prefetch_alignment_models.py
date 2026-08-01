"""
Pre-download WhisperX alignment models for all expected languages.

Run this once before starting the pipeline to avoid mid-run stalls:
    python scripts/prefetch_alignment_models.py

Models are downloaded into the project's HuggingFace cache
(data/.cache/huggingface/hub) so the pipeline finds them automatically.
"""

import os
import sys
from pathlib import Path

# Point HuggingFace at the project-local cache before importing anything HF-related
PROJECT_ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = PROJECT_ROOT / "data" / ".cache" / "huggingface" / "hub"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
os.environ["HF_HOME"] = str(CACHE_DIR.parent)
os.environ["HF_HUB_CACHE"] = str(CACHE_DIR)

from huggingface_hub import snapshot_download  # noqa: E402

# HuggingFace-hosted alignment models used by WhisperX per language
HF_MODELS = {
    "ar": "jonatasgrosman/wav2vec2-large-xlsr-53-arabic",
    "pt": "jonatasgrosman/wav2vec2-large-xlsr-53-portuguese",
    "he": "imvladikon/wav2vec2-xls-r-300m-hebrew",
}

# torchaudio models (en, fr) are fetched by PyTorch automatically on first use
# and cached in data/.cache/torch — no manual download needed.

def main() -> None:
    print(f"Cache dir: {CACHE_DIR}\n")
    for lang, repo_id in HF_MODELS.items():
        print(f"[{lang}] Downloading {repo_id} ...")
        try:
            path = snapshot_download(repo_id=repo_id, cache_dir=str(CACHE_DIR))
            print(f"[{lang}] Done -> {path}\n")
        except Exception as e:
            print(f"[{lang}] FAILED: {e}\n", file=sys.stderr)

if __name__ == "__main__":
    main()
