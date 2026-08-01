import os
import json
from pathlib import Path

TRANSCRIPTS_DIR = Path("data/transcripts")

for transcript_path in TRANSCRIPTS_DIR.glob("*.json"):
    video_id = transcript_path.stem  # e.g., 1GhT7rD3Kz8 from 1GhT7rD3Kz8.json
    video_url = f"https://www.youtube.com/watch?v={video_id}"
    with open(transcript_path, encoding="utf-8") as f:
        data = json.load(f)
    # Add or update the video_url field
    data["video_url"] = video_url
    with open(transcript_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
print("All transcript files updated with video_url.")

