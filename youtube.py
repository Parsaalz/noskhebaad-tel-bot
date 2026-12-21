"""YouTube Data API v3 (channel and video numbers) and YouTube Analytics API v2 (owner-only numbers), over plain HTTPS."""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

DATA_API = "https://www.googleapis.com/youtube/v3"
ANALYTICS_API = "https://youtubeanalytics.googleapis.com/v2/reports"
TOKEN_URL = "https://oauth2.googleapis.com/token"

# YouTube Analytics counts days in Pacific time.
PACIFIC = ZoneInfo("America/Los_Angeles")
# Since October 2024 a Short can be up to 3 minutes long.
MAX_SHORT_SECONDS = 180

log = logging.getLogger("ytbot")


class YouTubeError(RuntimeError):
    pass


@dataclass
class Video:
    id: str
    title: str
    published_at: datetime
    duration: int  # seconds
    views: int
    likes: int | None  # None when the uploader hides it
    comments: int | None  # None when comments are off
    is_short: bool = False


@dataclass
class ChannelStats:
    title: str
    subscribers: int | None  # None when the channel hides its subscriber count
    views: int
    videos: int
    recent: list[Video]


@dataclass
class PeriodAnalytics:
    days: int
    views: int
    minutes_watched: int
    avg_view_duration: int  # seconds
    subs_gained: int
    subs_lost: int
    likes: int
    comments: int
    shares: int


@dataclass
class VideoAnalytics:
    views: int
    minutes_watched: int
    avg_view_duration: int  # seconds
    avg_view_percent: float | None  # share of the video an average view watched, 0-100+
    subs_gained: int
    subs_lost: int
    shares: int
    through: date | None  # last day YouTube has data for
    daily: list[tuple[date, int]] = field(default_factory=list)  # views per day, at most the last 28 days
    retention: list[tuple[float, float]] = field(default_factory=list)  # (position 0-1, viewers still watching 0-1+)
    traffic: list[tuple[str, int]] = field(default_factory=list)  # (source type, views), biggest first


