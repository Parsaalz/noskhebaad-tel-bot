"""Persian report cards (PNG): one per video (live numbers, YouTube Analytics, charts) and one for the
channel's audience (countries, devices, age and gender, search terms, impressions and click-through rate).

Drawn with Pillow at twice the output size and scaled down, so edges stay smooth. Persian needs Pillow's
raqm layout (HarfBuzz + FriBiDi); without it the letters would come out unjoined.
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont, features

import charts
import persian as fa
from youtube import Audience, PeriodAnalytics, Reach, Video, VideoAnalytics

log = logging.getLogger("ytbot")

FONT_DIR = Path(__file__).resolve().parent / "fonts"
if not features.check("raqm"):
    log.warning("Pillow has no raqm layout here; Persian text in the images will not join up (install libfribidi)")

WIDTH = 1200  # output width in pixels
K = 2  # drawing scale
M = 56  # side margin
GAP = 16

SURFACE = (255, 255, 255)
TEXT = (25, 25, 25)
MUTED = (102, 102, 102)
GRID = (230, 230, 230)
TILE = (244, 246, 249)
SERIES = (37, 125, 224)
SERIES_SOFT = (232, 241, 252)

TRAFFIC = {
    "SHORTS": "فید شورتس",
    "YT_SEARCH": "سرچ یوتیوب",
    "RELATED_VIDEO": "ویدیوهای پیشنهادی",
    "BROWSE": "صفحه‌ی اصلی",
    "SUBSCRIBER": "سابسکرایب‌ها",
    "NOTIFICATION": "نوتیفیکیشن",
    "EXT_URL": "سایت‌ها و اپ‌ها",
    "NO_LINK_OTHER": "مستقیم / نامشخص",
    "PLAYLIST": "پلی‌لیست",
    "YT_CHANNEL": "صفحه‌ی چنل",
    "YT_OTHER_PAGE": "صفحه‌های دیگر یوتیوب",
    "HASHTAGS": "صفحه‌ی هشتگ",
    "END_SCREEN": "اند اسکرین",
    "SOUND_PAGE": "صفحه‌ی صدا",
    "ANNOTATION": "کارت‌ها",
    "ADVERTISING": "تبلیغات",
    "SHORTS_CONTENT_LINKS": "لینک داخل شورت",
    "OTHER": "بقیه",
}


COUNTRIES = {
    "IR": "ایران", "DE": "آلمان", "US": "آمریکا", "NL": "هلند", "GB": "انگلیس", "CA": "کانادا", "FR": "فرانسه",
    "TR": "ترکیه", "AE": "امارات", "SE": "سوئد", "AU": "استرالیا", "IT": "ایتالیا", "ES": "اسپانیا",
    "AT": "اتریش", "CH": "سوئیس", "BE": "بلژیک", "DK": "دانمارک", "NO": "نروژ", "FI": "فنلاند",
    "IQ": "عراق", "AF": "افغانستان", "TJ": "تاجیکستان", "IN": "هند", "PK": "پاکستان", "RU": "روسیه",
    "JP": "ژاپن", "KR": "کره جنوبی", "CN": "چین", "SA": "عربستان", "QA": "قطر", "KW": "کویت", "OM": "عمان",
    "BH": "بحرین", "AM": "ارمنستان", "AZ": "آذربایجان", "GE": "گرجستان", "BR": "برزیل", "MX": "مکزیک",
    "IE": "ایرلند", "PL": "لهستان", "CZ": "چک", "HU": "مجارستان", "RO": "رومانی", "UA": "اوکراین",
    "MY": "مالزی", "ID": "اندونزی", "SG": "سنگاپور", "TH": "تایلند", "NZ": "نیوزیلند", "PT": "پرتغال",
    "GR": "یونان", "CY": "قبرس", "LU": "لوکزامبورگ", "UZ": "ازبکستان", "KZ": "قزاقستان", "TM": "ترکمنستان",
    "LB": "لبنان", "SY": "سوریه", "JO": "اردن", "EG": "مصر", "ZA": "آفریقای جنوبی",
}
DEVICES = {
    "MOBILE": "موبایل", "DESKTOP": "کامپیوتر", "TABLET": "تبلت", "TV": "تلویزیون",
    "GAME_CONSOLE": "کنسول بازی", "UNKNOWN_PLATFORM": "نامشخص",
}
GENDERS = {"male": "مرد", "female": "زن", "user_specified": "سایر"}


def traffic_name(source: str) -> str:
    return TRAFFIC.get(source, source.replace("_", " ").title())


def age_name(group: str) -> str:
    """age25-34 -> ۲۵ تا ۳۴ سال, age65- -> ۶۵+ سال"""
    span = group.removeprefix("age")
    low, _, high = span.partition("-")
    return f"{fa.digits(low)} تا {fa.digits(high)} سال" if high else f"{fa.digits(low)}+ سال"


_fonts: dict[tuple[int, bool], ImageFont.FreeTypeFont] = {}


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    key = (size, bold)
    if key not in _fonts:
        name = "ReportSans-Bold.ttf" if bold else "ReportSans-Regular.ttf"
        _fonts[key] = ImageFont.truetype(str(FONT_DIR / name), size * K, layout_engine=ImageFont.Layout.RAQM)
    return _fonts[key]


class Canvas:
    """Coordinates in output pixels; drawn at K times that."""

    def __init__(self, height: int = 3000):
        self.img = Image.new("RGB", (WIDTH * K, height * K), SURFACE)
        self.d = ImageDraw.Draw(self.img)

    def text(self, x: float, y: float, s: str, size: int, bold=False, fill=TEXT, anchor="ra") -> None:
        self.d.text((x * K, y * K), s, font=_font(size, bold), fill=fill, anchor=anchor, direction="rtl")

    def width(self, s: str, size: int, bold=False) -> float:
        return _font(size, bold).getlength(s, direction="rtl") / K

    def box(self, x0, y0, x1, y1, fill, radius=14) -> None:
        self.d.rounded_rectangle([x0 * K, y0 * K, x1 * K, y1 * K], radius=radius * K, fill=fill)

    def line(self, x0, y0, x1, y1, fill=GRID, width=2) -> None:
        self.d.line([x0 * K, y0 * K, x1 * K, y1 * K], fill=fill, width=width * K)

    def paste(self, image: Image.Image, x: float, y: float) -> None:
        self.img.paste(image, (int(x * K), int(y * K)))

    def wrap(self, s: str, size: int, bold: bool, max_width: float, max_lines: int) -> list[str]:
        words, lines, current = s.split(), [], ""
        for word in words:
            trial = f"{current} {word}".strip()
            if self.width(trial, size, bold) <= max_width or not current:
                current = trial
            else:
                lines.append(current)
                current = word
        if current:
            lines.append(current)
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            while lines[-1] and self.width(lines[-1] + "…", size, bold) > max_width:
                lines[-1] = lines[-1].rsplit(" ", 1)[0] if " " in lines[-1] else lines[-1][:-1]
            lines[-1] += "…"
        return lines

    def png(self, height: int) -> bytes:
        out = self.img.crop((0, 0, WIDTH * K, height * K)).resize((WIDTH, height), Image.LANCZOS)
        buf = io.BytesIO()
        out.save(buf, format="PNG", optimize=True)
        return buf.getvalue()


@dataclass
class Tile:
    label: str
    value: str
    note: str = ""
    small: bool = False  # a word rather than a number


def _tiles(c: Canvas, y: float, tiles: list[Tile], cols: int = 3) -> float:
    """A grid of number tiles, filled right to left. Returns the y below it."""
    w = (WIDTH - 2 * M - (cols - 1) * GAP) / cols
    h = 124
    for i, tile in enumerate(tiles):
        row, col = divmod(i, cols)
        x1 = WIDTH - M - col * (w + GAP)
        top = y + row * (h + GAP)
        c.box(x1 - w, top, x1, top + h, TILE)
        c.text(x1 - 22, top + 20, tile.label, 19, fill=MUTED)
        c.text(x1 - 22, top + 50, tile.value, 26 if tile.small else 36, bold=True)
        if tile.note:
            c.text(x1 - 22, top + 96, tile.note, 16, fill=SERIES if tile.note.startswith("▲") else MUTED)
    rows = -(-len(tiles) // cols)
    return y + rows * h + (rows - 1) * GAP


def _heading(c: Canvas, y: float, title: str, aside: str = "") -> float:
    c.text(WIDTH - M, y, title, 24, bold=True)
    if aside:
        c.text(WIDTH - M - c.width(title, 24, True) - 14, y + 6, aside, 17, fill=MUTED)
    return y + 48


def _note(c: Canvas, y: float, message: str) -> float:
    c.box(M, y, WIDTH - M, y + 76, TILE)
    c.text(WIDTH - M - 24, y + 24, message, 19, fill=MUTED)
    return y + 76


def _top(rows: list[tuple[str, float]], keep: int) -> list[tuple[str, float]]:
    """The biggest `keep` rows, the rest folded into one "OTHER" row."""
    rows = sorted(rows, key=lambda row: -row[1])
    rest = sum(v for _, v in rows[keep:])
    return rows[:keep] + ([("OTHER", rest)] if rest else [])


def _bars(c: Canvas, y: float, rows: list[tuple[str, float]], right: float = WIDTH - M, width: float = WIDTH - 2 * M,
          label_w: float = 250, counts: bool = True, percent_of: float | None = None) -> float:
    """Labelled horizontal bars, right to left. rows: (Persian label, value). Shows each row's share of the
    total (or of `percent_of`), plus the value itself when `counts`. Returns the y below the list."""
    total = percent_of if percent_of is not None else sum(v for _, v in rows)
    row_h = 46
    bar_right = right - label_w
    bar_room = width - label_w - (120 if counts else 70)
    biggest = max((v for _, v in rows), default=0) or 1
    for i, (label, value) in enumerate(rows):
        top = y + i * row_h
        c.text(right, top + 8, label, 19)
        length = max(6, bar_room * value / biggest)
        c.box(bar_right - length, top + 8, bar_right, top + 34, SERIES, radius=6)
        share = fa.pct(value / total, 1 if value / total < 0.01 else 0) if total else ""
        c.text(bar_right - length - 12, top + 8, f"{share}  ({fa.num(value)})" if counts else share, 17, fill=MUTED)
    return y + len(rows) * row_h


def _traffic(c: Canvas, y: float, analytics: VideoAnalytics) -> float:
    rows = [(traffic_name(source), views) for source, views in _top(analytics.traffic, 5)]
    return _bars(c, y, rows)


def _footer(c: Canvas, y: float, now: datetime) -> bytes:
    y += 14
    c.line(M, y, WIDTH - M, y)
    y += 18
    c.text(WIDTH - M, y, f"آخرین آپدیت: ساعت {fa.digits(f'{now:%H:%M}')}  |  {fa.jdate(now.date())}", 17, fill=MUTED)
    c.text(M, y, "نسخه بعد", 17, bold=True, fill=MUTED, anchor="la")
    return c.png(int(y + 48))


def _reach_tiles(reach: Reach | None, through: date | None) -> list[Tile]:
    if reach is None:
        return [Tile("ایمپرشن تامبنیل", "…", "حدود ۲ روز دیگه میاد"), Tile("نرخ کلیک (CTR)", "…", "حدود ۲ روز دیگه میاد")]
    until = f"تا {fa.jdate(through)}" if through else ""
    ctr = "—" if reach.ctr is None else fa.pct(reach.ctr, 1)
    return [Tile("ایمپرشن تامبنیل", fa.num(reach.impressions), until), Tile("نرخ کلیک (CTR)", ctr, until)]


def _share_note(part: int | None, whole: int, of: str) -> str:
    return f"{fa.pct(part / whole)} {of}" if part is not None and whole else ""


def video_card(
    position: int,
    video: Video,
    points: list[tuple[int, int]],
    previous_views: int | None,
    views_hour: int | None,
    views_day: int | None,
    analytics: VideoAnalytics | None,
    analytics_note: str,
    reach: Reach | None,
    reach_through: date | None,
    tz: ZoneInfo,
    now: datetime,
) -> bytes:
    """points: (unix time, views) snapshots the bot recorded. analytics_note: why analytics is missing, if it is.
    reach: this video's thumbnail impressions so far (None before the Reporting API has any)."""
    c = Canvas()
    y = 44.0

    # Title row: a numbered blue dot, then the title, right to left.
    c.box(WIDTH - M - 52, y, WIDTH - M, y + 52, SERIES, radius=26)
    c.text(WIDTH - M - 26, y + 26, fa.digits(str(position)), 26, bold=True, fill=SURFACE, anchor="mm")
    lines = c.wrap(fa.title(video.title, emoji=False), 30, True, WIDTH - 2 * M - 70, 2)
    for i, line in enumerate(lines):
        c.text(WIDTH - M - 70, y + 4 + i * 46, line, 30, bold=True)
    y += max(52, len(lines) * 46) + 18

    kind = "شورت" if video.is_short else "ویدیو"
    kw = c.width(kind, 18, True) + 32
    c.box(WIDTH - M - kw, y, WIDTH - M, y + 36, SERIES_SOFT, radius=18)
    c.text(WIDTH - M - kw / 2, y + 18, kind, 18, bold=True, fill=SERIES, anchor="mm")
    published = video.published_at.astimezone(tz)
    meta = f"{fa.ago(published, now)} منتشر شد  |  {fa.jdate(published.date(), year=True)}  |  مدت {fa.clock(video.duration)}"
    c.text(WIDTH - M - kw - 14, y + 5, meta, 19, fill=MUTED)
    y += 36 + 30
    c.line(M, y, WIDTH - M, y)
    y += 30

    # Live numbers, straight from YouTube.
    y = _heading(c, y, "آمار زنده", "هر ۵ دقیقه به‌روز می‌شه")
    gained = video.views - previous_views if previous_views is not None else 0
    tiles = [
        Tile("بازدید", fa.num(video.views), f"▲{fa.num(gained)} از آپدیت قبل" if gained > 0 else ""),
        Tile("لایک", "—" if video.likes is None else fa.num(video.likes),
             f"نرخ لایک {fa.pct(video.likes / video.views, 1)}" if video.likes is not None and video.views else ""),
        Tile("کامنت", "—" if video.comments is None else fa.num(video.comments)),
        Tile("بازدید ساعت اخیر", "…" if views_hour is None else fa.num(views_hour),
             "در حال جمع‌آوری" if views_hour is None else ""),
        Tile("بازدید ۲۴ ساعت اخیر", "…" if views_day is None else fa.num(views_day),
             "در حال جمع‌آوری" if views_day is None else ""),
        Tile("مدت ویدیو", fa.clock(video.duration)),
    ]
    y = _tiles(c, y, tiles) + 36

    y = _heading(c, y, "روند بازدید", "ثبت‌شده توسط ربات")
    chart_w = WIDTH - 2 * M
    if len(points) >= 2:
        c.paste(charts.live_views(points, tz, chart_w, 260, K), M, y)
        y += 260 + 30
    else:
        y = _note(c, y, "نمودار با آپدیت‌های بعدی کامل می‌شه.") + 30

    # YouTube Analytics (runs about 2 days behind).
    has_data = analytics is not None and (analytics.views or analytics.daily)
    through = f"تا {fa.jdate(analytics.through)}" if has_data and analytics.through else ""
    y = _heading(c, y, "آنالیتیکس یوتیوب", through)
    if has_data:
        tiles = [
            Tile("زمان تماشا", fa.watch_time(analytics.minutes_watched)),
            Tile("میانگین هر بازدید", fa.clock(analytics.avg_view_duration)),
            Tile("درصد دیده‌شده", "—" if analytics.avg_view_percent is None else fa.pct(analytics.avg_view_percent / 100)),
            Tile("بازدید درگیر", "—" if analytics.engaged_views is None else fa.num(analytics.engaged_views),
                 _share_note(analytics.engaged_views, analytics.views, f"از {fa.num(analytics.views)} بازدید")),
            Tile("بازدید مشترک‌ها", "—" if analytics.subscribed_views is None else fa.num(analytics.subscribed_views),
                 _share_note(analytics.subscribed_views, analytics.views, "از کل بازدید")),
            Tile("مشترک جدید", fa.num(analytics.subs_gained),
                 f"لغو اشتراک: {fa.num(analytics.subs_lost)}" if analytics.subs_lost else ""),
            *_reach_tiles(reach, reach_through),
            Tile("اشتراک‌گذاری", fa.num(analytics.shares)),
        ]
        y = _tiles(c, y, tiles) + 36

        half = (chart_w - 24) / 2
        if analytics.daily or analytics.retention:
            c.text(WIDTH - M, y, "بازدید روزانه", 20, bold=True)
            c.text(M + half, y, "ماندگاری مخاطب", 20, bold=True)
            y += 38
            if analytics.daily:
                c.paste(charts.daily_views(analytics, int(half), 230, K), WIDTH - M - half, y)
            else:
                c.text(WIDTH - M - half / 2, y + 100, "هنوز داده‌ای نیست", 18, fill=MUTED, anchor="ma")
            if analytics.retention:
                c.paste(charts.retention(analytics, video.duration, int(half), 230, K), M, y)
            else:
                c.text(M + half / 2, y + 100, "هنوز داده‌ای نیست", 18, fill=MUTED, anchor="ma")
            y += 230 + 30
        if sum(v for _, v in analytics.traffic):
            y = _heading(c, y, "از کجا دیده شده")
            y = _traffic(c, y, analytics) + 16
    else:
        y = _note(c, y, analytics_note)
        y += 16

    return _footer(c, y, now)


