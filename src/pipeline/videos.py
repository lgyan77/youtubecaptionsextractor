from pathlib import Path
import pandas as pd
from googleapiclient.discovery import build
from src.config.settings import YOUTUBE_API_KEY, VIDEOS_CSV
from src.utils.io import write_csv_with_backup
from src.utils.logging import get_logger

logger = get_logger(__name__)

def resolve_channel_id(youtube, channel_url: str) -> str:
    # Old format: https://www.youtube.com/channel/UC_xxxxx
    if "channel/" in channel_url:
        return channel_url.split("channel/")[1].split("/")[0]

    # New format: https://www.youtube.com/@username or @username
    if "/@" in channel_url or channel_url.startswith("@"):
        handle = (
            channel_url.split("/@")[1].split("/")[0]
            if "/@" in channel_url
            else channel_url.split("@")[1].split("/")[0]
        )
        handle = "@" + handle if not handle.startswith("@") else handle

        logger.info(f"Resolving handle {handle} to channel ID...")
        search_response = (
            youtube.search()
            .list(part="snippet", q=handle, type="channel", maxResults=1)
            .execute()
        )

        if search_response.get("items"):
            channel_id = search_response["items"][0]["snippet"]["channelId"]
            logger.info(f"Resolved {handle} -> {channel_id}")
            return channel_id
        raise ValueError(f"Could not find channel for handle {handle}")

    raise ValueError(
        "Provide a valid YouTube channel URL: https://www.youtube.com/channel/UC_xxx or https://www.youtube.com/@username"
    )


def fetch_channel_uploads_playlist_id(youtube, channel_id: str) -> str:
    res = youtube.channels().list(part="contentDetails", id=channel_id).execute()
    if not res.get("items"):
        raise ValueError(f"Channel ID {channel_id} not found")
    return res["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]


def fetch_one_video_id_from_uploads(youtube, uploads_playlist_id: str) -> str | None:
    pl_response = (
        youtube.playlistItems()
        .list(part="snippet", playlistId=uploads_playlist_id, maxResults=1)
        .execute()
    )
    items = pl_response.get("items") or []
    if not items:
        return None
    return items[0]["snippet"]["resourceId"]["videoId"]


def fetch_channel_videos(channel_url: str, output_csv: Path = VIDEOS_CSV) -> Path:
    if not YOUTUBE_API_KEY:
        raise RuntimeError("YOUTUBE_API_KEY not set in environment")

    youtube = build('youtube', 'v3', developerKey=YOUTUBE_API_KEY)

    channel_id = resolve_channel_id(youtube, channel_url)
    uploads_playlist_id = fetch_channel_uploads_playlist_id(youtube, channel_id)
    videos = []
    next_page_token = None
    logger.info(f"Fetching videos for channel {channel_id}")

    while True:
        pl_request = youtube.playlistItems().list(part='snippet', playlistId=uploads_playlist_id, maxResults=50, pageToken=next_page_token)
        pl_response = pl_request.execute()
        for item in pl_response['items']:
            video_id = item['snippet']['resourceId']['videoId']
            title = item['snippet']['title']
            videos.append({'videoId': video_id, 'title': title})
        next_page_token = pl_response.get('nextPageToken')
        if not next_page_token:
            break

    df = pd.DataFrame(videos)
    write_csv_with_backup(df, output_csv)
    logger.info(f"Fetched {len(videos)} videos -> {output_csv}")
    return output_csv