def _json(resp: httpx.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code != 200:
        err = body.get("error") if isinstance(body, dict) else None
        msg = err.get("message") if isinstance(err, dict) else resp.text[:300]
        raise YouTubeError(f"HTTP {resp.status_code}: {msg}")
    return body


def _int(value) -> int | None:
    return None if value is None else int(value)


def parse_duration(iso: str) -> int:
    """'PT1H2M3S' -> 3723 seconds."""
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", iso or "")
    if not m:
        return 0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + s


class GoogleAuth:
    """Turns the refresh token saved by auth.py into short-lived access tokens."""

    def __init__(self, http: httpx.Client, client_id: str, client_secret: str, refresh_token: str):
        self.http = http
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self._token: str | None = None
        self._expires_at = 0.0

    @classmethod
    def from_json(cls, http: httpx.Client, text: str) -> GoogleAuth:
        try:
            saved = json.loads(text)
            return cls(http, saved["client_id"], saved["client_secret"], saved["refresh_token"])
        except (ValueError, KeyError, TypeError) as exc:
            raise YouTubeError(f"Google token is unreadable ({exc}); run auth.py again") from None

    def headers(self) -> dict:
        if not self._token or time.monotonic() >= self._expires_at:
            self._refresh()
        return {"Authorization": f"Bearer {self._token}"}

    def forget(self) -> None:
        self._token = None

    def _refresh(self) -> None:
        resp = self.http.post(
            TOKEN_URL,
            data={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": self.refresh_token,
                "grant_type": "refresh_token",
            },
        )
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code != 200 or "access_token" not in body:
            reason = body.get("error_description") or body.get("error") or f"HTTP {resp.status_code}"
            hint = " (sign-in expired or revoked: run auth.py again)" if body.get("error") == "invalid_grant" else ""
            raise YouTubeError(f"Google token refresh failed: {reason}{hint}")
        self._token = body["access_token"]
        self._expires_at = time.monotonic() + int(body.get("expires_in", 3600)) - 60


class YouTubeData:
    """Channel and video numbers. Uses the Google sign-in when there is one, otherwise an API key.
    Costs 3 quota units per fetch (daily limit: 10,000)."""

    def __init__(self, http: httpx.Client, auth: GoogleAuth | None, api_key: str | None, channel_id: str | None):
        if not auth and not (api_key and channel_id):
            raise ValueError("need a Google sign-in, or an API key and a channel id")
        self.http = http
        self.auth = auth
        self.api_key = api_key
        self.channel_id = channel_id

    def _get(self, path: str, **params) -> dict:
        if self.auth:
            resp = self.http.get(f"{DATA_API}/{path}", params=params, headers=self.auth.headers())
            if resp.status_code == 401:
                self.auth.forget()
        else:
            resp = self.http.get(f"{DATA_API}/{path}", params={**params, "key": self.api_key})
        return _json(resp)

    def fetch(self, recent_count: int) -> ChannelStats:
        which = {"id": self.channel_id} if self.channel_id else {"mine": "true"}
        data = self._get("channels", part="snippet,statistics,contentDetails", **which)
        items = data.get("items") or []
        if not items:
            raise YouTubeError(f"no channel found ({self.channel_id or 'for this Google account'})")
        channel = items[0]
        stats = channel["statistics"]
        video_count = int(stats.get("videoCount", 0))

        recent: list[Video] = []
        if recent_count > 0 and video_count > 0:
            uploads = channel["contentDetails"]["relatedPlaylists"]["uploads"]
            recent = self._recent_videos(uploads, recent_count)

        return ChannelStats(
            title=channel["snippet"]["title"],
            subscribers=None if stats.get("hiddenSubscriberCount") else int(stats.get("subscriberCount", 0)),
            views=int(stats.get("viewCount", 0)),
            videos=video_count,
            recent=recent,
        )

    def _recent_videos(self, playlist_id: str, count: int) -> list[Video]:
        data = self._get("playlistItems", part="contentDetails", playlistId=playlist_id, maxResults=count)
        ids = [item["contentDetails"]["videoId"] for item in data.get("items", [])]
        if not ids:
            return []
        data = self._get("videos", part="snippet,statistics,contentDetails", id=",".join(ids))
        found = {}
        for v in data.get("items", []):
            st = v.get("statistics", {})
            video = Video(
                id=v["id"],
                title=v["snippet"]["title"],
                published_at=datetime.fromisoformat(v["snippet"]["publishedAt"]),
                duration=parse_duration(v.get("contentDetails", {}).get("duration", "")),
                views=int(st.get("viewCount", 0)),
                likes=_int(st.get("likeCount")),
                comments=_int(st.get("commentCount")),
            )
            video.is_short = self._is_short(video)
            found[video.id] = video
        return [found[i] for i in ids if i in found]

    def _is_short(self, video: Video) -> bool:
        if video.duration == 0 or video.duration > MAX_SHORT_SECONDS:
            return False
        # youtube.com/shorts/<id> answers 200 for a Short and redirects to /watch for anything else.
        # In the EU it first redirects to a cookie-consent page; the SOCS cookie declines that.
        try:
            resp = self.http.head(
                f"https://www.youtube.com/shorts/{video.id}",
                headers={"Cookie": "SOCS=CAI"},
                follow_redirects=False,
                timeout=10,
            )
            if resp.status_code == 200:
                return True
            if resp.is_redirect and "/watch" in resp.headers.get("location", ""):
                return False
        except httpx.HTTPError:
            pass
        return True  # short enough to be a Short, and YouTube didn't say otherwise


class YouTubeAnalytics:
    """Owner-only numbers: watch time, retention, traffic sources, subscribers gained/lost."""

    def __init__(self, http: httpx.Client, auth: GoogleAuth):
        self.http = http
        self.auth = auth

    def _report(self, **params) -> list[dict]:
        resp = self.http.get(
            ANALYTICS_API,
            params={"ids": "channel==MINE", **params},
            headers=self.auth.headers(),
        )
        if resp.status_code == 401:
            self.auth.forget()
        data = _json(resp)
        names = [h["name"] for h in data.get("columnHeaders", [])]
        return [dict(zip(names, row)) for row in data.get("rows") or []]

    def channel(self, days: int) -> PeriodAnalytics:
        end = datetime.now(PACIFIC).date()
        rows = self._report(
            startDate=(end - timedelta(days=days - 1)).isoformat(),
            endDate=end.isoformat(),
            metrics="views,estimatedMinutesWatched,averageViewDuration,subscribersGained,subscribersLost,likes,comments,shares",
        )
        row = rows[0] if rows else {}

        def metric(name: str) -> int:
            return int(round(row.get(name) or 0))

        return PeriodAnalytics(
            days=days,
            views=metric("views"),
            minutes_watched=metric("estimatedMinutesWatched"),
            avg_view_duration=metric("averageViewDuration"),
            subs_gained=metric("subscribersGained"),
            subs_lost=metric("subscribersLost"),
            likes=metric("likes"),
            comments=metric("comments"),
            shares=metric("shares"),
        )

    def video(self, video: Video) -> VideoAnalytics:
        span = {
            "startDate": video.published_at.astimezone(PACIFIC).date().isoformat(),
            "endDate": datetime.now(PACIFIC).date().isoformat(),
            "filters": f"video=={video.id}",
        }
        days = self._report(
            **span,
            dimensions="day",
            metrics="views,estimatedMinutesWatched,averageViewPercentage,subscribersGained,subscribersLost,shares",
            sort="day",
        )
        views = sum(int(r.get("views") or 0) for r in days)
        minutes = sum(int(r.get("estimatedMinutesWatched") or 0) for r in days)
        weighted_pct = sum((r.get("averageViewPercentage") or 0) * (r.get("views") or 0) for r in days)
        result = VideoAnalytics(
            views=views,
            minutes_watched=minutes,
            avg_view_duration=round(minutes * 60 / views) if views else 0,
            avg_view_percent=weighted_pct / views if views else None,
            subs_gained=sum(int(r.get("subscribersGained") or 0) for r in days),
            subs_lost=sum(int(r.get("subscribersLost") or 0) for r in days),
            shares=sum(int(r.get("shares") or 0) for r in days),
            through=date.fromisoformat(days[-1]["day"]) if days else None,
            daily=[(date.fromisoformat(r["day"]), int(r.get("views") or 0)) for r in days[-28:]],
        )

        # These two are often empty or refused for very new videos; the report goes on without them.
        try:
            rows = self._report(**span, dimensions="elapsedVideoTimeRatio", metrics="audienceWatchRatio")
            result.retention = [(float(r["elapsedVideoTimeRatio"]), float(r["audienceWatchRatio"])) for r in rows]
        except YouTubeError as exc:
            log.warning("retention for %s unavailable: %s", video.id, exc)
        try:
            rows = self._report(**span, dimensions="insightTrafficSourceType", metrics="views", sort="-views")
            result.traffic = [(r["insightTrafficSourceType"], int(r.get("views") or 0)) for r in rows]
        except YouTubeError as exc:
            log.warning("traffic sources for %s unavailable: %s", video.id, exc)
        return result
