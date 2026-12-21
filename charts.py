"""One PNG dashboard per video: live views, views per day, audience retention, traffic sources.

Chart text is English on purpose: matplotlib cannot shape Persian letters. Persian text goes in the Telegram caption.
"""

from __future__ import annotations

import io
from datetime import datetime
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")

import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.ticker import FuncFormatter, PercentFormatter  # noqa: E402

from youtube import Video, VideoAnalytics  # noqa: E402

SURFACE = "#ffffff"
TEXT = "#191919"
MUTED = "#666666"
GRID = "#e6e6e6"
SERIES = "#257de0"

TRAFFIC_NAMES = {
    "SHORTS": "Shorts feed",
    "YT_SEARCH": "YouTube search",
    "RELATED_VIDEO": "Suggested videos",
    "BROWSE": "Browse / Home",
    "SUBSCRIBER": "Subscriptions",
    "NOTIFICATION": "Notifications",
    "EXT_URL": "External sites",
    "NO_LINK_OTHER": "Direct / unknown",
    "PLAYLIST": "Playlists",
    "YT_CHANNEL": "Channel pages",
    "YT_OTHER_PAGE": "Other YouTube pages",
    "END_SCREEN": "End screens",
    "HASHTAGS": "Hashtag pages",
    "SOUND_PAGE": "Sound pages",
    "ANNOTATION": "Cards",
    "CAMPAIGN_CARD": "Campaign cards",
    "ADVERTISING": "Ads",
    "LIVE_REDIRECT": "Live redirects",
    "PRODUCT_PAGE": "Product pages",
    "VIDEO_REMIXES": "Remixes",
    "SHORTS_CONTENT_LINKS": "Links in Shorts",
    "OTHER": "Other",
}


def traffic_name(source: str) -> str:
    return TRAFFIC_NAMES.get(source, source.replace("_", " ").title())


def clock(seconds: float) -> str:
    seconds = int(round(seconds))
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def _compact(value: float, _pos=None) -> str:
    for unit, size in (("M", 1e6), ("K", 1e3)):
        if abs(value) >= size:
            return f"{value / size:.1f}".rstrip("0").rstrip(".") + unit
    return f"{value:.0f}"


def _style(ax, title: str) -> None:
    ax.set_facecolor(SURFACE)
    ax.set_title(title, loc="left", fontsize=12, color=TEXT, fontweight="bold", pad=10)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(colors=MUTED, labelsize=9, length=0)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def _empty(ax, message: str) -> None:
    ax.set_xticks([])
    ax.set_yticks([])
    ax.grid(False)
    ax.spines["bottom"].set_visible(False)
    ax.text(0.5, 0.5, message, ha="center", va="center", color=MUTED, fontsize=10, transform=ax.transAxes)


def _date_axis(ax, tz: ZoneInfo | None = None) -> None:
    locator = mdates.AutoDateLocator(tz=tz, maxticks=6)
    ax.xaxis.set_major_locator(locator)
    ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator, tz=tz))


def _live(ax, points: list[tuple[int, int]], tz: ZoneInfo) -> None:
    _style(ax, "Views, live (recorded by the bot)")
    if len(points) < 2:
        _empty(ax, "Collecting data...\nThis fills in as the bot keeps updating.")
        return
    xs = [datetime.fromtimestamp(t, tz) for t, _ in points]
    ys = [v for _, v in points]
    ax.plot(xs, ys, color=SERIES, linewidth=2)
    ax.plot(xs[-1], ys[-1], "o", color=SERIES, markersize=8, markeredgecolor=SURFACE, markeredgewidth=2)
    ax.annotate(f"{ys[-1]:,}", (xs[-1], ys[-1]), textcoords="offset points", xytext=(-8, 8), ha="right", color=TEXT, fontsize=9)
    _date_axis(ax, tz)
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:,.0f}"))  # full numbers: growth is small vs the total
    ax.yaxis.get_major_locator().set_params(integer=True)
    ax.margins(x=0.03, y=0.15)


