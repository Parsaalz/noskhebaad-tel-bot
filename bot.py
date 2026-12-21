"""Keeps a live YouTube report in a Telegram channel:
one overview message, plus one chart photo with analysis for each of the latest uploads (videos and Shorts).

    python bot.py            # update every INTERVAL_MINUTES (default 5)
    python bot.py --once     # update once and exit (this is what GitHub Actions runs)
    python bot.py --dry-run  # print the texts and save the charts to preview/, post nothing
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from dotenv import load_dotenv

import charts
from youtube import (
    ChannelStats,
    GoogleAuth,
    PeriodAnalytics,
    Video,
    VideoAnalytics,
    YouTubeAnalytics,
    YouTubeData,
    YouTubeError,
)

BASE_DIR = Path(__file__).resolve().parent
log = logging.getLogger("ytbot")

TRAFFIC_FA = {
    "SHORTS": "فید شورتس",
    "YT_SEARCH": "سرچ یوتیوب",
    "RELATED_VIDEO": "ویدیوهای پیشنهادی",
    "BROWSE": "صفحه‌ی اصلی یوتیوب",
    "SUBSCRIBER": "صفحه‌ی سابسکریپشن",
    "NOTIFICATION": "نوتیفیکیشن",
    "EXT_URL": "سایت‌ها و اپ‌های بیرونی",
    "NO_LINK_OTHER": "مستقیم / نامشخص",
    "PLAYLIST": "پلی‌لیست‌ها",
    "YT_CHANNEL": "صفحه‌ی چنل",
    "HASHTAGS": "صفحه‌ی هشتگ",
    "END_SCREEN": "اند اسکرین",
}


# ------------------------------------------------------------------ config


@dataclass
class Config:
    telegram_token: str
    telegram_chat_id: str
    google_token: str | None  # contents of token.json from auth.py
    youtube_api_key: str | None
    youtube_channel_id: str | None
    interval_minutes: float
    recent_videos: int
    analytics_days: int
    history_hours: int
    post_mode: str
    tz: ZoneInfo
    proxy: str | None
    state_file: Path


def _path(value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else BASE_DIR / path


def load_config(need_telegram: bool = True) -> Config:
    load_dotenv(BASE_DIR / ".env")  # real environment variables (GitHub secrets) win over .env

    def env(name: str, default: str = "") -> str:
        return os.environ.get(name, default).strip()

    missing = [n for n in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID") if need_telegram and not env(n)]
    if missing:
        sys.exit(f"Missing: {', '.join(missing)} (see .env.example)")

    google_token = env("GOOGLE_TOKEN_JSON") or None
    token_file = _path(env("GOOGLE_TOKEN_FILE", "token.json"))
    if not google_token and token_file.exists():
        google_token = token_file.read_text()
    if not google_token and not (env("YOUTUBE_API_KEY") and env("YOUTUBE_CHANNEL_ID")):
        sys.exit("No YouTube access: run auth.py (Google sign-in), or set YOUTUBE_API_KEY and YOUTUBE_CHANNEL_ID")

    post_mode = env("POST_MODE", "edit").lower()
    if post_mode not in ("new", "edit"):
        sys.exit("POST_MODE must be 'new' or 'edit'")
    try:
        interval = float(env("INTERVAL_MINUTES", "5"))
        recent = int(env("RECENT_VIDEOS", "3"))
        days = int(env("ANALYTICS_DAYS", "28"))
        history_hours = int(env("HISTORY_HOURS", "48"))
    except ValueError as exc:
        sys.exit(f"Bad number in settings: {exc}")
    if interval <= 0:
        sys.exit("INTERVAL_MINUTES must be more than 0")
    try:
        tz = ZoneInfo(env("TIMEZONE", "Asia/Tehran"))
    except (ZoneInfoNotFoundError, ValueError):
        sys.exit(f"Unknown TIMEZONE: {env('TIMEZONE')}")

    return Config(
        telegram_token=env("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=env("TELEGRAM_CHAT_ID"),
        google_token=google_token,
        youtube_api_key=env("YOUTUBE_API_KEY") or None,
        youtube_channel_id=env("YOUTUBE_CHANNEL_ID") or None,
        interval_minutes=interval,
        recent_videos=max(0, min(recent, 10)),
        analytics_days=max(1, days),
        history_hours=max(1, history_hours),
        post_mode=post_mode,
        tz=tz,
        proxy=env("PROXY") or None,
        state_file=_path(env("STATE_FILE", "state.json")),
    )


# ---------------------------------------------------------------- telegram


class TelegramError(RuntimeError):
    pass


class Telegram:
    def __init__(self, http: httpx.Client, token: str, chat_id: str):
        self.http = http
        self.base = f"https://api.telegram.org/bot{token}"
        self.chat_id = chat_id

    def _call(self, method: str, *, files: dict | None = None, **fields) -> dict:
        url = f"{self.base}/{method}"
        for _ in range(3):
            if files:
                form = {k: v if isinstance(v, str) else json.dumps(v) for k, v in fields.items()}
                resp = self.http.post(url, data=form, files=files, timeout=60)
            else:
                resp = self.http.post(url, json=fields)
            try:
                body = resp.json()
            except ValueError:
                raise TelegramError(f"HTTP {resp.status_code} from Telegram, not JSON") from None
            if body.get("ok"):
                return body["result"]
            retry_after = (body.get("parameters") or {}).get("retry_after")
            if retry_after:
                log.warning("Telegram rate limit, waiting %ss", retry_after)
                time.sleep(retry_after)
                continue
            raise TelegramError(body.get("description") or f"HTTP {resp.status_code}")
        raise TelegramError("still rate limited after 3 tries")

    def send_text(self, text: str) -> int:
        return self._call(
            "sendMessage", chat_id=self.chat_id, text=text, parse_mode="HTML",
            link_preview_options={"is_disabled": True},
        )["message_id"]

    def edit_text(self, message_id: int, text: str) -> None:
        self._call(
            "editMessageText", chat_id=self.chat_id, message_id=message_id, text=text, parse_mode="HTML",
            link_preview_options={"is_disabled": True},
        )

    def send_photo(self, png: bytes, caption: str) -> int:
        return self._call(
            "sendPhoto", chat_id=self.chat_id, caption=caption, parse_mode="HTML",
            files={"photo": ("chart.png", png, "image/png")},
        )["message_id"]

    def edit_photo(self, message_id: int, png: bytes, caption: str) -> None:
        self._call(
            "editMessageMedia", chat_id=self.chat_id, message_id=message_id,
            media={"type": "photo", "media": "attach://chart", "caption": caption, "parse_mode": "HTML"},
            files={"chart": ("chart.png", png, "image/png")},
        )


def _unchanged(exc: TelegramError) -> bool:
    return "not modified" in str(exc).lower()


def _gone(exc: TelegramError) -> bool:
    msg = str(exc).lower()
    return "not found" in msg or "can't be edited" in msg or "message_id_invalid" in msg


# ------------------------------------------------------------------ report


def _delta(now: int | None, before: int | None) -> str:
    """Change since the previous update, as an arrow (a leading +/- gets flipped in right-to-left text)."""
    if now is None or before is None or now == before:
        return ""
    return f" ▲{now - before:,}" if now > before else f" ▼{before - now:,}"


def _age(published: datetime, now: datetime) -> str:
    minutes = max(0, int((now - published).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes} دقیقه"
    if minutes < 48 * 60:
        return f"{minutes // 60} ساعت"
    return f"{minutes // 1440} روز"


def views_since(points: list[tuple[int, int]], seconds: int) -> int | None:
    """Views gained over the last `seconds`, from the bot's own snapshots. None until it has a snapshot that old."""
    if not points:
        return None
    cutoff = points[-1][0] - seconds
    older = [views for ts, views in points if ts <= cutoff]
    return points[-1][1] - older[-1] if older else None


