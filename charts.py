"""Plot panels for the video cards, drawn with matplotlib and returned as images.

Panels have no titles or words: matplotlib cannot shape Persian letters, so the card (card.py) writes the
Persian headings with Pillow. Tick labels here are only digits, which need no shaping, set in the bundled font.
"""

from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt  # noqa: E402
from matplotlib import font_manager  # noqa: E402
from matplotlib.ticker import FuncFormatter, MaxNLocator  # noqa: E402
from PIL import Image  # noqa: E402

import persian as fa  # noqa: E402
from youtube import VideoAnalytics  # noqa: E402

FONT_DIR = Path(__file__).resolve().parent / "fonts"
for _weight in ("Regular", "Bold"):
    font_manager.fontManager.addfont(str(FONT_DIR / f"ReportSans-{_weight}.ttf"))

SURFACE = "#ffffff"
TEXT = "#191919"
MUTED = "#666666"
GRID = "#e6e6e6"
SERIES = "#257de0"


def _figure(width: int, height: int, scale: int):
    """A figure exactly width x height pixels at the given scale."""
    fig, ax = plt.subplots(figsize=(width / 100, height / 100), dpi=100 * scale, facecolor=SURFACE)
    ax.set_facecolor(SURFACE)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(colors=MUTED, labelsize=11, length=0, pad=6)
    for label in ax.get_xticklabels() + ax.get_yticklabels():
        label.set_fontfamily("Report Sans")
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    return fig, ax


def _image(fig) -> Image.Image:
    for label in fig.axes[0].get_xticklabels() + fig.axes[0].get_yticklabels():
        label.set_fontfamily("Report Sans")
    fig.subplots_adjust(left=0.09, right=0.95, top=0.95, bottom=0.14)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=SURFACE)
    plt.close(fig)
    buf.seek(0)
    return Image.open(buf).convert("RGB")


def _fa_ticks(fmt):
    return FuncFormatter(lambda value, _pos: fa.digits(fmt(value)))


def _time_ticks(start: int, end: int, tz: ZoneInfo) -> list[int]:
    """Round local times (quarter hours up to whole days) between start and end, at most about 6."""
    span = max(60, end - start) / 60
    step = next((s for s in (15, 30, 60, 120, 180, 240, 360, 480, 720) if span / s <= 6), 1440)
    t = datetime.fromtimestamp(start, tz).replace(second=0, microsecond=0)
    t = t.replace(minute=t.minute - t.minute % 15)
    ticks = []
    while t.timestamp() <= end:
        if t.timestamp() >= start and (t.hour * 60 + t.minute) % step == 0:
            ticks.append(int(t.timestamp()))
        t = datetime.fromtimestamp(t.timestamp() + 900, tz)
    return ticks


def live_views(points: list[tuple[int, int]], tz: ZoneInfo, width: int, height: int, scale: int) -> Image.Image:
    """Total views over time, from the bot's own snapshots (at least two)."""
    fig, ax = _figure(width, height, scale)
    xs = [t for t, _ in points]
    ys, top = [], 0
    for _, views in points:  # a total never really drops; YouTube's count just wobbles between requests
        top = max(top, views)
        ys.append(top)
    ax.plot(xs, ys, color=SERIES, linewidth=2.2)
    ax.fill_between(xs, ys, min(ys), color=SERIES, alpha=0.08, linewidth=0)
    ax.plot(xs[-1], ys[-1], "o", color=SERIES, markersize=8, markeredgecolor=SURFACE, markeredgewidth=2)
    ax.set_xticks(_time_ticks(xs[0], xs[-1], tz))
    ax.xaxis.set_major_formatter(_fa_ticks(lambda t: f"{datetime.fromtimestamp(t, tz):%H:%M}"))
    ax.yaxis.set_major_locator(MaxNLocator(nbins=4, integer=True))
    ax.yaxis.set_major_formatter(_fa_ticks(lambda v: f"{v:,.0f}"))
    ax.margins(x=0.02, y=0.18)
    return _image(fig)


def daily_views(analytics: VideoAnalytics, width: int, height: int, scale: int) -> Image.Image:
    days = [d for d, _ in analytics.daily]
    views = [v for _, v in analytics.daily]
    fig, ax = _figure(width, height, scale)
    xs = range(len(days))
    ax.bar(xs, views, width=0.72, color=SERIES, edgecolor=SURFACE, linewidth=2)
    peak = max(xs, key=views.__getitem__)
    ax.annotate(fa.num(views[peak]), (peak, views[peak]), textcoords="offset points", xytext=(0, 4),
                ha="center", color=TEXT, fontsize=11, fontfamily="Report Sans")
    step = -(-len(days) // 7)  # at most ~7 day labels
    ax.set_xticks(list(xs)[::step], [fa.digits(str(fa.jalali(d)[2])) for d in days[::step]])
    ax.set_xlim(-0.6, max(len(days), 7) - 0.4)  # keep bars narrow while there are only a few days
    ax.yaxis.set_major_locator(MaxNLocator(nbins=4, integer=True))
    ax.yaxis.set_major_formatter(_fa_ticks(lambda v: f"{v:,.0f}"))
    ax.set_ylim(0, max(views) * 1.2 or 1)
    return _image(fig)


def retention(analytics: VideoAnalytics, duration: int, width: int, height: int, scale: int) -> Image.Image:
    xs = [ratio * duration if duration else ratio * 100 for ratio, _ in analytics.retention]
    ys = [watch * 100 for _, watch in analytics.retention]
    fig, ax = _figure(width, height, scale)
    ax.plot(xs, ys, color=SERIES, linewidth=2.2)
    ax.fill_between(xs, ys, color=SERIES, alpha=0.12, linewidth=0)
    ax.set_xlim(0, duration or 100)
    ax.set_ylim(bottom=0, top=max(100, max(ys) * 1.1))
    ax.xaxis.set_major_locator(MaxNLocator(nbins=5))
    ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: fa.clock(v) if duration else fa.digits(f"{v:.0f}")))
    ax.yaxis.set_major_locator(MaxNLocator(nbins=4))
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: "٪" + fa.digits(f"{v:.0f}")))
    return _image(fig)
