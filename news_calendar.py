"""
USD economic calendar for the signal bot owner (private DM only).

- Warns YOU before releases that can spike gold/USD
- Withholds new signal entries around those windows
- DMs you the result + likely impact notes when Actual prints

No separate Telegram channel. Uses ShowMyTrades public calendar (no API key).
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

NEWS_ENABLED = os.getenv("NEWS_ENABLED", "1").strip() not in ("0", "false", "False", "no")
NEWS_CURRENCIES = os.getenv("NEWS_CURRENCIES", "USD").strip() or "USD"
NEWS_IMPACT = os.getenv("NEWS_IMPACT", "high,medium").strip() or "high,medium"
NEWS_DAYS = int(os.getenv("NEWS_DAYS", "2"))
NEWS_POLL_SECONDS = float(os.getenv("NEWS_POLL_SECONDS", "120"))
NEWS_WARN_MINUTES = float(os.getenv("NEWS_WARN_MINUTES", "30"))
# Block new signal entries around these impact levels (default: high + medium).
NEWS_BLOCK_ENTRIES = os.getenv("NEWS_BLOCK_ENTRIES", "1").strip() not in (
    "0", "false", "False", "no",
)
NEWS_BLOCK_BEFORE_MIN = float(os.getenv("NEWS_BLOCK_BEFORE_MIN", "20"))
NEWS_BLOCK_AFTER_MIN = float(os.getenv("NEWS_BLOCK_AFTER_MIN", "20"))
NEWS_BLOCK_IMPACT = {
    x.strip().lower()
    for x in os.getenv("NEWS_BLOCK_IMPACT", "high,medium").split(",")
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
    NEWS_TZ = timezone(timedelta(hours=7))

_last_poll = 0.0
_cache_events = []
_cache_at = 0.0

# Keywords → how the print usually hits gold / USD (owner notes).
_GOLD_NOTES = (
    (("nonfarm", "nfp", "payroll", "unemployment", "jobless", "adp employment"), 
     "Jobs data — usually big USD + gold swings. Expect fakeouts both ways."),
    (("cpi", "ppi", "pce", "inflation", "core"),
     "Inflation print — classic gold/USD mover. Spikes then often reverses."),
    (("fomc", "interest rate", "fed ", "federal funds", "powell", "rate decision"),
     "Fed / rates — can reprice gold hard. Best to stay flat through the window."),
    (("gdp",),
     "GDP — medium–high USD move risk; gold can whip with dollar."),
    (("retail sales", "consumer confidence", "ism", "pmi"),
     "Growth / demand data — USD reaction can drag gold with it."),
    (("trade balance", "exports", "imports"),
     "Trade data — usually milder, but can still spike if the miss is large."),
    (("crude", "eia", "oil"),
     "Oil inventory — more energy than gold, but risk-on/off spillover possible."),
)


def enabled():
    return bool(NEWS_ENABLED)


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
        tz_label = (
            "WIB"
            if "Jakarta" in NEWS_TZ_NAME or NEWS_TZ_NAME.upper().endswith("WIB")
            else (local.tzname() or NEWS_TZ_NAME)
        )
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
    s = s.replace(",", "").replace("$", "").replace("%", "")
    s = re.sub(r"[^0-9.\-+]", "", s)
    try:
        return float(s)
    except ValueError:
        return None


def gold_impact_note(title: str, impact: str) -> str:
    t = (title or "").lower()
    for keys, note in _GOLD_NOTES:
        if any(k in t for k in keys):
            return note
    lvl = (impact or "").lower()
    if lvl == "high":
        return "High-impact USD event — gold can go unpredictable. Prefer flat / no new entries."
    if lvl == "medium":
        return "Medium USD event — possible spike. Safer to wait out the window."
    return "Lower-impact print — still watch spread/whips if you're in a trade."


def _vs_forecast_blurb(actual, forecast):
    a = _parse_num(actual)
    f = _parse_num(forecast)
    if a is None or f is None:
        return "The initial USD impact cannot be determined automatically (missing forecast/actual)."
    if a > f:
        return "Actual came in above forecast — USD often firms (gold may soften), but direction is not guaranteed."
    if a < f:
        return "Actual came in below forecast — USD often softens (gold may catch a bid), but direction is not guaranteed."
    return "Actual matched forecast — initial USD/gold impact unclear; watch the first 5–15 minutes."


def format_warning(ev: dict) -> str:
    impact = ev.get("impact") or ""
    title = ev.get("title") or "—"
    return (
        f"⏸ ADMIN — withholding new signals\n\n"
        f"📊 USD NEWS WINDOW\n"
        f"{_impact_emoji(impact)} Impact: {_impact_label(impact)}\n"
        f"📰 Event: {title}\n"
        f"🕒 Scheduled: {_fmt_when(ev.get('time') or '')}\n\n"
        f"🎯 Forecast: {_dash(ev.get('forecast'))}\n"
        f"📉 Previous: {_dash(ev.get('previous'))}\n\n"
        f"⚡ Likely effect:\n{gold_impact_note(title, impact)}\n\n"
        f"No new BUY/SELL until the window ends "
        f"({NEWS_BLOCK_BEFORE_MIN:.0f} min before → {NEWS_BLOCK_AFTER_MIN:.0f} min after)."
    )


def format_result(ev: dict) -> str:
    impact = ev.get("impact") or ""
    title = ev.get("title") or "—"
    return (
        f"📊 USD ECONOMIC RELEASE RESULT (admin)\n\n"
        f"{_impact_emoji(impact)} Impact: {_impact_label(impact)}\n"
        f"📰 Event: {title}\n"
        f"🕒 Scheduled: {_fmt_when(ev.get('time') or '')}\n\n"
        f"✅ Actual: {_dash(ev.get('actual'))}\n"
        f"🎯 Forecast: {_dash(ev.get('forecast'))}\n"
        f"📉 Previous: {_dash(ev.get('previous'))}\n\n"
        f"⚡ Likely effect:\n{gold_impact_note(title, impact)}\n\n"
        f"📈 {_vs_forecast_blurb(ev.get('actual'), ev.get('forecast'))}"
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


def _event_ts(ev):
    try:
        return datetime.fromisoformat(str(ev.get("time") or "").replace("Z", "+00:00"))
    except Exception:
        return None


def news_blocks_entries(now=None):
    """True if a watched-impact release is inside the block window."""
    if not enabled() or not NEWS_BLOCK_ENTRIES:
        return False, None
    now = now or datetime.now(timezone.utc)
    # Refresh cache lightly
    fetch_events()
    for ev in _cache_events or []:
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


def poll(state, send_owner):
    """
    DM the owner warn/result once each. send_owner(text) → private chat only.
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
        impact = str(ev.get("impact") or "").lower()
        # Only DM / track events we actually block or warn on
        if NEWS_BLOCK_IMPACT and impact not in NEWS_BLOCK_IMPACT:
            # Still allow warn for high if somehow filtered differently — skip
            if impact not in {x.strip().lower() for x in NEWS_IMPACT.split(",") if x.strip()}:
                continue

        flags = posted.get(eid) or {}
        actual = str(ev.get("actual") or "").strip()

        warn_start = when - timedelta(minutes=max(NEWS_WARN_MINUTES, NEWS_BLOCK_BEFORE_MIN))
        if not flags.get("warned") and warn_start <= now < when + timedelta(minutes=1):
            send_owner(format_warning(ev))
            flags["warned"] = True
            posted[eid] = flags
            log.info("news warn DM: %s", eid)

        if actual and not flags.get("result"):
            if when >= now - timedelta(hours=6):
                send_owner(format_result(ev))
                flags["result"] = True
                posted[eid] = flags
                log.info("news result DM: %s", eid)

    if len(posted) > 200:
        for key in sorted(posted.keys())[:-150]:
            posted.pop(key, None)
    state["news_posted"] = posted