def format_header(
    stats: ChannelStats,
    period: PeriodAnalytics | None,
    period_failed: bool,
    prev_channel: dict | None,
    history: dict[str, list[tuple[int, int]]],
    now: datetime,
) -> str:
    esc = html.escape
    prev = prev_channel or {}
    subs = "مخفی" if stats.subscribers is None else f"{stats.subscribers:,}"
    lines = [
        f"📊 <b>{esc(stats.title)}</b>",
        f"🕐 آخرین آپدیت: {now:%Y-%m-%d  %H:%M}",
        "",
        f"👥 مشترک‌ها: <b>{subs}</b>{_delta(stats.subscribers, prev.get('subscribers'))}",
        f"👁 بازدید کل: <b>{stats.views:,}</b>{_delta(stats.views, prev.get('views'))}",
        f"🎬 ویدیوها: <b>{stats.videos:,}</b>{_delta(stats.videos, prev.get('videos'))}",
    ]

    if period:
        lines += [
            "",
            f"📈 <b>آنالیتیکس {period.days} روز اخیر</b>",
            f"👁 بازدید: {period.views:,}",
            f"⏳ زمان تماشا: {period.minutes_watched / 60:,.1f} ساعت",
            f"⌛ میانگین مدت تماشا: {charts.clock(period.avg_view_duration)}",
            f"➕ مشترک جدید: {period.subs_gained:,}  ·  ➖ لغو اشتراک: {period.subs_lost:,}",
            f"👍 لایک: {period.likes:,}  ·  💬 کامنت: {period.comments:,}  ·  🔁 اشتراک‌گذاری: {period.shares:,}",
        ]
    elif period_failed:
        lines += ["", "⚠️ آنالیتیکس چنل این دفعه در دسترس نبود."]

    gains = [(views_since(history.get(v.id, []), 3600), v) for v in stats.recent]
    gains = [(g, v) for g, v in gains if g]
    if gains:
        best_gain, best = max(gains, key=lambda pair: pair[0])
        lines += ["", f"🔥 داغ‌ترین در ساعت اخیر: {esc(best.title[:60])} ({best_gain:,} بازدید)"]

    if stats.recent:
        lines += ["", f"👇 {len(stats.recent)} ویدیو و شورت آخر، با نمودار و تحلیل، در پیام‌های بعدی."]
    if prev:
        lines.append("<i>▲▼ تغییر نسبت به آپدیت قبلی</i>")
    return "\n".join(lines)


