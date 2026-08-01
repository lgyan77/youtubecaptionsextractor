# Deprecated orchestrator. Use: python -m src.pipeline.pipeline --channel_url <URL>
# Kept temporarily for backwards compatibility.

import argparse
from src.pipeline.videos import fetch_channel_videos
from src.pipeline.transcripts import fetch_transcripts
from src.pipeline.audio import download_audio_from_csv
from src.config import settings
from src.utils.logging import get_logger

logger = get_logger(__name__)

def main():
    parser = argparse.ArgumentParser(description="DEPRECATED: use python -m src.pipeline.pipeline")
    parser.add_argument('--channel_url', required=True, help='YouTube channel URL to fetch videos from')
    parser.add_argument('--no_audio', action='store_true')
    parser.add_argument('--langs', default=None, help='Comma-separated preferred languages')
    args = parser.parse_args()
    preferred_langs = [l.strip() for l in args.langs.split(',')] if args.langs else None
    videos_csv = fetch_channel_videos(args.channel_url)
    transcripts_csv = settings.TRANSCRIPTS_CSV
    fetch_transcripts(videos_csv, transcripts_csv, preferred_langs=preferred_langs)
    if not args.no_audio:
        download_audio_from_csv(transcripts_csv)
    logger.info("Deprecated pipeline completed")

if __name__ == '__main__':
    main()
