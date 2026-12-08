"""
USD economic calendar → Telegram news channel.

Uses the free ShowMyTrades public calendar (no API key).
Posts:
  1) pre-release warning (market may spike)
  2) result card when Actual prints

State of posted event ids is kept by the bot (passed in/out of poll()).
"""
from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("signal-bot.news")

NEWS_CHANNEL_ID = str(os.getenv("TELEGRAM_NEWS_CHANNEL_ID", "")).strip()
NEWS_ENABLED = os.getenv("NEWS_ENABLED", "1").strip() not in ("0", "false", "False", "no")
NEWS_CURRENCIES = os.getenv("NEWS_CURRENCIES", "USD").strip() or "USD"
NEWS_IMPACT = os.getenv("NEWS_IMPACT", "high,medium").strip() or "high,medium"
NEWS_DAYS = int(os.getenv("NEWS_DAYS", "2"))
NEWS_POLL_SECONDS = float(os.getenv("NEWS_POLL_SECONDS", "120"))
NEWS_WARN_MINUTES = float(os.getenv("NEWS_WARN_MINUTES", "20"))
# Optional: block new signal entries around high-impact releases.
NEWS_BLOCK_ENTRIES = os.getenv("NEWS_BLOCK_ENTRIES", "1").strip() not in (
    "0", "false", "False", "no",
)
NEWS_BLOCK_BEFORE_MIN = float(os.getenv("NEWS_BLOCK_BEFORE_MIN", "15"))
NEWS_BLOCK_AFTER_MIN = float(os.getenv("NEWS_BLOCK_AFTER_MIN", "15"))
NEWS_BLOCK_IMPACT = {
    x.strip().lower()
    for x in os.getenv("NEWS_BLOCK_IMPACT", "high").split(",")
    if x.strip()
}
NEWS_TZ_NAME = os.getenv("NEWS_TZ", "Asia/Jakarta").strip() or "Asia/Jakarta"
CALENDAR_URL = os.getenv(
    "NEWS_CALENDAR_URL",
    "https://showmytrades.com/api/public/calendar/v1",
).strip()

try:
    NEWS_TZ = ZoneInfo(NEWS_TZ_NAME)
except Exception:
    NEWS_TZ = timezone(timedelta(hours=7))  # WIB fallback

_last_poll = 0.0
_cache_events = []
_cache_at = 0.0


def enabled():
    return bool(NEWS_ENABLED and NEWS_CHANNEL_ID)


def _impact_emoji(level: str) -> str:
    lvl = (level or "").lower()
    if lvl == "high":
        return "🔴"
    if lvl == "medium":
        return "🟠"
    if lvl == "low":
        return "🟢"
    return "⚪"


def _impact_label(level: str) -> str:
    return (level or "unknown").strip().capitalize() or "Unknown"


def _fmt_when(iso_utc: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_utc.replace("Z", "+00:00"))
        local = dt.astimezone(NEWS_TZ)
        # Match sample: 08/12/2026 20:30 WIB
        tz_label = "WIB" if "Jakarta" in NEWS_TZ_NAME or NEWS_TZ_NAME.endswith("WIB") else local.tzname() or NEWS_TZ_NAME
        return f"{local.strftime('%d/%m/%Y %H:%M')} {tz_label}"
    except Exception:
        return iso_utc


def _dash(val) -> str:
    s = str(val).strip() if val is not None else ""
    return s if s else "—"


def _parse_num(val):
    if val is None:
        return None
    s = str(val).strip()
    if not s or s in ("—", "-", "n/a", "N/A"):
        return None
    s = s.replace(",", "").replace("$", "").replace("%", "").replace("B", "").replace("M", "").replace("K", "")
    s = re.sub(r"[^0-9.\-+]", "", s)
    try:
        return float(s)
    except ValueError:
        return None


def _impact_blurb(actual, forecast, previous):
    """Best-effort note — many series need event-specific direction for USD."""
    a = _parse_num(actual)
    f = _parse_num(forecast)
    if a is None or f is None:
        return "📈 The initial USD impact cannot be determined automatically"
    if a > f:
        return "📈 Actual came in above forecast — USD reaction depends on the series"
    if a < f:
        return "📉 Actual came in below forecast — USD reaction depends on the series"
    return "➖ Actual matched forecast — initial USD impact unclear"


def format_warning(ev: dict) -> str:
    impact = ev.get("impact") or ""
    return (
        f"⚠️ <b>USD NEWS SOON — MARKET MAY SPIKE</b>\n\n"
        f"{_impact_emoji(impact)} Impact: <b>{_impact_label(impact)}</b>\n"
        f"📰 Event: <b>{ev.get('title') or '—'}</b>\n"
        f"🕒 Scheduled: {_fmt_when(ev.get('time') or '')}\n\n"
        f"🎯 Forecast: {_dash(ev.get('forecast'))}\n"
        f"📉 Previous: {_dash(ev.get('previous'))}\n\n"
        f"Gold / USD can go crazy around this print — "
        f"tighten risk or wait for the dust to settle."
    )