def format_caption(
    position: int,
    video: Video,
    va: VideoAnalytics | None,
    va_failed: bool,
    points: list[tuple[int, int]],
    now: datetime,
) -> str:
    esc = html.escape
    title = video.title if len(video.title) <= 90 else video.title[:89] + "…"
    published = video.published_at.astimezone(now.tzinfo)
    kind = "🩳 شورت" if video.is_short else "📺 ویدیو"
    before = points[-2][1] if len(points) >= 2 else None

    lines = [
        f"<b>{position}. {esc(title)}</b>",
        f"{kind}  ·  ⏱ {charts.clock(video.duration)}  ·  📅 {published:%Y-%m-%d} ({_age(published, now)} پیش)",
        "",
        f"👁 بازدید: <b>{video.views:,}</b>{_delta(video.views, before)}",
    ]
    reactions = []
    if video.likes is not None:
        rate = f"  ·  نرخ لایک {video.likes / video.views:.1%}" if video.views else ""
        reactions.append(f"👍 لایک: {video.likes:,}{rate}")
    if video.comments is not None:
        reactions.append(f"💬 کامنت: {video.comments:,}")
    lines += reactions

    speed = []
    hour, day = views_since(points, 3600), views_since(points, 86400)
    if hour is not None:
        speed.append(f"{hour:,} در ساعت اخیر")
    if day is not None:
        speed.append(f"{day:,} در 24 ساعت اخیر")
    if speed:
        lines.append("⚡️ بازدید تازه: " + "  ·  ".join(speed))

    if va and (va.views or va.daily):
        through = f" (تا {va.through:%Y-%m-%d})" if va.through else ""
        avg = f"⌛ میانگین تماشا: {charts.clock(va.avg_view_duration)}"
        if va.avg_view_percent is not None:
            avg += f" ({va.avg_view_percent:.0f}% از ویدیو)"
        lines += [
            "",
            f"📊 <b>آنالیتیکس</b>{through}",
            f"⏳ زمان تماشا: {va.minutes_watched / 60:,.1f} ساعت",
            avg,
            f"➕ مشترک جذب‌شده: {va.subs_gained:,}  ·  ➖ لغو اشتراک: {va.subs_lost:,}",
            f"🔁 اشتراک‌گذاری: {va.shares:,}",
        ]
        total = sum(v for _, v in va.traffic)
        if total:
            source, views = va.traffic[0]
            name = TRAFFIC_FA.get(source, charts.traffic_name(source))
            lines.append(f"🚦 بیشترین بازدید از: {name} ({views / total:.0%})")
    elif va:
        lines += ["", "📊 آنالیتیکس هنوز داده‌ای نداره (یوتیوب حدود ۲ روز عقبه)."]
    elif va_failed:
        lines += ["", "⚠️ آنالیتیکس این ویدیو این دفعه در دسترس نبود."]

    link = f"https://youtube.com/shorts/{video.id}" if video.is_short else f"https://youtu.be/{video.id}"
    lines += ["", f'🔗 <a href="{link}">دیدن در یوتیوب</a>']
    return "\n".join(lines)


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning("ignoring unreadable %s: %s", path, exc)
        return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False))
    tmp.replace(path)


