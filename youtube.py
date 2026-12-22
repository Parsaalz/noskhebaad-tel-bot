"""YouTube Data API v3 (channel and video numbers), YouTube Analytics API v2 (owner-only numbers) and the
YouTube Reporting API (thumbnail impressions and click-through rate), over plain HTTPS."""

from __future__ import annotations

import csv
import io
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
REPORTING_API = "https://youtubereporting.googleapis.com/v1"
REACH_REPORT = "channel_reach_basic_a1"  # impressions and CTR per video per day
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
    engaged_views: int | None = None


@dataclass
class Audience:
    """Who watched the channel over the last `days` days."""

    days: int
    subscribed_views: int | None = None
    unsubscribed_views: int | None = None
    countries: list[tuple[str, int]] = field(default_factory=list)  # (ISO code, views), biggest first
    devices: list[tuple[str, int]] = field(default_factory=list)  # (deviceType, views)
    age_gender: list[tuple[str, str, float]] = field(default_factory=list)  # (ageGroup, gender, % of viewers)
    search_terms: list[tuple[str, int]] = field(default_factory=list)  # (YouTube search term, views)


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
    engaged_views: int | None = None
    subscribed_views: int | None = None  # views by people subscribed to the channel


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
            metrics="views,estimatedMinutesWatched,averageViewDuration,subscribersGained,subscribersLost,likes,comments,shares,engagedViews",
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
            engaged_views=metric("engagedViews"),
        )

    def audience(self, days: int) -> Audience:
        """Country, device, age/gender, subscribed status and search terms. Each part is optional."""
        end = datetime.now(PACIFIC).date()
        span = {"startDate": (end - timedelta(days=days - 1)).isoformat(), "endDate": end.isoformat()}
        result = Audience(days=days)
        failed = []

        def part(name: str, **params) -> list[dict]:
            try:
                return self._report(**span, **params)
            except YouTubeError as exc:
                log.warning("audience %s unavailable: %s", name, exc)
                failed.append(name)
                return []

        status = {r["subscribedStatus"]: int(r.get("views") or 0)
                  for r in part("subscribed status", dimensions="subscribedStatus", metrics="views")}
        if status:
            result.subscribed_views = status.get("SUBSCRIBED", 0)
            result.unsubscribed_views = status.get("UNSUBSCRIBED", 0)
        result.countries = [(r["country"], int(r.get("views") or 0))
                            for r in part("countries", dimensions="country", metrics="views", sort="-views", maxResults=25)]
        result.devices = [(r["deviceType"], int(r.get("views") or 0))
                          for r in part("devices", dimensions="deviceType", metrics="views", sort="-views")]
        result.age_gender = sorted(
            ((r["ageGroup"], r["gender"], float(r.get("viewerPercentage") or 0))
             for r in part("age and gender", dimensions="ageGroup,gender", metrics="viewerPercentage")),
            key=lambda row: -row[2],
        )
        result.search_terms = [
            (r["insightTrafficSourceDetail"], int(r.get("views") or 0))
            for r in part("search terms", dimensions="insightTrafficSourceDetail", metrics="views", sort="-views",
                          filters="insightTrafficSourceType==YT_SEARCH", maxResults=10)
        ]
        if len(failed) == 5:
            raise YouTubeError("every audience query failed")
        return result

    def video(self, video: Video) -> VideoAnalytics:
        span = {
            "startDate": video.published_at.astimezone(PACIFIC).date().isoformat(),
            "endDate": datetime.now(PACIFIC).date().isoformat(),
            "filters": f"video=={video.id}",
        }
        days = self._report(
            **span,
            dimensions="day",
            metrics="views,estimatedMinutesWatched,averageViewPercentage,subscribersGained,subscribersLost,shares,engagedViews",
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
            engaged_views=sum(int(r.get("engagedViews") or 0) for r in days),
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
        try:
            rows = self._report(**span, dimensions="subscribedStatus", metrics="views")
            if rows:
                result.subscribed_views = sum(int(r.get("views") or 0) for r in rows if r["subscribedStatus"] == "SUBSCRIBED")
        except YouTubeError as exc:
            log.warning("subscribed status for %s unavailable: %s", video.id, exc)
        return result


@dataclass
class Reach:
    impressions: int
    clicks: float  # impressions x click-through rate

    @property
    def ctr(self) -> float | None:
        return self.clicks / self.impressions if self.impressions else None


class YouTubeReach:
    """Thumbnail impressions and click-through rate, which only the YouTube Reporting API has.

    YouTube writes one CSV per day for a reporting job, about 2 days late (and, for a new job, the 30 days
    before it too). The bot reads each file once and keeps the numbers in its state:
        {"job": id, "checked": unix time, "days": {"YYYY-MM-DD": {"created": time, "videos": {id: [impr, clicks]}}}}
    """

    CHECK_EVERY = 3600  # seconds; new files come once a day
    KEEP_DAYS = 90

    def __init__(self, http: httpx.Client, auth: GoogleAuth):
        self.http = http
        self.auth = auth

    def _call(self, method: str, url: str, **kwargs) -> dict:
        resp = self.http.request(method, url, headers=self.auth.headers(), **kwargs)
        if resp.status_code == 401:
            self.auth.forget()
        return _json(resp)

    def ensure_job(self, job_id: str | None) -> str:
        """The id of this channel's reach job, creating the job the first time."""
        if job_id:
            return job_id
        for job in self._call("GET", f"{REPORTING_API}/jobs").get("jobs", []):
            if job.get("reportTypeId") == REACH_REPORT:
                return job["id"]
        job = self._call("POST", f"{REPORTING_API}/jobs", json={"reportTypeId": REACH_REPORT, "name": "Telegram report bot"})
        log.info("created YouTube reporting job %s (first numbers in about 2 days)", job["id"])
        return job["id"]

    def update(self, saved: dict | None, now: float) -> dict:
        """Read any new daily files into the saved numbers. Returns the new state for "reach"."""
        state = {"job": None, "checked": 0, "days": {}, **(saved or {})}
        if now - state["checked"] < self.CHECK_EVERY:
            return state
        state["job"] = self.ensure_job(state["job"])
        reports, token = [], None
        try:
            while True:
                page = self._call("GET", f"{REPORTING_API}/jobs/{state['job']}/reports",
                                  params={"pageToken": token} if token else None)
                reports += page.get("reports", [])
                token = page.get("nextPageToken")
                if not token:
                    break
        except YouTubeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            log.warning("YouTube reporting job %s is gone; a new one is made next time", state["job"])
            return {**state, "job": None, "checked": 0}
        days = state["days"]
        for report in sorted(reports, key=lambda r: r["createTime"]):
            start = datetime.fromisoformat(report["startTime"].replace("Z", "+00:00"))
            day = start.astimezone(PACIFIC).date().isoformat()
            if day in days and days[day]["created"] >= report["createTime"]:
                continue  # already read this file (or a newer one for the same day)
            days[day] = {"created": report["createTime"], "videos": self._download(report["downloadUrl"])}
        cutoff = (datetime.now(PACIFIC).date() - timedelta(days=self.KEEP_DAYS)).isoformat()
        state["days"] = {d: v for d, v in sorted(days.items()) if d >= cutoff}
        state["checked"] = now
        return state

    def _download(self, url: str) -> dict[str, list[float]]:
        resp = self.http.get(url, headers=self.auth.headers(), timeout=60)
        if resp.status_code != 200:
            raise YouTubeError(f"HTTP {resp.status_code} downloading a reach report")
        rows = list(csv.DictReader(io.StringIO(resp.text)))
        # CTR is documented as clicks / impressions (a fraction); read it as a percentage if any value is over 1.
        ctrs = [float(r.get("video_thumbnail_impressions_ctr") or 0) for r in rows]
        scale = 100 if any(c > 1 for c in ctrs) else 1
        videos: dict[str, list[float]] = {}
        for row, ctr in zip(rows, ctrs):
            impressions = int(float(row.get("video_thumbnail_impressions") or 0))
            total = videos.setdefault(row["video_id"], [0, 0.0])
            total[0] += impressions
            total[1] += impressions * ctr / scale
        return videos


def reach_totals(state: dict | None, video_id: str | None = None, days: int | None = None) -> tuple[Reach | None, date | None]:
    """Impressions and clicks summed from the saved daily numbers: one video (or all), the last `days` days (or all).
    Also returns the last day there is a file for. (None, None) until the first file arrives."""
    saved = (state or {}).get("days") or {}
    if not saved:
        return None, None
    last = max(saved)
    first = (date.fromisoformat(last) - timedelta(days=days - 1)).isoformat() if days else ""
    impressions, clicks = 0, 0.0
    for day, data in saved.items():
        if day < first:
            continue
        for vid, (impr, clk) in data["videos"].items():
            if video_id is None or vid == video_id:
                impressions += impr
                clicks += clk
    return Reach(impressions, clicks), date.fromisoformat(last)
