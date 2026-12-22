"""Keeps a live YouTube report in a Telegram channel:
one overview message, one Persian report card (numbers table + charts) for each of the latest uploads,
and one card about the channel's audience.

    python bot.py            # update every INTERVAL_MINUTES (default 5)
    python bot.py --once     # update once and exit (this is what GitHub Actions runs)
    python bot.py --dry-run  # print the texts and save the cards to preview/, post nothing
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from dotenv import load_dotenv

import card
import persian as fa
from youtube import (
    Audience,
    ChannelStats,
    GoogleAuth,
    PeriodAnalytics,
    Reach,
    Video,
    YouTubeAnalytics,
    YouTubeData,
    YouTubeError,
    YouTubeReach,
    reach_totals,
)

BASE_DIR = Path(__file__).resolve().parent
log = logging.getLogger("ytbot")

NOTE_NO_AUTH = "برای آنالیتیکس یه بار ورود با گوگل لازمه (auth.py)."
NOTE_FAILED = "آنالیتیکس یوتیوب این دفعه جواب نداد؛ آپدیت بعدی دوباره امتحان می‌شه."
NOTE_NOT_READY = "یوتیوب آنالیتیکس رو حدود ۲ روز بعد از انتشار آماده می‌کنه."
AUDIENCE_EVERY = 3600  # seconds between audience queries; YouTube updates those numbers once a day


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
    """Growth since the previous update. Only rises: YouTube sometimes corrects a count down a little."""
    if now is None or before is None or now <= before:
        return ""
    return f"  ▲{fa.num(now - before)}"


def views_since(points: list[tuple[int, int]], seconds: int) -> int | None:
    """Views gained over the last `seconds`, from the bot's own snapshots. None until it has a snapshot that old."""
    if not points:
        return None
    cutoff = points[-1][0] - seconds
    older = [views for ts, views in points if ts <= cutoff]
    return max(0, points[-1][1] - older[-1]) if older else None


def format_header(
    stats: ChannelStats,
    period: PeriodAnalytics | None,
    period_failed: bool,
    prev_channel: dict | None,
    history: dict[str, list[tuple[int, int]]],
    now: datetime,
    reach: Reach | None = None,
    audience: bool = False,
) -> str:
    esc = html.escape
    prev = prev_channel or {}
    subs = "مخفی" if stats.subscribers is None else fa.num(stats.subscribers)
    deltas = [
        _delta(stats.subscribers, prev.get("subscribers")),
        _delta(stats.views, prev.get("views")),
        _delta(stats.videos, prev.get("videos")),
    ]
    lines = [
        f"📊 <b>گزارش زنده‌ی کانال «{esc(stats.title)}»</b>",
        f"🕐 آخرین آپدیت: ساعت {fa.digits(f'{now:%H:%M}')}  |  {fa.jdate(now.date(), year=True)}",
        "",
        "<blockquote><b>📌 کل کانال</b>",
        f"👥 مشترک: <b>{subs}</b>{deltas[0]}",
        f"👁 بازدید: <b>{fa.num(stats.views)}</b>{deltas[1]}",
        f"🎬 ویدیو: <b>{fa.num(stats.videos)}</b>{deltas[2]}</blockquote>",
    ]

    if period:
        lost = f"  (لغو: {fa.num(period.subs_lost)})" if period.subs_lost else ""
        lines += [
            "",
            f"<blockquote><b>📈 {fa.num(period.days)} روز اخیر</b>",
            f"👁 بازدید: <b>{fa.num(period.views)}</b>",
            f"⏳ زمان تماشا: <b>{fa.watch_time(period.minutes_watched)}</b>",
            f"⌛ میانگین هر بازدید: <b>{fa.clock(period.avg_view_duration)}</b>",
            *([f"🎯 بازدید درگیر: <b>{fa.num(period.engaged_views)}</b>"
               + (f"  ({fa.pct(period.engaged_views / period.views)})" if period.views else "")]
              if period.engaged_views is not None else []),
            *([f"🖼 ایمپرشن تامبنیل: <b>{fa.num(reach.impressions)}</b>",
               f"🖱 نرخ کلیک (CTR): <b>{fa.pct(reach.ctr, 1)}</b>"] if reach and reach.ctr is not None else []),
            f"➕ مشترک جدید: <b>{fa.num(period.subs_gained)}</b>{lost}",
            f"👍 لایک: <b>{fa.num(period.likes)}</b>",
            f"💬 کامنت: <b>{fa.num(period.comments)}</b>",
            f"🔁 اشتراک‌گذاری: <b>{fa.num(period.shares)}</b></blockquote>",
        ]
    elif period_failed:
        lines += ["", "⚠️ آنالیتیکس کانال این دفعه در دسترس نبود."]

    gains = [(views_since(history.get(v.id, []), 3600), v) for v in stats.recent]
    gains = [(g, v) for g, v in gains if g]
    if gains:
        best_gain, best = max(gains, key=lambda pair: pair[0])
        lines += [
            "",
            "🔥 <b>داغ‌ترین در ساعت اخیر</b>",
            f"«{esc(fa.title(best.title, 55))}» با <b>{fa.num(best_gain)}</b> بازدید",
        ]

    if stats.recent:
        more = " و کارت مخاطب‌ها (کشور، دستگاه، سن، سرچ‌ها)" if audience else ""
        lines += ["", f"👇 کارت {fa.num(len(stats.recent))} ویدیوی آخر{more}، با جدول و نمودار، در پیام‌های بعدی"]
    if any(deltas):
        lines.append("<i>▲ یعنی افزایش نسبت به آپدیت قبلی</i>")
    return "\n".join(lines)


