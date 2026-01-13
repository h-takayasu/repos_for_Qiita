from __future__ import annotations

import os, sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Dict, Any, Iterable, Tuple

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request


# =========================
# Config (EDIT HERE)
# =========================

# If None -> use the authenticated channel (recommended for personal use)
CHANNEL_ID: Optional[str] = <YOUR CHANNEL ID>

# Calendar to write events to
CALENDAR_ID: str = "primary"

# How many recent uploads/items to scan (increase if you have many uploads and scheduled items are older)
MAX_SCAN_ITEMS: int = 300

# Create events with this duration (minutes)
EVENT_DURATION_MINUTES: int = 15

# Search/update window for existing events (days into future)
LOOKAHEAD_DAYS: int = 365

# If True: do not write to Calendar, only print what would happen
DRY_RUN: bool = False


# =========================
# OAuth utilities
# =========================

def get_oauth_creds(
    token_path: str,
    scopes: List[str],
    client_secret_path: str = "credentials.json",
) -> Credentials:
    creds: Optional[Credentials] = None

    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, scopes)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            credentials_path = os.path.join(os.path.dirname(sys.argv[0]), client_secret_path)
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, scopes)
            creds = flow.run_local_server(port=0)
        with open(token_path, "w", encoding="utf-8") as f:
            f.write(creds.to_json())

    return creds


def _rfc3339(dt: datetime) -> str:
    dt_utc = dt.astimezone(timezone.utc)
    return dt_utc.isoformat().replace("+00:00", "Z")


# ============================================================
# Part A: YouTube - fetch scheduled videos (publishAt in future)
# ============================================================

YOUTUBE_SCOPES = ["https://www.googleapis.com/auth/youtube.readonly"]


@dataclass
class ScheduledVideo:
    video_id: str
    title: str
    publish_at_utc: datetime  # aware UTC
    channel_id: str

    @property
    def youtube_url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


def build_youtube_service(token_path: str = "token_youtube.json"):
    creds = get_oauth_creds(token_path=os.path.join(os.path.dirname(sys.argv[0]),token_path), scopes=YOUTUBE_SCOPES)
    return build("youtube", "v3", credentials=creds)


def get_uploads_playlist_id(youtube, channel_id: Optional[str] = None) -> Tuple[str, str]:
    """
    Returns (uploads_playlist_id, resolved_channel_id).
    """
    if channel_id:
        resp = youtube.channels().list(
            part="contentDetails",
            id=channel_id,
            maxResults=1,
        ).execute()
        items = resp.get("items", [])
        if not items:
            raise RuntimeError(f"Channel not found or not accessible: {channel_id}")
        resolved_channel_id = items[0]["id"]
        uploads = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        return uploads, resolved_channel_id

    resp = youtube.channels().list(
        part="contentDetails",
        mine=True,
        maxResults=1,
    ).execute()
    items = resp.get("items", [])
    if not items:
        raise RuntimeError("No channel returned for mine=True. Check OAuth/account.")
    resolved_channel_id = items[0]["id"]
    uploads = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    return uploads, resolved_channel_id


def iter_playlist_video_ids(
    youtube,
    uploads_playlist_id: str,
    max_items: int = 200,
) -> Iterable[str]:
    page_token = None
    fetched = 0

    while True:
        resp = youtube.playlistItems().list(
            part="contentDetails",
            playlistId=uploads_playlist_id,
            maxResults=50,
            pageToken=page_token,
        ).execute()

        for it in resp.get("items", []):
            vid = it["contentDetails"].get("videoId")
            if vid:
                yield vid
                fetched += 1
                if fetched >= max_items:
                    return

        page_token = resp.get("nextPageToken")
        if not page_token:
            return


def fetch_scheduled_videos_after_now(
    youtube,
    channel_id: Optional[str] = None,
    max_scan_items: int = 200,
    now_utc: Optional[datetime] = None,
) -> List[ScheduledVideo]:
    """
    Filter:
      - status.privacyStatus == "private"
      - status.publishAt exists
      - publishAt > now_utc
    """
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)

    uploads_playlist_id, resolved_channel_id = get_uploads_playlist_id(youtube, channel_id=channel_id)

    video_ids = list(iter_playlist_video_ids(youtube, uploads_playlist_id, max_items=max_scan_items))
    if not video_ids:
        return []

    results: List[ScheduledVideo] = []

    for i in range(0, len(video_ids), 50):
        chunk = video_ids[i:i + 50]
        resp = youtube.videos().list(
            part="snippet,status",
            id=",".join(chunk),
            maxResults=50,
        ).execute()

        for v in resp.get("items", []):
            status = v.get("status", {})
            snippet = v.get("snippet", {})
            privacy = status.get("privacyStatus")
            publish_at = status.get("publishAt")  # RFC3339 or None

            # if privacy != "private" or not publish_at:
            if not publish_at:
                continue

            dt = datetime.fromisoformat(publish_at.replace("Z", "+00:00")).astimezone(timezone.utc)
            if dt <= now_utc:
                continue

            results.append(
                ScheduledVideo(
                    video_id=v["id"],
                    title=snippet.get("title", "(no title)"),
                    publish_at_utc=dt,
                    channel_id=resolved_channel_id,
                )
            )

    results.sort(key=lambda x: x.publish_at_utc)
    return results