def _daily(ax, analytics: VideoAnalytics | None, note: str) -> None:
    _style(ax, "Views per day (YouTube Analytics)")
    if analytics is None or not analytics.daily:
        _empty(ax, note if analytics is None else "No data yet.\nYouTube Analytics runs about 2 days behind.")
        return
    days = [d for d, _ in analytics.daily]
    views = [v for _, v in analytics.daily]
    xs = range(len(days))
    ax.bar(xs, views, width=0.8, color=SERIES, edgecolor=SURFACE, linewidth=2)
    peak = max(xs, key=views.__getitem__)
    ax.annotate(f"{views[peak]:,}", (peak, views[peak]), textcoords="offset points", xytext=(0, 4), ha="center", color=TEXT, fontsize=9)
    step = -(-len(days) // 7)  # at most ~7 date labels
    ax.set_xticks(list(xs)[::step], [f"{d:%b} {d.day}" for d in days[::step]])
    ax.set_xlim(-0.6, max(len(days), 7) - 0.4)  # keep bars narrow while there are only a few days
    ax.yaxis.set_major_formatter(FuncFormatter(_compact))
    ax.set_ylim(0, max(views) * 1.15 or 1)


def _retention(ax, analytics: VideoAnalytics | None, duration: int, note: str) -> None:
    _style(ax, "Audience retention")
    if analytics is None or not analytics.retention:
        _empty(ax, note if analytics is None else "No retention data yet.")
        return
    xs = [ratio * duration if duration else ratio * 100 for ratio, _ in analytics.retention]
    ys = [watch * 100 for _, watch in analytics.retention]
    ax.plot(xs, ys, color=SERIES, linewidth=2)
    ax.fill_between(xs, ys, color=SERIES, alpha=0.12, linewidth=0)
    ax.set_xlim(0, duration or 100)
    ax.set_ylim(bottom=0, top=max(100, max(ys) * 1.1))
    ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: clock(v)) if duration else PercentFormatter())
    ax.yaxis.set_major_formatter(PercentFormatter(decimals=0))
    ax.set_xlabel("position in video", color=MUTED, fontsize=9)
    ax.set_ylabel("viewers still watching", color=MUTED, fontsize=9)


def _traffic(ax, analytics: VideoAnalytics | None, note: str) -> None:
    _style(ax, "Where the views come from")
    total = sum(v for _, v in analytics.traffic) if analytics else 0
    if analytics is None or total == 0:
        _empty(ax, note if analytics is None else "No traffic data yet.")
        return
    rows = analytics.traffic[:5]
    rest = sum(v for _, v in analytics.traffic[5:])
    if rest:
        rows.append(("OTHER", rest))
    names = [traffic_name(source) for source, _ in rows]
    values = [v for _, v in rows]
    ax.barh(range(len(rows)), values, height=0.6, color=SERIES, edgecolor=SURFACE, linewidth=2)
    ax.set_yticks(range(len(rows)), names, color=TEXT, fontsize=10)
    ax.invert_yaxis()
    for i, v in enumerate(values):
        ax.text(v, i, f"  {v / total:.0%}  ({v:,})", va="center", color=TEXT, fontsize=9)
    ax.set_xlim(0, max(values) * 1.45)
    ax.set_xticks([])
    ax.grid(False)
    ax.spines["bottom"].set_visible(False)


def video_dashboard(
    position: int,
    video: Video,
    points: list[tuple[int, int]],
    analytics: VideoAnalytics | None,
    analytics_note: str,
    tz: ZoneInfo,
    now: datetime,
) -> bytes:
    """points: (unix time, views) the bot recorded. analytics_note: shown in the analytics panels when analytics is None."""
    fig, axes = plt.subplots(2, 2, figsize=(12, 7.4), dpi=100, facecolor=SURFACE)
    kind = "Short" if video.is_short else "Video"
    fig.text(
        0.012, 0.975,
        f"#{position} latest  ·  {kind}  ·  {clock(video.duration)}  ·  published {video.published_at.astimezone(tz):%Y-%m-%d}",
        ha="left", va="top", color=TEXT, fontsize=13, fontweight="bold",
    )
    fig.text(0.988, 0.975, f"updated {now:%Y-%m-%d %H:%M}", ha="right", va="top", color=MUTED, fontsize=10)

    _live(axes[0][0], points, tz)
    _daily(axes[0][1], analytics, analytics_note)
    _retention(axes[1][0], analytics, video.duration, analytics_note)
    _traffic(axes[1][1], analytics, analytics_note)

    fig.tight_layout(rect=(0, 0, 1, 0.94), h_pad=3, w_pad=4)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=SURFACE)
    plt.close(fig)
    return buf.getvalue()