def format_audience_caption(audience: Audience | None) -> str:
    days = f"{fa.num(audience.days)} روز اخیر" if audience else "آنالیتیکس یوتیوب"
    return f"👥 <b>مخاطب‌های کانال</b>\n{days}  |  کشور، دستگاه، سن و جنسیت، سرچ‌ها، ایمپرشن و CTR"


def format_caption(position: int, video: Video, now: datetime) -> str:
    """Short on purpose: the numbers and charts are in the card image above it."""
    esc = html.escape
    kind = "🩳 شورت" if video.is_short else "📺 ویدیو"
    published = video.published_at.astimezone(now.tzinfo)
    link = f"https://youtube.com/shorts/{video.id}" if video.is_short else f"https://youtu.be/{video.id}"
    return "\n".join([
        f"<b>{fa.num(position)}. {esc(fa.title(video.title, 90))}</b>",
        f"{kind}  |  {fa.ago(published, now)}  |  👁 <b>{fa.num(video.views)}</b> بازدید",
        f'🔗 <a href="{link}">دیدن در یوتیوب</a>',
    ])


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
    items: list[tuple[str, bytes]]  # (caption, card png) per video
    audience: tuple[str, bytes] | None  # (caption, card png); None without a Google sign-in
    state: dict  # numbers to compare against next time


class Reporter:
    def __init__(self, cfg: Config, http: httpx.Client):
        self.cfg = cfg
        auth = GoogleAuth.from_json(http, cfg.google_token) if cfg.google_token else None
        self.youtube = YouTubeData(http, auth, cfg.youtube_api_key, cfg.youtube_channel_id)
        self.analytics = YouTubeAnalytics(http, auth) if auth else None
        self.reach = YouTubeReach(http, auth) if auth else None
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

        reach_state = prev.get("reach")
        if self.reach:
            try:
                reach_state = self.reach.update(reach_state, now_ts)
            except (YouTubeError, httpx.HTTPError, ValueError, KeyError) as exc:
                log.warning("impressions (YouTube Reporting API) unavailable: %s", exc)
        audience, audience_state = self._audience(prev.get("audience") or {}, now_ts)

        items = []
        for position, video in enumerate(stats.recent, 1):
            va, note = None, NOTE_NO_AUTH
            if self.analytics:
                try:
                    va = self.analytics.video(video)
                    note = NOTE_NOT_READY
                except (YouTubeError, httpx.HTTPError) as exc:
                    log.warning("analytics for %s failed: %s", video.id, exc)
                    note = NOTE_FAILED
            points = history[video.id]
            previous = points[-2][1] if len(points) >= 2 else None
            video_reach, video_reach_through = reach_totals(reach_state, video.id)
            png = card.video_card(
                position, video, points, previous, views_since(points, 3600), views_since(points, 86400),
                va, note, video_reach, video_reach_through, self.cfg.tz, now,
            )
            items.append((format_caption(position, video, now), png))

        channel_reach, channel_reach_through = reach_totals(reach_state, None, self.cfg.analytics_days)
        audience_item = None
        if self.analytics:
            note = NOTE_FAILED if audience is None or period is None else ""
            png = card.audience_card(audience, period, channel_reach, channel_reach_through, note, self.cfg.tz, now)
            audience_item = (format_audience_caption(audience), png)

        header = format_header(stats, period, period_failed, prev.get("channel"), history, now,
                               channel_reach, audience=audience_item is not None)
        state = {
            "channel": {"subscribers": stats.subscribers, "views": stats.views, "videos": stats.videos},
            "history": {vid: [list(p) for p in pts] for vid, pts in history.items()},
            "reach": reach_state,
            "audience": audience_state,
        }
        return Report(header, items, audience_item, state)

    def _audience(self, cached: dict, now_ts: int) -> tuple[Audience | None, dict]:
        """Audience numbers, asked from YouTube at most once an hour; between asks the saved copy is used."""
        saved = Audience(**cached["data"]) if cached.get("data") else None
        if not self.analytics or (saved and now_ts - cached.get("fetched", 0) < AUDIENCE_EVERY):
            return saved, cached
        try:
            fresh = self.analytics.audience(self.cfg.analytics_days)
        except (YouTubeError, httpx.HTTPError) as exc:
            log.warning("audience analytics failed: %s", exc)
            return saved, cached
        return fresh, {"fetched": now_ts, "data": asdict(fresh)}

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
        state = {**report.state, "header_id": prev.get("header_id") if edit else None, "slot_ids": ids,
                 "audience_id": prev.get("audience_id") if edit else None}
        try:
            state["header_id"] = self._upsert(state["header_id"], report.header)
            for i, (caption, png) in enumerate(report.items):
                new_id = self._upsert(ids[i] if i < len(ids) else None, caption, png)
                if i < len(ids):
                    ids[i] = new_id
                else:
                    ids.append(new_id)
            if report.audience:
                state["audience_id"] = self._upsert(state["audience_id"], *report.audience)
        finally:
            save_state(self.cfg.state_file, state)  # even after a failure, so posted messages get edited next time
        log.info("report updated (header %s, videos %s, audience %s)", state["header_id"], ids, state["audience_id"])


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
        (out / f"card-{i}.png").write_bytes(png)
        print("\n" + "-" * 40 + f"\n[card: preview/card-{i}.png]\n{caption}")
    if report.audience:
        caption, png = report.audience
        (out / "audience.png").write_bytes(png)
        print("\n" + "-" * 40 + f"\n[card: preview/audience.png]\n{caption}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Keep a live YouTube report in a Telegram channel.")
    parser.add_argument("--once", action="store_true", help="update once and exit")
    parser.add_argument("--dry-run", action="store_true", help="print the report and save the cards to preview/, post nothing")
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