# ==========================================
# Part B: Google Calendar - upsert the events
# ==========================================

CALENDAR_SCOPES = ["https://www.googleapis.com/auth/calendar"]


def build_calendar_service(token_path: str = "token_calendar.json"):
    creds = get_oauth_creds(token_path=os.path.join(os.path.dirname(sys.argv[0]),token_path), scopes=CALENDAR_SCOPES)
    return build("calendar", "v3", credentials=creds)


def _event_body_for_video(video: ScheduledVideo, duration_minutes: int = 15) -> Dict[str, Any]:
    start = video.publish_at_utc
    end = start + timedelta(minutes=duration_minutes)

    return {
        "summary": f"Katsuo: {video.title}",
        "description": "\n".join([
            f"Video ID: {video.video_id}",
            f"Channel ID: {video.channel_id}",
            f"URL: {video.youtube_url}",
        ]),
        "start": {"dateTime": _rfc3339(start)},
        "end": {"dateTime": _rfc3339(end)},
        "extendedProperties": {
            "private": {
                "ytVideoId": video.video_id,
                "ytChannelId": video.channel_id,
            }
        },
    }


def find_existing_event_by_video_id(
    calendar,
    calendar_id: str,
    video_id: str,
    time_min: datetime,
    time_max: datetime,
) -> Optional[Dict[str, Any]]:
    page_token = None
    prop = f"ytVideoId={video_id}"

    while True:
        resp = calendar.events().list(
            calendarId=calendar_id,
            timeMin=_rfc3339(time_min),
            timeMax=_rfc3339(time_max),
            singleEvents=True,
            orderBy="startTime",
            privateExtendedProperty=[prop],
            pageToken=page_token,
        ).execute()

        items = resp.get("items", [])
        if items:
            return items[0]

        page_token = resp.get("nextPageToken")
        if not page_token:
            return None


def upsert_calendar_events(
    calendar,
    calendar_id: str,
    videos: List[ScheduledVideo],
    lookahead_days: int = 365,
    duration_minutes: int = 15,
    dry_run: bool = True,          # 確認モード TRUE: 何もしない FALSE: 実行する
) -> Dict[str, int]:
    now_utc = datetime.now(timezone.utc)
    time_min = now_utc - timedelta(days=1)
    time_max = now_utc + timedelta(days=lookahead_days)

    stats = {"created": 0, "updated": 0, "skipped": 0, "errors": 0}

    for v in videos:
        try:
            existing = find_existing_event_by_video_id(
                calendar=calendar,
                calendar_id=calendar_id,
                video_id=v.video_id,
                time_min=time_min,
                time_max=time_max,
            )

            body = _event_body_for_video(v, duration_minutes=duration_minutes)

            if existing:
                existing_start = existing.get("start", {}).get("dateTime")
                existing_summary = existing.get("summary")
                new_start = body["start"]["dateTime"]
                new_summary = body["summary"]

                if existing_start == new_start and existing_summary == new_summary:
                    stats["skipped"] += 1
                    continue

                if dry_run:
                    stats["updated"] += 1
                else:
                    calendar.events().update(
                        calendarId=calendar_id,
                        eventId=existing["id"],
                        body=body,
                    ).execute()
                    stats["updated"] += 1
            else:
                if dry_run:
                    stats["created"] += 1
                else:
                    calendar.events().insert(
                        calendarId=calendar_id,
                        body=body,
                    ).execute()
                    stats["created"] += 1

        except HttpError as e:
            stats["errors"] += 1
            print(f"[ERROR] video_id={v.video_id}: {e}")

    return stats


# =========================
# Main
# =========================

def main():
    youtube = build_youtube_service()
    videos = fetch_scheduled_videos_after_now(
        youtube=youtube,
        channel_id=CHANNEL_ID,
        max_scan_items=MAX_SCAN_ITEMS,
    )

    print(f"Scheduled videos found: {len(videos)}")
    for v in videos:
        print(f"- {v.publish_at_utc.isoformat()}  {v.title} ({v.video_id})")

    calendar = build_calendar_service()
    stats = upsert_calendar_events(
        calendar=calendar,
        calendar_id=CALENDAR_ID,
        videos=videos,
        lookahead_days=LOOKAHEAD_DAYS,
        duration_minutes=EVENT_DURATION_MINUTES,
        dry_run=DRY_RUN,
    )

    print("Sync result:", stats)


if __name__ == "__main__":
    main()