@dataclass
class Report:
    header: str
    items: list[tuple[str, bytes]]  # (caption, chart png) per video
    state: dict  # numbers to compare against next time


class Reporter:
    def __init__(self, cfg: Config, http: httpx.Client):
        self.cfg = cfg
        auth = GoogleAuth.from_json(http, cfg.google_token) if cfg.google_token else None
        self.youtube = YouTubeData(http, auth, cfg.youtube_api_key, cfg.youtube_channel_id)
        self.analytics = YouTubeAnalytics(http, auth) if auth else None
        self.telegram = Telegram(http, cfg.telegram_token, cfg.telegram_chat_id) if cfg.telegram_token else None

    def build(self, prev: dict) -> Report:
        now = datetime.now(self.cfg.tz)
        now_ts = int(now.timestamp())
        stats = self.youtube.fetch(self.cfg.recent_videos)

        keep_after = now_ts - self.cfg.history_hours * 3600
        old_history = prev.get("history") or {}
        history: dict[str, list[tuple[int, int]]] = {}
        for video in stats.recent:
            kept = [(int(t), int(v)) for t, v in old_history.get(video.id, []) if t >= keep_after]
            history[video.id] = kept + [(now_ts, video.views)]

        period, period_failed = None, False
        if self.analytics:
            try:
                period = self.analytics.channel(self.cfg.analytics_days)
            except (YouTubeError, httpx.HTTPError) as exc:
                log.warning("channel analytics failed: %s", exc)
                period_failed = True

        items = []
        for position, video in enumerate(stats.recent, 1):
            va, va_failed, note = None, False, "Needs a Google sign-in (auth.py)."
            if self.analytics:
                try:
                    va = self.analytics.video(video)
                except (YouTubeError, httpx.HTTPError) as exc:
                    log.warning("analytics for %s failed: %s", video.id, exc)
                    va_failed, note = True, "YouTube Analytics unavailable this time."
            points = history[video.id]
            caption = format_caption(position, video, va, va_failed, points, now)
            png = charts.video_dashboard(position, video, points, va, note, self.cfg.tz, now)
            items.append((caption, png))

        header = format_header(stats, period, period_failed, prev.get("channel"), history, now)
        state = {
            "channel": {"subscribers": stats.subscribers, "views": stats.views, "videos": stats.videos},
            "history": {vid: [list(p) for p in pts] for vid, pts in history.items()},
        }
        return Report(header, items, state)

    def _upsert(self, message_id: int | None, text: str, png: bytes | None = None) -> int:
        """Edit the message if there is one, otherwise (or if it was deleted) post a new one."""
        if message_id:
            try:
                if png is None:
                    self.telegram.edit_text(message_id, text)
                else:
                    self.telegram.edit_photo(message_id, png, text)
                return message_id
            except TelegramError as exc:
                if _unchanged(exc):
                    return message_id
                if not _gone(exc):
                    raise
                log.warning("message %s is gone (%s), posting a new one", message_id, exc)
        return self.telegram.send_text(text) if png is None else self.telegram.send_photo(png, text)

    def update(self) -> None:
        prev = load_state(self.cfg.state_file)
        report = self.build(prev)
        edit = self.cfg.post_mode == "edit"
        ids = list(prev.get("slot_ids") or []) if edit else []
        state = {**report.state, "header_id": prev.get("header_id") if edit else None, "slot_ids": ids}
        try:
            state["header_id"] = self._upsert(state["header_id"], report.header)
            for i, (caption, png) in enumerate(report.items):
                new_id = self._upsert(ids[i] if i < len(ids) else None, caption, png)
                if i < len(ids):
                    ids[i] = new_id
                else:
                    ids.append(new_id)
        finally:
            save_state(self.cfg.state_file, state)  # even after a failure, so posted messages get edited next time
        log.info("report updated (header %s, videos %s)", state["header_id"], ids)