def audience_card(
    audience: Audience | None,
    period: PeriodAnalytics | None,
    reach: Reach | None,
    reach_through: date | None,
    note: str,
    tz: ZoneInfo,
    now: datetime,
) -> bytes:
    """The channel's audience over the analytics period. note: shown when there is no audience data."""
    c = Canvas()
    y = 44.0
    c.box(WIDTH - M - 52, y, WIDTH - M, y + 52, SERIES, radius=26)
    for i, h in enumerate((12, 20, 28)):  # a small rising-bars mark, like the channel photo
        x0 = WIDTH - M - 38 + i * 9
        c.box(x0, y + 40 - h, x0 + 6, y + 40, SURFACE, radius=2)
    days = audience.days if audience else (period.days if period else 28)
    c.text(WIDTH - M - 70, y + 4, "مخاطب‌های کانال", 30, bold=True)
    y += 52 + 12
    c.text(WIDTH - M, y, f"{fa.num(days)} روز اخیر، از آنالیتیکس یوتیوب (حدود ۲ روز عقب‌تر از الان)", 19, fill=MUTED)
    y += 30 + 26
    c.line(M, y, WIDTH - M, y)
    y += 30

    if audience is None or period is None:
        y = _note(c, y, note) + 16
        return _footer(c, y, now)

    views = period.views
    sub, unsub = audience.subscribed_views, audience.unsubscribed_views
    y = _heading(c, y, "دیده‌شدن و جذب")
    tiles = [
        *_reach_tiles(reach, reach_through),
        Tile("بازدید درگیر", "—" if period.engaged_views is None else fa.num(period.engaged_views),
             _share_note(period.engaged_views, views, f"از {fa.num(views)} بازدید")),
    ]
    y = _tiles(c, y, tiles) + 36

    if sub is not None and (sub + unsub):
        y = _heading(c, y, "مشترک یا غیرمشترک", "بازدیدها")
        whole = sub + unsub
        bar_w = WIDTH - 2 * M
        sub_w = max(8, bar_w * sub / whole) if sub else 0
        c.box(M, y, WIDTH - M, y + 40, SERIES_SOFT, radius=10)
        if sub:
            c.box(WIDTH - M - sub_w, y, WIDTH - M, y + 40, SERIES, radius=10)
        y += 40 + 14
        c.text(WIDTH - M, y, f"مشترک‌ها: {fa.pct(sub / whole)}  ({fa.num(sub)})", 19, bold=True, fill=SERIES)
        c.text(M, y, f"غیرمشترک‌ها: {fa.pct(unsub / whole)}  ({fa.num(unsub)})", 19, fill=MUTED, anchor="la")
        y += 34 + 30

    half = (WIDTH - 2 * M - 48) / 2
    left_right = M + half
    if audience.countries or audience.devices:
        top = y
        c.text(WIDTH - M, top, "کشورها", 22, bold=True)
        c.text(left_right, top, "دستگاه", 22, bold=True)
        top += 46
        countries = [(COUNTRIES.get(code, code) if code != "OTHER" else "بقیه", v) for code, v in _top(audience.countries, 5)]
        devices = [(DEVICES.get(kind, kind) if kind != "OTHER" else "بقیه", v) for kind, v in _top(audience.devices, 5)]
        end_right = _bars(c, top, countries, WIDTH - M, half, label_w=140) if countries else top
        end_left = _bars(c, top, devices, left_right, half, label_w=140) if devices else top
        y = max(end_right, end_left) + 30

    if audience.age_gender or audience.search_terms:
        top = y
        c.text(WIDTH - M, top, "سن و جنسیت", 22, bold=True)
        c.text(left_right, top, "کلمه‌هایی که سرچ کردن", 22, bold=True)
        top += 46
        end_right = end_left = top
        if audience.age_gender:
            rows = [(f"{GENDERS.get(g, g)}، {age_name(a)}", p) for a, g, p in audience.age_gender[:5]]
            end_right = _bars(c, top, rows, WIDTH - M, half, label_w=190, counts=False, percent_of=100)
        else:
            c.text(WIDTH - M, top + 8, "یوتیوب هنوز به اندازه‌ی کافی داده نداره", 18, fill=MUTED)
            end_right = top + 46
        if audience.search_terms:
            for i, (term, v) in enumerate(audience.search_terms[:6]):
                row = top + i * 46
                c.box(M, row, left_right, row + 38, TILE, radius=10)
                c.text(left_right - 16, row + 8, fa.title(term, 34, emoji=False), 18)
                c.text(M + 16, row + 8, f"{fa.num(v)} بازدید", 17, fill=MUTED, anchor="la")
            end_left = top + min(6, len(audience.search_terms)) * 46
        else:
            c.text(left_right, top + 8, "هنوز کسی از سرچ یوتیوب نرسیده", 18, fill=MUTED)
            end_left = top + 46
        y = max(end_right, end_left) + 20

    return _footer(c, y, now)
