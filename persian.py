"""Persian formatting: digits, numbers, durations, Shamsi (Jalali) dates and tidy video titles."""

from __future__ import annotations

import re
from datetime import date, datetime

_DIGITS = str.maketrans("0123456789,.", "۰۱۲۳۴۵۶۷۸۹٬٫")

MONTHS = (
    "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
    "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند",
)


def digits(text: str) -> str:
    """Latin digits, thousands commas and decimal points to their Persian forms."""
    return text.translate(_DIGITS)


def num(value: int | float, decimals: int = 0) -> str:
    return digits(f"{value:,.{decimals}f}")


def pct(fraction: float, decimals: int = 0) -> str:
    """0.123 -> ۱۲٪"""
    return digits(f"{fraction * 100:.{decimals}f}") + "٪"


def clock(seconds: float) -> str:
    """Seconds as m:ss or h:mm:ss, in Persian digits."""
    seconds = int(round(seconds))
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return digits(f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}")


def watch_time(minutes: float) -> str:
    if minutes < 60:
        return f"{num(minutes)} دقیقه"
    return f"{num(minutes / 60, 0 if minutes >= 600 else 1)} ساعت"


def jalali(day: date) -> tuple[int, int, int]:
    """Gregorian date to Shamsi (year, month, day)."""
    gy, gm, gd = day.year, day.month, day.day
    before = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    gy2 = gy + 1 if gm > 2 else gy
    days = 355666 + 365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100 + (gy2 + 399) // 400 + gd + before[gm - 1]
    jy = -1595 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        return jy, 1 + days // 31, 1 + days % 31
    return jy, 7 + (days - 186) // 30, 1 + (days - 186) % 30


def jdate(day: date, year: bool = False) -> str:
    """۱ دی (or ۱ دی ۱۴۰۵ with year=True)."""
    jy, jm, jd = jalali(day)
    return f"{digits(str(jd))} {MONTHS[jm - 1]}" + (f" {digits(str(jy))}" if year else "")


def ago(then: datetime, now: datetime) -> str:
    minutes = max(0, int((now - then).total_seconds() // 60))
    if minutes < 1:
        return "همین الان"
    if minutes < 60:
        return f"{digits(str(minutes))} دقیقه پیش"
    if minutes < 48 * 60:
        return f"{digits(str(minutes // 60))} ساعت پیش"
    return f"{digits(str(minutes // 1440))} روز پیش"


_HASHTAG = re.compile(r"(?:^|\s)#\S+")
_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0000FE0F\U0000200D\U00002B00-\U00002BFF]"
)


def title(text: str, limit: int = 0, emoji: bool = True) -> str:
    """Drop hashtags and leftover separators; optionally emoji (the image font has none); cut to `limit` chars."""
    text = _HASHTAG.sub(" ", text)
    if not emoji:
        text = _EMOJI.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" |-–—·:،")
    if limit and len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text