def format_result(ev: dict) -> str:
    impact = ev.get("impact") or ""
    return (
        f"📊 <b>USD ECONOMIC RELEASE RESULT</b>\n\n"
        f"{_impact_emoji(impact)} Impact: <b>{_impact_label(impact)}</b>\n"
        f"📰 Event: <b>{ev.get('title') or '—'}</b>\n"
        f"🕒 Scheduled: {_fmt_when(ev.get('time') or '')}\n\n"
        f"✅ Actual: {_dash(ev.get('actual'))}\n"
        f"🎯 Forecast: {_dash(ev.get('forecast'))}\n"
        f"📉 Previous: {_dash(ev.get('previous'))}\n\n"
        f"{_impact_blurb(ev.get('actual'), ev.get('forecast'), ev.get('previous'))}"
    )


def fetch_events(force=False):
    global _cache_events, _cache_at
    now = time.time()
    if not force and _cache_events and (now - _cache_at) < max(60.0, NEWS_POLL_SECONDS):
        return _cache_events
    try:
        resp = requests.get(
            CALENDAR_URL,
            params={
                "currency": NEWS_CURRENCIES,
                "impact": NEWS_IMPACT,
                "days": str(max(1, min(30, NEWS_DAYS))),
            },
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json() or {}
        events = data.get("events") or []
        _cache_events = events
        _cache_at = now
        return events
    except requests.RequestException as exc:
        log.warning("news calendar fetch failed: %s", exc)
        return _cache_events or []


def _event_ts(ev) -> datetime | None:
    try:
        return datetime.fromisoformat(str(ev.get("time") or "").replace("Z", "+00:00"))
    except Exception:
        return None


def news_blocks_entries(now=None):
    """True if a high-impact (configurable) release is inside the block window."""
    if not NEWS_BLOCK_ENTRIES:
        return False, None
    now = now or datetime.now(timezone.utc)
    for ev in fetch_events():
        impact = str(ev.get("impact") or "").lower()
        if NEWS_BLOCK_IMPACT and impact not in NEWS_BLOCK_IMPACT:
            continue
        when = _event_ts(ev)
        if when is None:
            continue
        start = when - timedelta(minutes=NEWS_BLOCK_BEFORE_MIN)
        end = when + timedelta(minutes=NEWS_BLOCK_AFTER_MIN)
        if start <= now <= end:
            return True, ev
    return False, None


def poll(state, send_fn):
    """
    Check calendar; post warn/result once each to NEWS_CHANNEL_ID.
    send_fn(chat_id, text, parse_mode=...) — usually bot.send_to
    Mutates state['news_posted'] dict.
    """
    global _last_poll
    if not enabled():
        return
    now_ts = time.time()
    if now_ts - _last_poll < NEWS_POLL_SECONDS:
        return
    _last_poll = now_ts

    posted = state.setdefault("news_posted", {})
    if not isinstance(posted, dict):
        posted = {}
        state["news_posted"] = posted

    now = datetime.now(timezone.utc)
    events = fetch_events(force=True)
    for ev in events:
        eid = str(ev.get("id") or f"{ev.get('title')}-{ev.get('time')}")
        when = _event_ts(ev)
        if when is None:
            continue
        flags = posted.get(eid) or {}
        actual = str(ev.get("actual") or "").strip()

        # Pre-warn in the window [warn_minutes before, release time]
        warn_start = when - timedelta(minutes=NEWS_WARN_MINUTES)
        if not flags.get("warned") and warn_start <= now < when:
            send_fn(NEWS_CHANNEL_ID, format_warning(ev), parse_mode="HTML")
            flags["warned"] = True
            posted[eid] = flags
            log.info("news warn posted: %s", eid)

        # Result when Actual appears (and we haven't posted it)
        if actual and not flags.get("result"):
            # Only care about recent releases (skip ancient backlog on first boot)
            if when >= now - timedelta(hours=6):
                send_fn(NEWS_CHANNEL_ID, format_result(ev), parse_mode="HTML")
                flags["result"] = True
                posted[eid] = flags
                log.info("news result posted: %s actual=%s", eid, actual)

    # Prune old ids (keep last ~200)
    if len(posted) > 200:
        # drop oldest by sorting keys (ids embed timestamps often)
        for key in sorted(posted.keys())[:-150]:
            posted.pop(key, None)
    state["news_posted"] = posted