# -------------------------------------------------------------------- main


def run_forever(reporter: Reporter, interval_seconds: float) -> None:
    log.info("updating every %g minutes, Ctrl+C to stop", interval_seconds / 60)
    next_at = time.monotonic()
    while True:
        try:
            reporter.update()
        except (YouTubeError, TelegramError, httpx.HTTPError) as exc:
            log.error("update failed, will try again next time: %s", exc)
        except Exception:
            log.exception("unexpected error, will try again next time")
        next_at += interval_seconds
        now = time.monotonic()
        while next_at <= now:  # a slow run went past one or more ticks
            next_at += interval_seconds
        time.sleep(next_at - now)


def dry_run(reporter: Reporter, cfg: Config) -> None:
    report = reporter.build(load_state(cfg.state_file))
    out = BASE_DIR / "preview"
    out.mkdir(exist_ok=True)
    print(report.header)
    for i, (caption, png) in enumerate(report.items, 1):
        (out / f"video-{i}.png").write_bytes(png)
        print("\n" + "-" * 40 + f"\n[chart: preview/video-{i}.png]\n{caption}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Keep a live YouTube report in a Telegram channel.")
    parser.add_argument("--once", action="store_true", help="update once and exit")
    parser.add_argument("--dry-run", action="store_true", help="print the report and save charts to preview/, post nothing")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its request log would print the bot token

    cfg = load_config(need_telegram=not args.dry_run)
    try:
        with httpx.Client(proxy=cfg.proxy, timeout=30) as http:
            reporter = Reporter(cfg, http)
            log.info("analytics %s", "on" if reporter.analytics else "off (no Google sign-in)")
            if args.dry_run:
                dry_run(reporter, cfg)
            elif args.once:
                reporter.update()
            else:
                run_forever(reporter, cfg.interval_minutes * 60)
    except KeyboardInterrupt:
        log.info("stopped")
    except (YouTubeError, TelegramError, httpx.HTTPError) as exc:
        sys.exit(f"Error: {exc}")


if __name__ == "__main__":
    main()
