#!/usr/bin/env python3
"""
Telegram signal bot for MetaTrader (Exness / XM / any MT5 broker).

Kronos forecasts M5/M1 candles. A judge auto-sends BUY/SELL only on a clean
setup, with fixed SL points and dynamic TPs. It never places the trade.

Switch from Telegram:
  /gold   /btc   /eth   /m1   /m5   /status   /help

BTC defaults to M1; gold and ETH default to M5. Change anytime with /m1 or /m5.

Weekend: gold is usually closed; crypto CFDs stay open. When the current
symbol closes, Telegram lists what is still open so you can pick one.

Broker: set BROKER=xm (gold symbol GOLD) or BROKER=exness (XAUUSD). Optional
MT5_LOGIN / MT5_PASSWORD / MT5_SERVER / MT5_PATH log the terminal into that
account for live XM/Exness prices. Without MT5, Yahoo is used as fallback.
"""
import json
import logging
import os
import random
import sys
import threading
import time
from datetime import datetime, timezone

import pandas as pd
import requests

# ----------------------------------------------------------------- settings
BOT_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv(path):
    """Load KEY=VALUE pairs from a local .env without adding a dependency."""
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


_load_dotenv(os.path.join(BOT_DIR, ".env"))

from journal import JOURNAL, to_ts  # noqa: E402
import autotrade  # noqa: E402
import news_calendar  # noqa: E402

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
# Your private chat (detailed signals + commands). Keep this as your user id.
CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID", "")).strip()
# Optional public/private channel (-100…). Gets the VIP ET card only — no lot advice.
CHANNEL_ID = str(os.getenv("TELEGRAM_CHANNEL_ID", "")).strip()

# Broker profile: xm uses GOLD; exness uses XAUUSD. Explicit SYMBOL_* always wins.
BROKER = os.getenv("BROKER", "exness").strip().lower()
_BROKER_DEFAULTS = {
    "xm": {"gold": "GOLD", "btc": "BTCUSD", "eth": "ETHUSD"},
    "exness": {"gold": "XAUUSD", "btc": "BTCUSD", "eth": "ETHUSD"},
}
_bd = _BROKER_DEFAULTS.get(BROKER, _BROKER_DEFAULTS["exness"])
_gold_sym = os.getenv("SYMBOL_GOLD", _bd["gold"])
_btc_sym = os.getenv("SYMBOL_BTC", _bd["btc"])
_eth_sym = os.getenv("SYMBOL_ETH", _bd["eth"])
SYMBOL_PRESETS = {
    "gold": _gold_sym,
    "xau": _gold_sym,
    "xauusd": _gold_sym,
    "btc": _btc_sym,
    "btcusd": _btc_sym,
    "eth": _eth_sym,
    "ethusd": _eth_sym,
}
# Optional MetaTrader login (needed for XM/Exness when the terminal is not already logged in).
MT5_PATH = os.getenv("MT5_PATH", "").strip() or None
MT5_LOGIN = os.getenv("MT5_LOGIN", "").strip() or None
MT5_PASSWORD = os.getenv("MT5_PASSWORD", "")
MT5_SERVER = os.getenv("MT5_SERVER", "").strip() or None  # e.g. "XMGlobal-MT5 6"
# When 1, pull contract size from MT5 into $ / price / lot estimates.
MT5_SYNC_CONTRACT = os.getenv("MT5_SYNC_CONTRACT", "1").strip() not in (
    "0", "false", "False", "no",
)
YAHOO_MAP = {
    "XAUUSD": "GC=F",
    "GOLD": "GC=F",
    "BTCUSD": "BTC-USD",
    "ETHUSD": "ETH-USD",
}

SYMBOL = os.getenv("SYMBOL", SYMBOL_PRESETS["gold"]).strip().upper()
POINT = float(os.getenv("POINT_SIZE", "0.01"))
DIGITS = int(os.getenv("PRICE_DIGITS", "2"))

SL_POINTS = int(os.getenv("SL_POINTS", "500"))  # legacy gold fallback; dynamic SL preferred
# ETH/BTC: 500 pts was too tight ($5) and got wicked out. Use % of price instead.
CRYPTO_SL_PCT = float(os.getenv("CRYPTO_SL_PCT", "0.012"))  # 1.2% of entry
CRYPTO_SL_POINTS_FLOOR = int(os.getenv("CRYPTO_SL_POINTS_FLOOR", "1500"))
MIN_TP1_POINTS = int(os.getenv("MIN_TP1_POINTS", "500"))
MIN_TP2_POINTS = int(os.getenv("MIN_TP2_POINTS", "1000"))
# Max account $ risk on SL (gold/structure stops). TPs scale as R-multiples of that SL.
MAX_RISK_USD = float(os.getenv("MAX_RISK_USD", "8"))
GOLD_SL_CUSHION_POINTS = float(os.getenv("GOLD_SL_CUSHION_POINTS", "50"))  # beyond adverse
GOLD_SL_FLOOR_POINTS = float(os.getenv("GOLD_SL_FLOOR_POINTS", "200"))  # min stop (~20 pips)
GOLD_TP1_R = float(os.getenv("GOLD_TP1_R", "1.0"))
GOLD_TP2_R = float(os.getenv("GOLD_TP2_R", "2.0"))
GOLD_TP3_R = float(os.getenv("GOLD_TP3_R", "3.0"))

# Runtime-switchable chart TF. /m1 /m5 in Telegram, or defaults per symbol (BTC→M1).
SIGNAL_TF_MIN = int(os.getenv("SIGNAL_TF_MIN", "5"))
if SIGNAL_TF_MIN not in (1, 5):
    raise SystemExit("SIGNAL_TF_MIN must be 1 or 5")
LOOKBACK = int(os.getenv("LOOKBACK", "400"))
# Yahoo M1 only keeps ~7 days and sometimes returns a short first page — don't crash.
MIN_LOOKBACK = int(os.getenv("MIN_LOOKBACK", "200"))
PRED_LEN_M5 = int(os.getenv("PRED_LEN_M5", os.getenv("PRED_LEN", "8")))
PRED_LEN_M1 = int(os.getenv("PRED_LEN_M1", "20"))
# Gold M5: shorter horizon — 8 bars overshoots; keep it tight at 5.
PRED_LEN_GOLD_M5 = int(os.getenv("PRED_LEN_GOLD_M5", "5"))
PRED_LEN = PRED_LEN_M5 if SIGNAL_TF_MIN == 5 else PRED_LEN_M1
SAMPLE_COUNT = int(os.getenv("SAMPLE_COUNT", "5"))
# Railway CPU can stall Kronos; keep the loop alive so an open gold trade
# still gets TP/SL checks. 0 disables the guard.
FORECAST_TIMEOUT_SECONDS = float(os.getenv("FORECAST_TIMEOUT_SECONDS", "180"))
_FORECAST_BUSY = False
# Default chart when you /btc /eth /gold (override later with /m1 or /m5).
DEFAULT_TF = {"gold": 5, "xau": 5, "xauusd": 5, "btc": 1, "btcusd": 1, "eth": 5, "ethusd": 5}
MIN_MOVE_POINTS = int(os.getenv("MIN_MOVE_POINTS", str(SL_POINTS)))
CRYPTO_MIN_MOVE_POINTS = int(os.getenv("CRYPTO_MIN_MOVE_POINTS", "300"))
MIN_AGREE = float(os.getenv("MIN_AGREE", "0.65"))
MIN_RR = float(os.getenv("MIN_RR", "1.0"))
# GUARANTEED = first N forecast candles all push the same way (not "8/8 by the end").
# After ~4 M5 candles the move often stalls, so we grade on that early streak.
GUARANTEED_STREAK = int(os.getenv("GUARANTEED_STREAK", "4"))
# BTC: allow RISKY + SAFE + GUARANTEED (still uses streak / agree gates).
BTC_ALLOW_RISKY = os.getenv("BTC_ALLOW_RISKY", "1").strip() not in ("0", "false", "False", "no")
BRAND_NAME = os.getenv("BRAND_NAME", "VIP ET TRADING").strip() or "VIP ET TRADING"
# Journal: 75–90% is the edge (+avg / ~70% WR). 90%+ is noise (−avg) — hard-ban it.
BTC_MIN_AGREE = float(os.getenv("BTC_MIN_AGREE", "0.75"))
BTC_MAX_AGREE = float(os.getenv("BTC_MAX_AGREE", "0.90"))
# If 1, agree must stay ≤ BTC_MAX_AGREE even with a strong streak (default ON).
BTC_BAN_HIGH_AGREE = os.getenv("BTC_BAN_HIGH_AGREE", "1").strip() not in (
    "0", "false", "False", "no",
)
BTC_MIN_STREAK = int(os.getenv("BTC_MIN_STREAK", "3"))  # 3+ inside the agree band
BTC_SOFT_STREAK = int(os.getenv("BTC_SOFT_STREAK", "2"))  # streak 2 also only inside the band
BTC_SL_PCT = float(os.getenv("BTC_SL_PCT", "0.01"))  # 1.0% — 1.5% made RR stuck at 1.0 vs M1 targets
BTC_MIN_MOVE_POINTS = int(os.getenv("BTC_MIN_MOVE_POINTS", "800"))
BTC_MIN_RR = float(os.getenv("BTC_MIN_RR", "1.0"))
# BTC M1 horizon is short — don't sit 3× window; timeouts were marking out losers.
BTC_EXPIRE_MULT = float(os.getenv("BTC_EXPIRE_MULT", "2.0"))
# Prefer earlier TP1 on BTC so more trades resolve before timeout.
BTC_TP1_FRAC = float(os.getenv("BTC_TP1_FRAC", "0.35"))
# Gold agree bands (journal: 75–90% best). Soft/outer still allowed with more risk.
GOLD_CORE_MIN = float(os.getenv("GOLD_CORE_MIN", os.getenv("GOLD_MIN_AGREE", "0.75")))
GOLD_CORE_MAX = float(os.getenv("GOLD_CORE_MAX", os.getenv("GOLD_MAX_AGREE", "0.90")))
GOLD_SOFT_MIN = float(os.getenv("GOLD_SOFT_MIN", "0.60"))  # 60–75%: selective
GOLD_SOFT_MIN_STREAK = int(os.getenv("GOLD_SOFT_MIN_STREAK", "2"))  # 60–75%: streak 2+ is enough
# Outer (<60% or >90%): allow as high-risk / smaller size.
GOLD_ALLOW_OUTER = os.getenv("GOLD_ALLOW_OUTER", "1").strip() not in ("0", "false", "False", "no")
GOLD_OUTER_LOT_MULT = float(os.getenv("GOLD_OUTER_LOT_MULT", "0.5"))
GOLD_SOFT_LOT_MULT = float(os.getenv("GOLD_SOFT_LOT_MULT", "0.75"))
# Mark SAFE/GUARANTEED (weak in gold journal). 1 = still send but labeled; skip = don't send.
GOLD_MARK_SAFE_GUARANTEED = os.getenv("GOLD_MARK_SAFE_GUARANTEED", "1").strip() not in (
    "0", "false", "False", "no",
)
GOLD_SKIP_SAFE_GUARANTEED = os.getenv("GOLD_SKIP_SAFE_GUARANTEED", "0").strip() not in (
    "0", "false", "False", "no",
)
# --- Grading restore (Dec 17): v4/v5 silenced the bot / bled SAFE.
# Default back to gold v3 score grading (SAFE≥2, GUAR≥4, streak≥2).
# GOLD_RESTORE_V3=1 wins even if Railway still has GOLD_V4=1.
GOLD_RESTORE_V3 = os.getenv("GOLD_RESTORE_V3", "1").strip() not in (
    "0", "false", "False", "no",
)
GOLD_V4 = os.getenv("GOLD_V4", "0").strip() not in ("0", "false", "False", "no")
GOLD_V5 = os.getenv("GOLD_V5", "0").strip() not in ("0", "false", "False", "no")
GOLD_V5_PRIMARY_ONLY = os.getenv("GOLD_V5_PRIMARY_ONLY", "0").strip() not in (
    "0", "false", "False", "no",
)
GOLD_V5_SAFE_UNLOCK_PIPS = float(os.getenv("GOLD_V5_SAFE_UNLOCK_PIPS", "50"))
GOLD_V5_SKIP_ASIA = os.getenv("GOLD_V5_SKIP_ASIA", "0").strip() not in (
    "0", "false", "False", "no",
)
if GOLD_RESTORE_V3:
    GOLD_V4 = False
    GOLD_V5 = False
    GOLD_V5_PRIMARY_ONLY = False
    GOLD_V5_SKIP_ASIA = False
GOLD_FIXED_PIPS = os.getenv("GOLD_FIXED_PIPS", "0").strip() not in (
    "0", "false", "False", "no",
)
if GOLD_RESTORE_V3:
    GOLD_FIXED_PIPS = False
GOLD_SL_PIPS = float(os.getenv("GOLD_SL_PIPS", "50"))
GOLD_TP1_PIPS = float(os.getenv("GOLD_TP1_PIPS", "50"))
GOLD_TP2_PIPS = float(os.getenv("GOLD_TP2_PIPS", "100"))
GOLD_TP3_PIPS = float(os.getenv("GOLD_TP3_PIPS", "150"))
# V6 (Dec 24): streak 3–4 + agree 90%+ on the $5 / $5 / $10 / $15 book.
# Journal: streak 3–4 is the only large green slice (+823 / 106). V6 wins over restore.
GOLD_GRADE_V6 = os.getenv("GOLD_GRADE_V6", "1").strip() not in (
    "0", "false", "False", "no",
)
GOLD_V6_MIN_AGREE = float(os.getenv("GOLD_V6_MIN_AGREE", "0.90"))
if GOLD_GRADE_V6:
    GOLD_V4 = False
    GOLD_V5 = False
    GOLD_FIXED_PIPS = True
    GOLD_SL_PIPS = 50.0
    GOLD_TP1_PIPS = 50.0
    GOLD_TP2_PIPS = 100.0
    GOLD_TP3_PIPS = 150.0
    GOLD_MIN_STREAK = 3
    GOLD_SAFE_MIN_STREAK = 3
    GOLD_MAX_STREAK = 4
    GOLD_SKIP_ASIA_ALL = True
    GOLD_SKIP_LATE = True
    GOLD_SEND_RISKY = False
# Weak hours (UTC). Default drops 7–8 so London open (10:00–12:00 UTC+3) can
# fire after Asia 00–06 — those hours were silencing the morning session.
GOLD_V4_BAD_HOURS = {
    int(x) for x in os.getenv("GOLD_V4_BAD_HOURS", "13,20,23").split(",") if x.strip().isdigit()
}
# Railway may still have old 1,4,7,8,… — never ban London 07–08 under v5 Asia gate.
if GOLD_V5_SKIP_ASIA:
    GOLD_V4_BAD_HOURS = {h for h in GOLD_V4_BAD_HOURS if h not in (7, 8)}
# Primary = streak 3 (GUARANTEED). Secondary = streak 2/4 (SAFE) only if WR allows.
GOLD_V4_PRIMARY_STREAK = int(os.getenv("GOLD_V4_PRIMARY_STREAK", "3"))
GOLD_V4_SECONDARY_STREAKS = {
    int(x) for x in os.getenv("GOLD_V4_SECONDARY_STREAKS", "2,4").split(",") if x.strip().isdigit()
}
GOLD_V4_WR_LOOKBACK = int(os.getenv("GOLD_V4_WR_LOOKBACK", "8"))
GOLD_V4_WR_MIN_TRADES = int(os.getenv("GOLD_V4_WR_MIN_TRADES", "4"))
# Gold v3 score grading (restored default).
GOLD_SCORE_GRADING = os.getenv("GOLD_SCORE_GRADING", "1").strip() not in (
    "0", "false", "False", "no",
)
if GOLD_RESTORE_V3:
    GOLD_SCORE_GRADING = True
# v3 tiers: GUARANTEED ≥4 · SAFE ≥2 · RISKY off.
GOLD_SCORE_GUARANTEED = int(os.getenv("GOLD_SCORE_GUARANTEED", "4"))
GOLD_SCORE_SAFE = int(os.getenv("GOLD_SCORE_SAFE", "2"))
GOLD_SCORE_RISKY = int(os.getenv("GOLD_SCORE_RISKY", "0"))
GOLD_MIN_STREAK = int(os.getenv("GOLD_MIN_STREAK", "2"))
GOLD_MID_SCORE_MIN_STREAK = int(os.getenv("GOLD_MID_SCORE_MIN_STREAK", "3"))
GOLD_SEND_RISKY = os.getenv("GOLD_SEND_RISKY", "0").strip() not in (
    "0", "false", "False", "no",
)
# Railway may still have GOLD_SCORE_GUARANTEED=3 from the dig era — that labeled
# score+3 streak-2 as GUARANTEED and farmed Asia SAFE into the daily loss stop.
# Streak≥3 for ALL grades: score-path replay locks Dec 7 (+324) and Dec 10 (+337).
if GOLD_RESTORE_V3:
    GOLD_SCORE_GUARANTEED = 4
    GOLD_SCORE_SAFE = 2
    GOLD_MIN_STREAK = 3
    GOLD_MID_SCORE_MIN_STREAK = 3
    GOLD_SEND_RISKY = False
# Overnight dig (00–06 UTC) spent the day budget before London. Replay: Asia ALL
# off + SAFE streak≥3 locks Dec 10 at +319; Asia SAFE-only still loss-stopped.
GOLD_SKIP_ASIA_ALL = os.getenv(
    "GOLD_SKIP_ASIA_ALL", "1" if GOLD_RESTORE_V3 else "0"
).strip() not in ("0", "false", "False", "no")
# Legacy: SAFE-only Asia skip (ignored when GOLD_SKIP_ASIA_ALL is on).
GOLD_SKIP_ASIA_SAFE = os.getenv(
    "GOLD_SKIP_ASIA_SAFE", "1" if GOLD_RESTORE_V3 else "0"
).strip() not in ("0", "false", "False", "no")
# Weak streak-2 SAFE bled the climb; SAFE needs streak≥3 toward 300–500.
GOLD_SAFE_MIN_STREAK = int(
    os.getenv("GOLD_SAFE_MIN_STREAK", "3" if GOLD_RESTORE_V3 else "2")
)
# Streak 5+ exhaustion: Dec 18/20 SAFE st5 still SL'd. Cap sends at 4.
GOLD_MAX_STREAK = int(os.getenv("GOLD_MAX_STREAK", "4" if GOLD_RESTORE_V3 else "99"))
# Late NY 22–23 UTC chopped Dec 20 (two SLs into the close).
GOLD_SKIP_LATE = os.getenv(
    "GOLD_SKIP_LATE", "1" if GOLD_RESTORE_V3 else "0"
).strip() not in ("0", "false", "False", "no")
if GOLD_RESTORE_V3:
    GOLD_MAX_STREAK = 4
    GOLD_SKIP_LATE = True
if GOLD_GRADE_V6:
    GOLD_FIXED_PIPS = True
    GOLD_SL_PIPS = 50.0
    GOLD_TP1_PIPS = 50.0
    GOLD_TP2_PIPS = 100.0
    GOLD_TP3_PIPS = 150.0
    GOLD_MIN_STREAK = 3
    GOLD_SAFE_MIN_STREAK = 3
    GOLD_MAX_STREAK = 4
    GOLD_SKIP_ASIA_ALL = True
    GOLD_SKIP_LATE = True
    GOLD_SEND_RISKY = False
# Keep GUARANTEED label for top tier. Set 1 to flatten all to SAFE.
GOLD_GUARANTEED_AS_SAFE = os.getenv("GOLD_GUARANTEED_AS_SAFE", "0").strip() not in (
    "0", "false", "False", "no",
)
# Gold reverse only when effective score ≥ this (incl. reverse streak bonus).
GOLD_REVERSE_MIN_SCORE = int(os.getenv("GOLD_REVERSE_MIN_SCORE", str(GOLD_SCORE_GUARANTEED)))
# Asia / tight-SL score bonuses off by default (over-graded overnight BUY SL farm).
GOLD_SCORE_ASIA_BONUS = os.getenv("GOLD_SCORE_ASIA_BONUS", "0").strip() not in (
    "0", "false", "False", "no",
)
GOLD_SCORE_SL25_BONUS = os.getenv("GOLD_SCORE_SL25_BONUS", "0").strip() not in (
    "0", "false", "False", "no",
)
# Behind pip floor: always reward SL≤25 (+1) — tight-SL SELL is today's +185 edge.
DAILY_PIP_CATCHUP_SL25_BONUS = os.getenv("DAILY_PIP_CATCHUP_SL25_BONUS", "1").strip() not in (
    "0", "false", "False", "no",
)
# Daily pip goal (gold). Stop new entries at MAX; /stats tracks progress to MIN–MAX.
DAILY_PIP_GOAL = os.getenv("DAILY_PIP_GOAL", "1").strip() not in (
    "0", "false", "False", "no",
)
DAILY_PIP_TARGET_MIN = float(os.getenv("DAILY_PIP_TARGET_MIN", "300"))
DAILY_PIP_TARGET_MAX = float(os.getenv("DAILY_PIP_TARGET_MAX", "500"))
# Dec 10 hit +310 then kept trading and bled to +147. Lock new entries once
# the day is in the 300–500 zone (at MIN) so the goal stays banked. Set 0 to
# keep hunting until MAX (500).
DAILY_PIP_LOCK_AT_MIN = os.getenv(
    "DAILY_PIP_LOCK_AT_MIN", "1" if GOLD_RESTORE_V3 else "0"
).strip() not in ("0", "false", "False", "no")
# If one grade is bleeding, skip it / switch to the other when score allows.
ADAPTIVE_GRADE = os.getenv("ADAPTIVE_GRADE", "1").strip() not in (
    "0", "false", "False", "no",
)
ADAPTIVE_GRADE_LOOKBACK = int(os.getenv("ADAPTIVE_GRADE_LOOKBACK", "6"))
ADAPTIVE_GRADE_MIN_TRADES = int(os.getenv("ADAPTIVE_GRADE_MIN_TRADES", "3"))
ADAPTIVE_GRADE_BLEED_PIPS = float(os.getenv("ADAPTIVE_GRADE_BLEED_PIPS", "-40"))
# Same idea for BUY vs SELL — recent BUY farmed SL while SELL carried days toward 300+.
ADAPTIVE_SIDE = os.getenv("ADAPTIVE_SIDE", "1").strip() not in (
    "0", "false", "False", "no",
)
ADAPTIVE_SIDE_LOOKBACK = int(os.getenv("ADAPTIVE_SIDE_LOOKBACK", "8"))
ADAPTIVE_SIDE_MIN_TRADES = int(os.getenv("ADAPTIVE_SIDE_MIN_TRADES", "4"))
ADAPTIVE_SIDE_BLEED_PIPS = float(os.getenv("ADAPTIVE_SIDE_BLEED_PIPS", "-80"))
# Faster side lean under restore (match grade cold at −40 / 2 trades) so the
# working BUY/SELL can carry the day toward 300–500.
if GOLD_RESTORE_V3 and ADAPTIVE_SIDE_BLEED_PIPS < -40:
    ADAPTIVE_SIDE_BLEED_PIPS = -40.0
# Hot-side "keep for goal" still needs quality — weak streak2/score2 SELL just SL'd fast.
GOLD_GOAL_KEEP_MIN_STREAK = int(os.getenv("GOLD_GOAL_KEEP_MIN_STREAK", "3"))
GOLD_GOAL_KEEP_MIN_SCORE = int(os.getenv("GOLD_GOAL_KEEP_MIN_SCORE", "3"))
# Behind daily pip floor on a hot side: stretch TP2/TP3 so winners bank more toward 300–500.
DAILY_PIP_CATCHUP_TP2_R = float(os.getenv("DAILY_PIP_CATCHUP_TP2_R", "2.5"))
DAILY_PIP_CATCHUP_TP3_R = float(os.getenv("DAILY_PIP_CATCHUP_TP3_R", "3.5"))
# Behind floor: on hot side only allow GUARANTEED or strong (streak/score) SAFE.
DAILY_PIP_CATCHUP_STRONG_ONLY = os.getenv("DAILY_PIP_CATCHUP_STRONG_ONLY", "1").strip() not in (
    "0", "false", "False", "no",
)
# Strong SELL with SL ≤22 pips is the +184 path; wide SL strong GUAR bled — skip those in catch-up.
# Under GOLD_FIXED_PIPS the book IS 50 — never require tighter than the fixed SL.
GOLD_CATCHUP_MAX_SL_PIPS = float(os.getenv("GOLD_CATCHUP_MAX_SL_PIPS", "25"))


def gold_max_sl_pips_gate():
    """Effective max SL for catch-up / thaw gates (respects fixed 50 book)."""
    if GOLD_FIXED_PIPS:
        return max(GOLD_CATCHUP_MAX_SL_PIPS, GOLD_SL_PIPS)
    return GOLD_CATCHUP_MAX_SL_PIPS
# Catch-up streak ceiling. 5 = allow st5 (today's +57 TP2 was st5); 0 = no cap.
# Rely on SL-streak pause for chop, not a hard st4 wall.
GOLD_CATCHUP_MAX_STREAK = int(os.getenv("GOLD_CATCHUP_MAX_STREAK", "5"))
# After this many consecutive SL/BE on same side+grade, pause that combo while behind.
DAILY_PIP_CATCHUP_SL_STREAK_PAUSE = int(os.getenv("DAILY_PIP_CATCHUP_SL_STREAK_PAUSE", "2"))
# Only count those if the newest one is within this many minutes (45m was too short — overnight bleed).
DAILY_PIP_CATCHUP_SL_PAUSE_MINUTES = float(os.getenv("DAILY_PIP_CATCHUP_SL_PAUSE_MINUTES", "180"))
# If UTC-day gold pips already ≤ this, stop catch-up overrides (stop digging).
DAILY_PIP_CATCHUP_ABORT_BELOW = float(os.getenv("DAILY_PIP_CATCHUP_ABORT_BELOW", "0"))
# Hard day stop: no new gold entries once day pips ≤ this (circuit breaker).
# v4 fixed 50-pip SL: −50 = one SL ends the day and kills recovery (Dec 10 sim
# stopped at −50 then would have been +450). Default −150 = 3R under the book.
# Floor at 3R even if Railway still has DAILY_PIP_LOSS_STOP=-50 from the dig era.
_loss_raw = os.getenv("DAILY_PIP_LOSS_STOP")
if _loss_raw is None or str(_loss_raw).strip() == "":
    DAILY_PIP_LOSS_STOP = -100.0
else:
    DAILY_PIP_LOSS_STOP = float(_loss_raw)
# Restored v3: don't inherit a v4 latch deeper than -100 from Railway env.
if GOLD_RESTORE_V3 and DAILY_PIP_LOSS_STOP < -100.0:
    DAILY_PIP_LOSS_STOP = -100.0
if GOLD_V4 and GOLD_FIXED_PIPS:
    _cap = -2.0 * GOLD_SL_PIPS
    if DAILY_PIP_LOSS_STOP < _cap:
        DAILY_PIP_LOSS_STOP = _cap

# Both-cold thaw: skip Asia (00–06 UTC) — overnight SELL GUAR farmed SL today.
GOLD_THAW_SKIP_ASIA = os.getenv("GOLD_THAW_SKIP_ASIA", "1").strip() not in (
    "0", "false", "False", "no",
)
# Catch-up runners: after TP1, park SL at entry (BE) instead of TP1 so price can reach TP2.
# Restore week: 4 TP1 hits reversed to BE and never reached TP2 (~135 pips left).
# TP2 winners ran TP1→TP2 without needing BE room. Lock TP1 after TP1 under restore.
DAILY_PIP_CATCHUP_HOLD_TP2 = os.getenv("DAILY_PIP_CATCHUP_HOLD_TP2", "1").strip() not in (
    "0", "false", "False", "no",
)
if GOLD_RESTORE_V3:
    DAILY_PIP_CATCHUP_HOLD_TP2 = False
# After TP1/TP2, park SL this many account-$ away from the TP (not told to channel).
LOCK_USD_MARGIN = float(os.getenv("LOCK_USD_MARGIN", "3"))
# Last-candle confirm gate. Stats showed candle-blocked SAFE setups were winners —
# default OFF so we don't skip those. Set REQUIRE_CANDLE=1 to turn the gate back on.
REQUIRE_CANDLE = os.getenv("REQUIRE_CANDLE", "0").strip() not in ("0", "false", "False", "no")
# Legacy: when REQUIRE_CANDLE is on, BTC can still waive on a strong streak.
BTC_SKIP_CANDLE_IF_STREAK = os.getenv("BTC_SKIP_CANDLE_IF_STREAK", "1").strip() not in (
    "0", "false", "False", "no",
)
# Never spam Telegram with "no entry yet" skips. Only entries + TP/SL updates.
NOTIFY_SKIPS = False
HEARTBEAT_MINUTES = float(os.getenv("HEARTBEAT_MINUTES", "0"))  # 0 = no "still online" spam
# After an SL, wait before the next entry (stops chase/revenge signals).
COOLDOWN_MINUTES = float(os.getenv("COOLDOWN_MINUTES", "15"))
# When behind the daily pip min, use a shorter SL cooldown so we can still hunt.
DAILY_PIP_CATCHUP_COOLDOWN = float(os.getenv("DAILY_PIP_CATCHUP_COOLDOWN", "5"))
# Behind floor after a win: shorter cool so we don't miss the next tight SELL in a run.
DAILY_PIP_CATCHUP_WIN_COOLDOWN = float(os.getenv("DAILY_PIP_CATCHUP_WIN_COOLDOWN", "2"))
# Consecutive realized $ losses → pause, then prefer a safer next entry.
LOSS_PAUSE_USD = float(os.getenv("LOSS_PAUSE_USD", "7"))
LOSS_PAUSE_MINUTES = float(os.getenv("LOSS_PAUSE_MINUTES", "30"))
# Win hype spam guard — only one short "booom" every N seconds (never on SL).
HYPE_MIN_SECONDS = float(os.getenv("HYPE_MIN_SECONDS", "2700"))  # 45 min
# Reject a new signal if live price is already at/through SL, or this far toward SL.
ENTRY_SL_ABORT_FRAC = float(os.getenv("ENTRY_SL_ABORT_FRAC", "0.5"))
# Replace open trade only with a stronger OPPOSITE setup (not every contrary signal).
ALLOW_REVERSE = os.getenv("ALLOW_REVERSE", "1").strip() not in ("0", "false", "False", "no")
REVERSE_MIN_AGREE_EDGE = float(os.getenv("REVERSE_MIN_AGREE_EDGE", "0.10"))
GRADE_RANK = {"RISKY": 1, "SAFE": 2, "GUARANTEED": 3}
# After TP1, move stop UP to TP1 (lock that profit) so the trade can continue to TP2.
MOVE_SL_TO_TP1_AFTER_TP1 = os.getenv("MOVE_SL_TO_TP1_AFTER_TP1", "1").strip() not in (
    "0", "false", "False", "no",
)
# Base lot = SAFE size. GUARANTEED / RISKY scale from this (Exness usually 0.01 steps).
LOT_SIZE = float(os.getenv("LOT_SIZE", "0.01"))
# Same size as SAFE — no 0.02 bump on GUARANTEED (session GUARANTEED bled).
LOT_MULT_GUARANTEED = float(os.getenv("LOT_MULT_GUARANTEED", "1.0"))
LOT_MULT_SAFE = float(os.getenv("LOT_MULT_SAFE", "1.0"))
LOT_MULT_RISKY = float(os.getenv("LOT_MULT_RISKY", "0.5"))
LOT_MIN = float(os.getenv("LOT_MIN", "0.01"))
# $ per 1.00 price move per 1.00 lot.
# Crypto Exness CFDs ≈ $1. Gold XAUUSD: 0.01 lot ≈ $1 per $1 move → $100 per full lot.
USD_PER_PRICE_PER_LOT = float(os.getenv("USD_PER_PRICE_PER_LOT", "1"))
GOLD_USD_PER_PRICE_PER_LOT = float(os.getenv("GOLD_USD_PER_PRICE_PER_LOT", "100"))
# Gold pip = 0.1 on price → 10 pips = $1 move = ~$1 @ 0.01 lot (Exness).
GOLD_PIP_SIZE = float(os.getenv("GOLD_PIP_SIZE", "0.1"))
# Spot gold feed (Exness-like). Yahoo GC=F is futures and can sit ~$20–40 above spot.
GOLD_SPOT_URL = os.getenv("GOLD_SPOT_URL", "https://api.gold-api.com/price/XAU").strip()
GOLD_BASIS_CACHE_SECONDS = float(os.getenv("GOLD_BASIS_CACHE_SECONDS", "5"))
_gold_spot_cache = {"price": None, "ts": 0.0}

POLL_SECONDS = int(os.getenv("POLL_SECONDS", "10"))  # idle / scanning
# Open trade: poll live ticks fast so TP/SL fire the moment price tags them.
WATCH_POLL_SECONDS = int(os.getenv("WATCH_POLL_SECONDS", "3"))
EXPIRE_HOURS = float(os.getenv("EXPIRE_HOURS", "4"))  # hard cap; live expire uses forecast horizon too
STALE_TICK_SECONDS = int(os.getenv("STALE_TICK_SECONDS", "180"))
STATE_FILE = os.getenv("STATE_FILE", os.path.join(BOT_DIR, "state.json"))
# Key for the open-signal state in the database. Only one bot should run per key.
BOT_INSTANCE = os.getenv("BOT_INSTANCE", "main")
SHADOW_RESOLVE_SECONDS = 60
KRONOS_REPO = os.getenv("KRONOS_REPO", os.path.join(BOT_DIR, "Kronos"))
KRONOS_SIZE = os.getenv("KRONOS_SIZE", "mini").strip().lower()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("signal-bot")

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None

HAVE_MT5 = False
PREDICTOR = None
_mt5_warned = False
_bound_symbol = None
_tg_offset = None
# Last good Yahoo/MT5 candle frame per symbol — used if a download flakes.
_candle_cache = {}


def is_crypto(symbol=None):
    sym = (symbol or SYMBOL).upper()
    return "BTC" in sym or "ETH" in sym


def is_btc(symbol=None):
    return "BTC" in (symbol or SYMBOL).upper()


def is_gold(symbol=None):
    sym = (symbol or SYMBOL).upper()
    return "XAU" in sym or "GOLD" in sym


def usd_per_price_per_lot(symbol=None):
    """Contract $ sensitivity for P/L estimates (per 1.00 lot, $1.00 price move)."""
    if is_gold(symbol):
        return GOLD_USD_PER_PRICE_PER_LOT
    return USD_PER_PRICE_PER_LOT


def pip_size(symbol=None):
    """Display pip size. Gold: 0.1 (10 pips = $1). Crypto: chart point."""
    if is_gold(symbol):
        return GOLD_PIP_SIZE if GOLD_PIP_SIZE > 0 else 0.1
    return POINT if POINT > 0 else 0.01


def points_to_pips(points, symbol=None):
    """Convert internal POINT units to display pips."""
    return float(points) * POINT / pip_size(symbol)


def pips_to_points(pips, symbol=None):
    """Convert display pips to internal POINT units."""
    return float(pips) * pip_size(symbol) / POINT


def gold_fixed_level_points():
    """Fixed gold book. 50/50/100/150 pips = $5 SL / $5 TP1 / $10 TP2 / $15 TP3 @ 0.01."""
    return (
        pips_to_points(GOLD_SL_PIPS),
        pips_to_points(GOLD_TP1_PIPS),
        pips_to_points(GOLD_TP2_PIPS),
        pips_to_points(GOLD_TP3_PIPS),
    )


def gold_v6_grade(streak, agree, move, rr, min_rr):
    """
    Productivity grade from the full gold journal.
    Send only streak 3–4 with agree ≥ 90%. Streak 4 = GUARANTEED, streak 3 = SAFE.
    """
    if move <= 0 or rr < min_rr:
        return None, "gold needs move + RR"
    st = int(streak or 0)
    ag = float(agree or 0)
    if st < GOLD_MIN_STREAK:
        return None, f"gold needs streak {GOLD_MIN_STREAK}+ (have {st})"
    if GOLD_MAX_STREAK > 0 and st > GOLD_MAX_STREAK:
        return None, f"gold streak {st} exhausted (max {GOLD_MAX_STREAK})"
    if ag < GOLD_V6_MIN_AGREE:
        return None, f"gold v6 needs agree {GOLD_V6_MIN_AGREE:.0%}+ (have {ag:.0%})"
    if st >= 4:
        return "GUARANTEED", None
    return "SAFE", None


def _today_grade_pips(grade):
    """Closed pip total for grade on the current UTC day (0 if none)."""
    try:
        _p, _n, by = today_closed_pip_pnl()
        return float((by or {}).get(grade) or 0.0)
    except Exception:
        return 0.0


def gold_v4_structure_grade(streak, hour_utc, move):
    """
    Week study: streak-3 primary. SAFE 2/4 only after GUAR is already green
    today (unlock at +50) — week sim +1000 / two 300-pip days, without the
    Dec 16–17 SAFE-first bleed. Asia 00–06 flat.
    """
    try:
        streak = int(streak or 0)
        hour_utc = int(hour_utc)
    except (TypeError, ValueError):
        return None, "bad streak/hour"
    if float(move or 0) <= 0:
        return None, "no directional move"
    if GOLD_V5_SKIP_ASIA and 0 <= hour_utc <= 6:
        return None, f"Asia {hour_utc:02d} UTC off (overnight bleed)"
    if streak >= 5:
        return None, "streak 5+ exhaustion (week study)"
    if streak == GOLD_V4_PRIMARY_STREAK:
        if hour_utc in GOLD_V4_BAD_HOURS:
            return None, f"hour {hour_utc:02d} UTC weak — primary skipped"
        return "GUARANTEED", None
    if streak in GOLD_V4_SECONDARY_STREAKS:
        if hour_utc in GOLD_V4_BAD_HOURS:
            return None, f"hour {hour_utc:02d} UTC weak — secondary skipped"
        if GOLD_V5_PRIMARY_ONLY:
            g_today = _today_grade_pips("GUARANTEED")
            if g_today < GOLD_V5_SAFE_UNLOCK_PIPS:
                return None, (
                    f"SAFE locked — need GUAR ≥+{GOLD_V5_SAFE_UNLOCK_PIPS:.0f}p today "
                    f"(have {g_today:+.0f})"
                )
            return "SAFE", None
        return "SAFE", None
    return None, f"need streak {GOLD_V4_PRIMARY_STREAK} (or {sorted(GOLD_V4_SECONDARY_STREAKS)}) — have {streak}"


def grade_winrate_map(side=None):
    """Rolling win rate per SAFE/GUARANTEED for adaptive switch."""
    out = {
        "SAFE": {"n": 0, "wins": 0, "wr": None, "pips": 0.0},
        "GUARANTEED": {"n": 0, "wins": 0, "wr": None, "pips": 0.0},
    }
    if not is_gold():
        return out
    sym_sql, sym_params = journal_symbol_clause()
    side = (side or "").upper() or None
    try:
        if side in ("BUY", "SELL"):
            df = JOURNAL.fetch_df(
                f"SELECT grade, result_pts, outcome FROM trades "
                f"WHERE {sym_sql} AND outcome IS NOT NULL AND outcome <> 'open' "
                f"AND grade IN ('SAFE','GUARANTEED') AND side=%s "
                f"ORDER BY opened_at DESC LIMIT %s",
                sym_params + (side, max(GOLD_V4_WR_LOOKBACK * 3, 24)),
            )
        else:
            df = JOURNAL.fetch_df(
                f"SELECT grade, result_pts, outcome FROM trades "
                f"WHERE {sym_sql} AND outcome IS NOT NULL AND outcome <> 'open' "
                f"AND grade IN ('SAFE','GUARANTEED') "
                f"ORDER BY opened_at DESC LIMIT %s",
                sym_params + (max(GOLD_V4_WR_LOOKBACK * 3, 24),),
            )
    except Exception:
        return out
    if df is None or df.empty:
        return out
    for grade in ("SAFE", "GUARANTEED"):
        part = df[df["grade"] == grade].head(GOLD_V4_WR_LOOKBACK)
        if part.empty:
            continue
        pips = _stats_pips(part)
        wins = int((pips > 0).sum())
        n = len(part)
        out[grade] = {
            "n": n,
            "wins": wins,
            "wr": (wins / n) if n else None,
            "pips": float(pips.sum()),
        }
    return out


def pips_between(side, entry, exit_price, symbol=None):
    """Signed pip distance using the symbol's pip size."""
    direction = 1 if side == "BUY" else -1
    return (float(exit_price) - float(entry)) * direction / pip_size(symbol)


def yahoo_ticker(symbol=None):
    sym = (symbol or SYMBOL).upper()
    for key, ticker in YAHOO_MAP.items():
        if key in sym:
            return ticker
    if "BTC" in sym:
        return "BTC-USD"
    if "ETH" in sym:
        return "ETH-USD"
    if "XAU" in sym or "GOLD" in sym:
        return "GC=F"
    return "BTC-USD"


def default_point_for(symbol):
    """Sane point size when MetaTrader is offline (Yahoo has no point)."""
    if is_crypto(symbol):
        return 0.01
    return 0.01


def choice_menu():
    return (
        "Pick what I should watch now:\n"
        "/gold  — XAUUSD (M5 by default, weekends closed)\n"
        "/btc   — BTCUSD (M1 by default, usually 24/7)\n"
        "/eth   — ETHUSD (M5 by default, usually 24/7)\n"
        f"/m1 /m5 — chart timeframe (now M{SIGNAL_TF_MIN})\n"
        "/status — current symbol + market + TF\n"
        "/stats — session stats (clearable)\n"
        "/statsall — all-time stats (kept forever)\n"
        "/clearstats — zero the session stats page\n"
        "/clearpause or /unpause — end $ loss pause now\n"
        "/agree — agree-band performance (shadow)\n"
        "/nearmiss — SL near-misses (how close to TP)\n"
        "/trades — last sent trades\n"
        "/auto on|off — place/close XM/MT5 orders (needs MT5)\n"
        "/autostatus — auto-trade caps + kill switch\n"
        "/pnl — today + all-time profit/loss\n"
        "/resetdaily — zero today's P/L (all-time kept)\n"
        "/news — USD economic calendar status\n"
        "/backtest — last backtest result\n"
        "/help"
    )


def pred_len_for(tf_min=None, symbol=None):
    """Kronos horizon: gold M5 uses a shorter 6-bar window; others keep M5/M1 defaults."""
    tf = int(tf_min if tf_min is not None else SIGNAL_TF_MIN)
    if is_gold(symbol) and tf == 5:
        return PRED_LEN_GOLD_M5
    return PRED_LEN_M5 if tf == 5 else PRED_LEN_M1


def apply_timeframe(tf_min, state=None):
    """Set M1 or M5 and matching Kronos horizon. Clears the scan cursor."""
    global SIGNAL_TF_MIN, PRED_LEN
    tf_min = int(tf_min)
    if tf_min not in (1, 5):
        raise ValueError("timeframe must be 1 or 5")
    SIGNAL_TF_MIN = tf_min
    PRED_LEN = pred_len_for(tf_min)
    if state is not None:
        state["tf_min"] = tf_min
        state["last_candle"] = None
    log.info("Timeframe M%s · forecast next %s candles (~%s min)", tf_min, PRED_LEN, PRED_LEN * tf_min)


def expire_limit_hours():
    """Don't sit on a trade forever — ~3× forecast window (BTC uses a tighter mult)."""
    horizon_h = (PRED_LEN * SIGNAL_TF_MIN) / 60.0
    mult = BTC_EXPIRE_MULT if is_btc() else 3.0
    # BTC M1: floor 0.75h so a dead trade doesn't eat the whole night.
    floor_h = 0.75 if is_btc() else 1.0
    return min(EXPIRE_HOURS, max(floor_h, horizon_h * mult))


def gold_setup_score_v2(agree, streak, end_pips):
    """
    Previous gold score (pre-v3). Kept for /stats what-if compare.
      agree 90%+ +2 · 75–90% −1 · <75% −2
      streak 2–3 +2 · streak ≥4 −3
      streak 0–1 with 10–25 pip forecast −1
    """
    score = 0
    if agree >= 0.90:
        score += 2
    elif agree >= 0.75:
        score -= 1
    else:
        score -= 2
    st = int(streak or 0)
    if st >= GUARANTEED_STREAK:
        score -= 3
    elif st >= 2:
        score += 2
    if st <= 1 and 10 <= float(end_pips or 0) < 25:
        score -= 1
    return score


def gold_setup_score(
    agree,
    streak,
    end_pips,
    rr=None,
    sl_pips=None,
    hour_utc=None,
    is_reverse=False,
):
    """
    Gold v3 score (tightened after Dec 11 bleed).
      agree ≥95% +1
      RR > 2.01 +1
      forecast 15–40 pips −1 (dead zone)
      Asia 00–05 / SL≤25 bonuses OFF by default (GOLD_SCORE_ASIA_BONUS / SL25)
      catch-up (behind daily floor): SL≤25 +1 so tight setups reach GUARANTEED
      early streak 3–4 +2 · streak 2 +1 · streak ≥5 −2
      reverse entry with streak ≥2 +1
    Hard send gate GOLD_MIN_STREAK is applied in analyze(), not here.
    """
    score = 0
    parts = []
    if agree >= 0.95:
        score += 1
        parts.append("agree95+ +1")
    if rr is not None and float(rr) > 2.01:
        score += 1
        parts.append("rr>2 +1")
    # Dead-zone forecast penalty. Waive on streak≥3 — that path locks 300-pip
    # days in replay; the −1 was turning bare st3 into score+1 skips.
    if end_pips is not None and 15 < float(end_pips) < 40:
        st_for_endp = int(streak or 0)
        if st_for_endp >= 3:
            parts.append("endp15-40 waived (st3+)")
        else:
            score -= 1
            parts.append("endp15-40 -1")
    if GOLD_SCORE_ASIA_BONUS and hour_utc is not None and 0 <= int(hour_utc) <= 5:
        score += 1
        parts.append("asia00-05 +1")
    sl25_on = GOLD_SCORE_SL25_BONUS
    if not sl25_on and DAILY_PIP_CATCHUP_SL25_BONUS:
        try:
            # Only while catch-up is still allowed (day not red). Behind+red used
            # to inflate weak setups to fake GUARANTEED while digging.
            behind, _ = behind_daily_pip_floor()
            sl25_on = bool(behind) and catchup_allowed()
        except Exception:
            sl25_on = False
    if sl25_on and sl_pips is not None and float(sl_pips) <= 25:
        score += 1
        parts.append("sl<=25 +1")
    st = int(streak or 0)
    if st in (3, 4):
        # Streak 4 was a silent 0 — under-scored strong early pushes vs streak 3.
        score += 2
        parts.append(f"streak{st} +2")
    elif st == 2:
        score += 1
        parts.append("streak2 +1")
    elif st >= 5:
        # Exhaustion −2. Catch-up + tight SL: waive only (no +2) — st5/+5 GUAR just SL'd.
        waive = False
        if (
            DAILY_PIP_CATCHUP_SL25_BONUS
            and sl_pips is not None
            and float(sl_pips) <= 25
        ):
            try:
                behind, _ = behind_daily_pip_floor()
                waive = bool(behind) and catchup_allowed()
            except Exception:
                waive = False
        if waive:
            parts.append(f"streak{st} exhaust waived (catch-up tight SL)")
        else:
            score -= 2
            parts.append(f"streak{st} -2")
    if is_reverse and st >= 2:
        score += 1
        parts.append("reverse+streak +1")
    return score, parts


def _grade_old_band(agree, streak, move, rr, min_rr=2.0):
    """Pre-score gold band: core/soft SAFE, outer skipped."""
    try:
        agree = float(agree)
        streak = int(streak or 0)
        move = float(move or 0)
        rr = float(rr or 0)
    except (TypeError, ValueError):
        return None
    if move <= 0 or rr < min_rr:
        return None
    if 0.75 <= agree <= 0.90:
        return "SAFE"
    if 0.60 <= agree < 0.75:
        return "SAFE" if streak >= 2 else None
    return None


def _scan_result_usd_01(result_pts, symbol=None):
    """Shadow P/L at 0.01 lot from scan result_pts."""
    try:
        pts = float(result_pts)
    except (TypeError, ValueError):
        return 0.0
    return pts * POINT * usd_per_price_per_lot(symbol or SYMBOL) * 0.01


def live_entry_still_valid(side, entry, sl, bid, ask):
    """
    False if live price is already at/through SL, or has traveled ENTRY_SL_ABORT_FRAC
    of the way from entry toward SL (stops instant SL spam after send).
    """
    try:
        entry, sl = float(entry), float(sl)
        bid, ask = float(bid), float(ask)
    except (TypeError, ValueError):
        return True, None
    frac = max(0.0, min(1.0, ENTRY_SL_ABORT_FRAC))
    if side == "BUY":
        px = bid
        if px <= sl:
            return False, f"live bid {fmt(px)} already at/through SL {fmt(sl)}"
        risk = entry - sl
        if risk > 0 and (entry - px) >= risk * frac:
            adv = abs(entry - px) / pip_size()
            return False, (
                f"live bid {fmt(px)} already {adv:.0f} pips against entry "
                f"({frac:.0%} of SL distance)"
            )
    else:
        px = ask
        if px >= sl:
            return False, f"live ask {fmt(px)} already at/through SL {fmt(sl)}"
        risk = sl - entry
        if risk > 0 and (px - entry) >= risk * frac:
            adv = abs(px - entry) / pip_size()
            return False, (
                f"live ask {fmt(px)} already {adv:.0f} pips against entry "
                f"({frac:.0%} of SL distance)"
            )
    return True, None


def note_trade_result_for_loss_usd(state, result_usd, outcome):
    """
    Track consecutive realized $ losses. At −LOSS_PAUSE_USD, pause LOSS_PAUSE_MINUTES.
    Use /clearpause or /unpause anytime to resume early.
    """
    usd = float(result_usd or 0)
    if usd >= 0:
        state["loss_streak_usd"] = 0.0
        state["loss_streak_n"] = 0
        return False

    streak_usd = float(state.get("loss_streak_usd") or 0.0) + usd
    streak_n = int(state.get("loss_streak_n") or 0) + 1
    state["loss_streak_usd"] = streak_usd
    state["loss_streak_n"] = streak_n

    if LOSS_PAUSE_USD <= 0:
        return False
    if streak_usd > -abs(LOSS_PAUSE_USD):
        return False

    until = (
        pd.Timestamp.now(tz="UTC") + pd.Timedelta(minutes=LOSS_PAUSE_MINUTES)
    ).isoformat()
    state["cooldown_until"] = until
    state["streak_cooldown"] = True
    state["safe_mode_remaining"] = 0
    send(
        f"⏸ ${abs(LOSS_PAUSE_USD):.0f} loss pause\n"
        f"{streak_n} losses in a row · {money(streak_usd)} "
        f"(limit −${LOSS_PAUSE_USD:.0f})\n"
        f"Last outcome: {outcome}\n"
        f"No new signals for ~{LOSS_PAUSE_MINUTES:.0f} min.\n"
        f"Resumes after {until[:16]} UTC\n"
        f"Unpause anytime: /clearpause or /unpause"
    )
    state["loss_streak_usd"] = 0.0
    state["loss_streak_n"] = 0
    return True


def effective_sl_cooldown_minutes():
    """
    SL cooldown. If behind daily pip floor, shorten so we can still chase the
    300–500 goal with the hot side/grade filters (not revenge size — just pace).
    """
    mins = COOLDOWN_MINUTES
    if DAILY_PIP_GOAL and is_gold() and DAILY_PIP_CATCHUP_COOLDOWN > 0:
        try:
            pips, _, _ = today_closed_pip_pnl()
        except Exception:
            pips = 0.0
        if pips < DAILY_PIP_TARGET_MIN:
            mins = min(mins, DAILY_PIP_CATCHUP_COOLDOWN)
    return mins


def apply_post_close_cooldown(state, outcome, result_usd):
    """Normal SL cooldown, or $ loss pause if losses piled up."""
    if note_trade_result_for_loss_usd(state, result_usd, outcome):
        return
    behind = False
    if DAILY_PIP_GOAL and is_gold() and DAILY_PIP_CATCHUP_WIN_COOLDOWN > 0:
        try:
            behind, _ = behind_daily_pip_floor()
        except Exception:
            behind = False
    if outcome in ("TP2", "TP3", "TP2_LOCK", "TP1_LOCK"):
        mins = 5
        if behind:
            mins = min(mins, DAILY_PIP_CATCHUP_WIN_COOLDOWN)
    elif outcome == "BE":
        # Scratch while hunting TP2 — don't sit out a full SL cool.
        mins = DAILY_PIP_CATCHUP_WIN_COOLDOWN if behind else min(5.0, COOLDOWN_MINUTES)
    else:
        mins = effective_sl_cooldown_minutes()
    state["cooldown_until"] = (
        pd.Timestamp.now(tz="UTC") + pd.Timedelta(minutes=mins)
    ).isoformat()
    state["streak_cooldown"] = False


def today_closed_pip_pnl():
    """UTC-day closed trade pips for the active symbol book."""
    sym_sql, sym_params = journal_symbol_clause()
    day0 = pd.Timestamp.now(tz="UTC").normalize()
    try:
        df = JOURNAL.fetch_df(
            f"SELECT result_pts, grade, outcome FROM trades "
            f"WHERE {sym_sql} AND outcome IS NOT NULL AND outcome <> 'open' "
            f"AND opened_at >= %s",
            sym_params + (day0.to_pydatetime(),),
        )
    except Exception:
        return 0.0, 0, {}
    if df is None or df.empty:
        return 0.0, 0, {}
    pips = float(_stats_pips(df).sum()) if "result_pts" in df.columns else 0.0
    by = {}
    if "grade" in df.columns:
        for g, part in df.groupby(df["grade"].fillna("?")):
            by[str(g)] = float(_stats_pips(part).sum())
    return pips, len(df), by


def _heat_today_sql():
    """Only today's UTC closes count as heat — stops multi-day lockouts.

    Kept on for restored v3 too: Dec 17 multi-day cold made SAFE always skip
    and only rare GUAR thaw fire, which fights the 300–500 daily goal.
    """
    return "AND opened_at >= date_trunc('day', now() AT TIME ZONE 'UTC') "


def grade_heat_map(side=None):
    """
    Rolling closed-trade heat per SAFE/GUARANTEED.
    If side is BUY/SELL, only that side's trades count — so BUY SAFE bleed
    does not block SELL SAFE (needed for the 300–500 pip daily goal).
    v5: scoped to the current UTC day only.
    """
    out = {
        "SAFE": {"n": 0, "pips": 0.0, "cold": False},
        "GUARANTEED": {"n": 0, "pips": 0.0, "cold": False},
    }
    if not ADAPTIVE_GRADE:
        return out
    sym_sql, sym_params = journal_symbol_clause()
    side = (side or "").upper() or None
    today = _heat_today_sql()
    try:
        if side in ("BUY", "SELL"):
            df = JOURNAL.fetch_df(
                f"SELECT grade, side, result_pts, opened_at FROM trades "
                f"WHERE {sym_sql} AND outcome IS NOT NULL AND outcome <> 'open' "
                f"AND grade IN ('SAFE','GUARANTEED') AND side=%s {today}"
                f"ORDER BY opened_at DESC LIMIT %s",
                sym_params + (side, max(ADAPTIVE_GRADE_LOOKBACK * 4, 24)),
            )
        else:
            df = JOURNAL.fetch_df(
                f"SELECT grade, result_pts, opened_at FROM trades "
                f"WHERE {sym_sql} AND outcome IS NOT NULL AND outcome <> 'open' "
                f"AND grade IN ('SAFE','GUARANTEED') {today}"
                f"ORDER BY opened_at DESC LIMIT %s",
                sym_params + (max(ADAPTIVE_GRADE_LOOKBACK * 4, 24),),
            )
    except Exception:
        return out
    if df is None or df.empty:
        return out
    # Today-only: mark cold sooner (2 trades) so a real bleed still pauses mid-day.
    # Today-only: 2 losing closes is enough to mark cold for the rest of the day.
    min_n = 2
    for grade in ("SAFE", "GUARANTEED"):
        part = df[df["grade"] == grade].head(ADAPTIVE_GRADE_LOOKBACK)
        if part.empty:
            continue
        pips = float(_stats_pips(part).sum())
        n = len(part)
        out[grade] = {
            "n": n,
            "pips": pips,
            "cold": n >= min_n and pips <= ADAPTIVE_GRADE_BLEED_PIPS,
        }
    return out


def _goal_keep_quality_ok(score=None, streak=None):
    """
    Hot-side keep / catch-up promote requires streak≥MIN.
    Score-only bypass (st2/sc3) just SL'd as false GUARANTEED — winners are streak 3+.
    """
    try:
        streak = int(streak) if streak is not None else 0
    except (TypeError, ValueError):
        streak = 0
    return streak >= GOLD_GOAL_KEEP_MIN_STREAK


def consecutive_sl_brake(side, grade):
    """
    True if the last N closed trades on this side+grade were all SL
    and the newest is within DAILY_PIP_CATCHUP_SL_PAUSE_MINUTES.
    Stops catch-up from re-firing into a losing streak; auto-clears with time.
    """
    n = DAILY_PIP_CATCHUP_SL_STREAK_PAUSE
    if n <= 0 or not side or not grade:
        return False, 0
    sym_sql, sym_params = journal_symbol_clause()
    today = _heat_today_sql()
    try:
        df = JOURNAL.fetch_df(
            f"SELECT outcome, opened_at FROM trades "
            f"WHERE {sym_sql} AND side=%s AND grade=%s "
            f"AND outcome IS NOT NULL AND outcome <> 'open' {today}"
            f"ORDER BY opened_at DESC LIMIT %s",
            sym_params + (side, grade, n),
        )
    except Exception:
        return False, 0
    if df is None or len(df) < n:
        return False, 0
    outs = [str(x).upper() for x in df["outcome"].tolist()]
    # BE is a failed catch-up runner — counts toward pause (was resetting the SL streak).
    if not all(o in ("SL", "BE") for o in outs):
        return False, 0
    try:
        newest = pd.Timestamp(df["opened_at"].iloc[0])
        if newest.tzinfo is None:
            newest = newest.tz_localize("UTC")
        age_m = (pd.Timestamp.now(tz="UTC") - newest).total_seconds() / 60.0
        if age_m > DAILY_PIP_CATCHUP_SL_PAUSE_MINUTES:
            return False, 0
    except Exception:
        pass
    return True, n


def catchup_allowed():
    """Catch-up overrides only while day is still non-negative (stop digging)."""
    if not DAILY_PIP_GOAL or not is_gold():
        return False
    try:
        pips, _, _ = today_closed_pip_pnl()
    except Exception:
        return False
    return pips >= DAILY_PIP_CATCHUP_ABORT_BELOW


def daily_loss_stop_hit():
    """Circuit breaker: day already lost too much — no new gold entries."""
    if not is_gold() or DAILY_PIP_LOSS_STOP >= 0:
        return False, 0.0
    try:
        pips, _, _ = today_closed_pip_pnl()
    except Exception:
        return False, 0.0
    return pips <= DAILY_PIP_LOSS_STOP, pips


def adapt_grade_choice_v4(grade, side=None):
    """
    v5 structure-first:
    - GUARANTEED (streak-3) always allowed — never sit the book out.
    - SAFE (streak 2/4) allowed unless THIS UTC day's SAFE is cold.
    - Prefer the hotter grade when one is clearly working today.
    """
    if not grade:
        return grade, None
    side_tag = f"{side} " if side else ""
    heat = grade_heat_map(side=side)
    g_h = heat.get("GUARANTEED") or {}
    s_h = heat.get("SAFE") or {}
    g_cold = bool(g_h.get("cold"))
    s_cold = bool(s_h.get("cold"))
    g_p = float(g_h.get("pips") or 0)
    s_p = float(s_h.get("pips") or 0)

    if grade == "GUARANTEED":
        # Primary always fires. If SAFE is hot today and GUAR is cold, still take
        # GUAR on streak-3 — structure edge; WR switch only gates SAFE.
        if g_cold and not s_cold and s_p > g_p + 20:
            return grade, (
                f"{side_tag}GUAR soft-cold ({g_p:+.0f}) but primary streak-3 kept · "
                f"SAFE hot ({s_p:+.0f})"
            )
        return grade, None

    if grade != "SAFE":
        return grade, None

    # SAFE cold today → wait for streak-3 primary.
    if s_cold:
        return None, (
            f"{side_tag}SAFE cold today ({s_p:+.0f}/{s_h.get('n') or 0}) — "
            f"lean streak-3 GUARANTEED"
        )
    # GUAR hot today → skip secondary, lean primary.
    if not g_cold and g_h.get("n", 0) >= 2 and g_p >= 50:
        return None, (
            f"{side_tag}SAFE off — GUAR hot today ({g_p:+.0f}) · lean streak-3"
        )
    return grade, f"{side_tag}SAFE secondary · structure"


def adapt_grade_choice(grade, score=None, side=None, streak=None):
    """
    Prefer the grade that is working today; if one is bleeding, switch/skip.
    Uses book-wide heat for cold/prefer (Dec 21 GUAR bled across BUY+SELL while
    per-side heat never marked it cold). Per-side still noted in the tag.
    Never keep a cold grade for the pip goal — that dug Dec 14–15 deeper.
    """
    if not grade or not ADAPTIVE_GRADE or not is_gold():
        return grade, None
    if GOLD_V4:
        return adapt_grade_choice_v4(grade, side=side)
    # Book-wide: a grade bleeding on both sides must pause even if this side's
    # slice is still mild (Dec 21 GUAR −71 across sides).
    heat = grade_heat_map(side=None)
    cold = {g for g, h in heat.items() if h.get("cold")}
    try:
        st_i = int(streak) if streak is not None else 0
    except (TypeError, ValueError):
        st_i = 0
    side_tag = f"{side} " if side else ""
    g_h = heat.get("GUARANTEED") or {}
    s_h = heat.get("SAFE") or {}
    g_p = float(g_h.get("pips") or 0)
    s_p = float(s_h.get("pips") or 0)
    other_grade = "SAFE" if grade == "GUARANTEED" else "GUARANTEED"
    this_h = heat.get(grade) or {}
    other_h = heat.get(other_grade) or {}
    this_p = float(this_h.get("pips") or 0)
    other_p = float(other_h.get("pips") or 0)
    # Prefer working grade: skip a grade that has actually lost today while the
    # other is paying (≥40). Unused (n=0, pips=0) is not red — treating it as
    # red skipped Dec 10 GUAR st3 +140/+69 after SAFE was +129 and blocked 300.
    if (
        (not cold or grade not in cold)
        and int(this_h.get("n") or 0) >= 1
        and this_p < 0
        and int(other_h.get("n") or 0) >= 1
        and other_p >= 40
        and not other_h.get("cold")
    ):
        return None, (
            f"{side_tag}{grade} red ({this_p:+.0f}) — lean {other_grade} "
            f"working today ({other_p:+.0f})"
        )
    # Prefer working grade while climbing to 300: if GUAR is paying today,
    # skip weak streak-2 SAFE (Dec 10 secondary SAFE gave back the lead).
    if (not cold or grade not in cold) and grade == "SAFE":
        if (
            st_i < GOLD_GOAL_KEEP_MIN_STREAK
            and not g_h.get("cold")
            and int(g_h.get("n") or 0) >= 1
            and g_p >= 40
            and g_p > s_p + 20
        ):
            return None, (
                f"{side_tag}SAFE st{st_i} off — GUAR working today "
                f"({g_p:+.0f}) · lean streak≥{GOLD_GOAL_KEEP_MIN_STREAK}"
            )
        return grade, None
    if not cold or grade not in cold:
        return grade, None
    other = "SAFE" if grade == "GUARANTEED" else "GUARANTEED"
    try:
        score = int(score) if score is not None else None
    except (TypeError, ValueError):
        score = None
    if other not in cold:
        if (
            grade == "GUARANTEED"
            and score is not None
            and score >= GOLD_SCORE_SAFE
            and st_i >= GOLD_SAFE_MIN_STREAK
        ):
            return "SAFE", (
                f"{side_tag}GUARANTEED cold ({heat['GUARANTEED']['pips']:+.0f} pips/"
                f"{heat['GUARANTEED']['n']}) → SAFE"
            )
        if (
            grade == "SAFE"
            and score is not None
            and score >= GOLD_SCORE_GUARANTEED
        ):
            return "GUARANTEED", (
                f"{side_tag}SAFE cold ({heat['SAFE']['pips']:+.0f} pips/"
                f"{heat['SAFE']['n']}) → GUARANTEED"
            )
        # SAFE bleeding → lean strong streak on GUARANTEED (the working path).
        # Do not require catchup_allowed(): red days still need the hot grade to
        # climb toward 300–500; score≥4 already covered above.
        if grade == "SAFE" and _goal_keep_quality_ok(score=score, streak=streak):
            return "GUARANTEED", (
                f"{side_tag}SAFE cold ({heat['SAFE']['pips']:+.0f}/"
                f"{heat['SAFE']['n']}) → GUARANTEED lean strong "
                f"(score{score:+d}/st{streak})"
            )
    else:
        # Both grades cold today — sit out. Today-only heat resets tomorrow;
        # thaw GUAR kept digging Dec 21 after both grades were red.
        return None, (
            f"{side_tag}both grades cold (SAFE {heat['SAFE']['pips']:+.0f}/"
            f"GUAR {heat['GUARANTEED']['pips']:+.0f}) — skip rest of day"
        )
    # Cold grade, can't switch — SKIP. No more "keep for pip goal" (made it worse).
    return None, (
        f"{side_tag}{grade} cold ({heat[grade]['pips']:+.0f} pips/"
        f"{heat[grade]['n']}) — skip"
    )


def side_heat_map():
    """Rolling closed-trade heat per BUY/SELL. v5: current UTC day only."""
    out = {
        "BUY": {"n": 0, "pips": 0.0, "cold": False},
        "SELL": {"n": 0, "pips": 0.0, "cold": False},
    }
    if not ADAPTIVE_SIDE:
        return out
    sym_sql, sym_params = journal_symbol_clause()
    today = _heat_today_sql()
    try:
        df = JOURNAL.fetch_df(
            f"SELECT side, result_pts, opened_at FROM trades "
            f"WHERE {sym_sql} AND outcome IS NOT NULL AND outcome <> 'open' "
            f"AND side IN ('BUY','SELL') {today}"
            f"ORDER BY opened_at DESC LIMIT %s",
            sym_params + (max(ADAPTIVE_SIDE_LOOKBACK * 3, 24),),
        )
    except Exception:
        return out
    if df is None or df.empty:
        return out
    min_n = 2
    for side in ("BUY", "SELL"):
        part = df[df["side"] == side].head(ADAPTIVE_SIDE_LOOKBACK)
        if part.empty:
            continue
        pips = float(_stats_pips(part).sum())
        n = len(part)
        out[side] = {
            "n": n,
            "pips": pips,
            "cold": n >= min_n and pips <= ADAPTIVE_SIDE_BLEED_PIPS,
        }
    return out


def adapt_side_choice(side):
    """
    Skip a cold side when the other is hot.
    If BOTH sides are cold today, sit out — allowing the less-cold loser
    dug Dec 21 after BUY and SELL were both ~−50. Heat is today-only.
    """
    if not side or not ADAPTIVE_SIDE or not is_gold():
        return True, None
    heat = side_heat_map()
    h = heat.get(side) or {}
    if not h.get("cold"):
        return True, None
    other = "SELL" if side == "BUY" else "BUY"
    o = heat.get(other) or {}
    if o.get("cold"):
        # Today-only heat: if BOTH sides bled, sit out. Allowing the less-cold
        # loser is what sent Dec 21's 11:05 SELL GUAR after BUY+SELL were ~−50.
        buy_p = float((heat.get("BUY") or {}).get("pips") or 0)
        sell_p = float((heat.get("SELL") or {}).get("pips") or 0)
        return False, (
            f"both sides cold — sit out "
            f"(BUY {buy_p:+.0f}/SELL {sell_p:+.0f})"
        )
    return False, (
        f"{side} cold ({h['pips']:+.0f} pips/{h['n']}) — lean on {other}"
    )


def daily_pip_lock_threshold():
    """Pip level that pauses new gold entries (MIN lock or hunt to MAX)."""
    if DAILY_PIP_LOCK_AT_MIN:
        return DAILY_PIP_TARGET_MIN
    return DAILY_PIP_TARGET_MAX


def daily_pip_goal_hit():
    """True when today's closed pips already locked the daily target."""
    if not DAILY_PIP_GOAL or not is_gold():
        return False
    pips, _, _ = today_closed_pip_pnl()
    return pips >= daily_pip_lock_threshold()


def daily_pip_goal_block(analysis):
    """
    Apply daily goal stop + adaptive grade/side to a gold analysis dict.
    Mutates analysis grade/reason; returns note string or None.
    """
    if not analysis or not is_gold():
        return None
    notes = []
    original_grade = analysis.get("grade")
    side = analysis.get("side")
    day_pips = None
    stopped, stop_pips = daily_loss_stop_hit()
    if stopped and analysis.get("grade"):
        analysis["grade"] = None
        analysis["skip_reason"] = (
            f"daily loss stop {stop_pips:+.0f} ≤ {DAILY_PIP_LOSS_STOP:.0f} — no new entries"
        )
        notes.append(analysis["skip_reason"])
        return "; ".join(notes)
    if DAILY_PIP_GOAL:
        day_pips, n, _ = today_closed_pip_pnl()
        lock_at = daily_pip_lock_threshold()
        if day_pips >= lock_at and analysis.get("grade"):
            analysis["grade"] = None
            analysis["skip_reason"] = (
                f"daily goal locked {day_pips:+.0f} pips "
                f"(target {DAILY_PIP_TARGET_MIN:.0f}–{DAILY_PIP_TARGET_MAX:.0f}"
                f"{' · lock@min' if DAILY_PIP_LOCK_AT_MIN else ''})"
            )
            notes.append(analysis["skip_reason"])
            return "; ".join(notes)
    if ADAPTIVE_SIDE and analysis.get("grade"):
        ok, note = adapt_side_choice(side)
        if note:
            notes.append(note)
        if not ok:
            analysis["grade"] = None
            analysis["skip_reason"] = note or "adaptive side skip"
            return "; ".join(notes)
    streak = analysis.get("streak")
    # Catch-up dig mode: streak≥3 + tight SL only when the day is already RED.
    # Bug (Dec 16): treating "below 300" at +0 as catch-up killed every streak-2
    # SAFE — secondary never fired and the day stayed silent.
    if (
        DAILY_PIP_CATCHUP_STRONG_ONLY
        and catchup_allowed()
        and analysis.get("grade")
        and side in ("BUY", "SELL")
    ):
        behind, pips_now = behind_daily_pip_floor()
        # Only tighten when the day is already RED — not merely "below 300" at +0
        # (that filter silenced streak-2 all morning under v4/v5).
        catchup_hole = behind and pips_now < 0
        if catchup_hole:
            sheat = side_heat_map()
            if not (sheat.get(side) or {}).get("cold"):
                if not _goal_keep_quality_ok(
                    score=analysis.get("gold_score"),
                    streak=streak,
                ):
                    analysis["grade"] = None
                    analysis["skip_reason"] = (
                        f"behind goal ({pips_now:+.0f}/{DAILY_PIP_TARGET_MIN:.0f}) · "
                        f"{side} hot — need streak≥{GOLD_GOAL_KEEP_MIN_STREAK} "
                        f"(have {streak})"
                    )
                    notes.append(analysis["skip_reason"])
                    return "; ".join(notes)
                try:
                    st_i = int(streak or 0)
                except (TypeError, ValueError):
                    st_i = 0
                if GOLD_CATCHUP_MAX_STREAK > 0 and st_i > GOLD_CATCHUP_MAX_STREAK:
                    analysis["grade"] = None
                    analysis["skip_reason"] = (
                        f"behind goal ({pips_now:+.0f}/{DAILY_PIP_TARGET_MIN:.0f}) · "
                        f"{side} hot but streak {st_i} > "
                        f"{GOLD_CATCHUP_MAX_STREAK} max (chop) — skip"
                    )
                    notes.append(analysis["skip_reason"])
                    return "; ".join(notes)
                sl_pts = analysis.get("sl_points")
                sl_cap = gold_max_sl_pips_gate()
                if sl_pts is not None and sl_cap > 0:
                    sl_pips = points_to_pips(float(sl_pts))
                    if sl_pips > sl_cap:
                        analysis["grade"] = None
                        analysis["skip_reason"] = (
                            f"behind goal ({pips_now:+.0f}/{DAILY_PIP_TARGET_MIN:.0f}) · "
                            f"{side} hot but SL {sl_pips:.0f}p > "
                            f"{sl_cap:.0f}p max — skip"
                        )
                        notes.append(analysis["skip_reason"])
                        return "; ".join(notes)
                g_now = analysis.get("grade")
                brake, n_sl = consecutive_sl_brake(side, g_now)
                if brake:
                    analysis["grade"] = None
                    analysis["skip_reason"] = (
                        f"behind goal ({pips_now:+.0f}/{DAILY_PIP_TARGET_MIN:.0f}) · "
                        f"{side} {g_now} last {n_sl} were SL — pause"
                    )
                    notes.append(analysis["skip_reason"])
                    return "; ".join(notes)
    # Always-on side+grade SL brake (not only green-day catch-up). Dec 18/21
    # SELL GUAR kept firing after two SL/BE on that combo; replay +31.8 vs −79.
    if analysis.get("grade") and side in ("BUY", "SELL"):
        brake, n_sl = consecutive_sl_brake(side, analysis.get("grade"))
        if brake:
            g_pause = analysis.get("grade")
            analysis["grade"] = None
            analysis["skip_reason"] = (
                f"{side} {g_pause} last {n_sl} closes were SL/BE — pause that combo"
            )
            notes.append(analysis["skip_reason"])
            return "; ".join(notes)
    if ADAPTIVE_GRADE and analysis.get("grade"):
        new_g, note = adapt_grade_choice(
            analysis.get("grade"),
            analysis.get("gold_score"),
            side=side,
            streak=streak,
        )
        if note:
            notes.append(note)
        if new_g != analysis.get("grade"):
            analysis["grade"] = new_g
            if new_g is None:
                analysis["skip_reason"] = note or "adaptive grade skip"
    # No "restore cold grade for pip goal" — that override dug Dec 14–15 deeper.
    # Thaw (both-cold → strong native GUAR) lives in adapt_grade_choice only.
    # Thaw / any post-cold GUAR still needs tight SL.
    if analysis.get("grade") == "GUARANTEED" and side in ("BUY", "SELL"):
        heat = grade_heat_map(side=side)
        if (heat.get("SAFE") or {}).get("cold") and (heat.get("GUARANTEED") or {}).get(
            "cold"
        ):
            sl_pts = analysis.get("sl_points")
            sl_cap = gold_max_sl_pips_gate()
            if sl_pts is not None and sl_cap > 0:
                sl_pips = points_to_pips(float(sl_pts))
                if sl_pips > sl_cap:
                    analysis["grade"] = None
                    analysis["skip_reason"] = (
                        f"thaw blocked — SL {sl_pips:.0f}p > "
                        f"{sl_cap:.0f}p max"
                    )
                    notes.append(analysis["skip_reason"])
    joined = "; ".join(notes) if notes else None
    if joined:
        analysis["adapt_note"] = joined
    return joined


def cancel_active_trade(state, reason, outcome="CANCELLED", notify_channel=False, channel_reason=None):
    """Stop monitoring an open signal (symbol/TF switch / reverse). Tell Telegram + journal."""
    sig = state.get("active")
    if not sig or sig.get("status") == "closed":
        state["active"] = None
        return None
    sym = (sig.get("symbol") or SYMBOL).upper()
    try:
        if sym == SYMBOL:
            bid, ask = latest_price()
            mark = (bid if sig["side"] == "BUY" else ask) or float(sig["entry"])
        else:
            mark = float(get_candles(1, 5, symbol=sym)["close"].iloc[-1])
    except Exception:
        mark = float(sig["entry"])
    gained = pnl_usd(sig["entry"], mark, sig["side"], lot_of(sig), sym)
    pips = pips_between(sig["side"], sig["entry"], mark, sym)
    owner_msg = (
        f"Stopped watching {sig['side']} {pretty_symbol(sym)} ({reason})\n"
        f"Entry {fmt(sig['entry'])} → now {fmt(mark)}\n"
        f"{pips:+.0f} pips · {money(gained)}\n"
        f"No more TP/SL alerts for that signal."
    )
    send(owner_msg)
    if notify_channel and CHANNEL_ID:
        ch_reason = channel_reason or reason
        send_to(
            CHANNEL_ID,
            (
                f"🔰 <b>{BRAND_NAME}</b>\n\n"
                f"⚠️ Close the open <b>{sig['side']}</b> {pretty_symbol(sym)}\n"
                f"Replaced — {ch_reason}\n"
                f"{pips:+.0f} pips at replace ·\n"
                f"━━━━━━━━━━━━━━━━\n"
                f"<b>{BRAND_NAME}</b>"
            ),
            parse_mode="HTML",
        )
    if sig.get("mt5_ticket"):
        closed_at = autotrade.close_position(
            mt5, symbol=sym, ticket=sig.get("mt5_ticket"), reason=outcome or reason
        )
        if closed_at.get("ok") and closed_at.get("price"):
            mark = float(closed_at["price"])
            if closed_at.get("pnl") is not None:
                gained = float(closed_at["pnl"])
            else:
                gained = pnl_usd(sig["entry"], mark, sig["side"], lot_of(sig), sym)
            pips = pips_between(sig["side"], sig["entry"], mark, sym)
        elif not closed_at.get("ok") and not closed_at.get("skipped"):
            send(f"Auto-close failed: {closed_at.get('error')}")
    snap = excursion_snapshot(sig, mark)
    JOURNAL.trade_event(sig.get("id"), outcome, mark, sl=sig.get("sl"), extras={**snap, "note": reason})
    JOURNAL.close_trade(
        sig.get("id"),
        outcome,
        points_between(sig["side"], sig["entry"], mark),
        gained,
        extras=snap,
    )
    autotrade.record_realized_pnl(gained, source=outcome or reason)
    # Reverse = normal post-close cool-down rules. Plain cancel only feeds the $ streak.
    if outcome == "REVERSED":
        apply_post_close_cooldown(state, outcome, gained)
    else:
        note_trade_result_for_loss_usd(state, gained, outcome)
    closed = dict(sig)
    state["active"] = None
    log.info("Cancelled active %s %s (%s)", sig["side"], sym, reason)
    return closed


def should_reverse(active, analysis):
    """
    Flip only for a clearly stronger OPPOSITE setup.
    Same-direction adds are never stacked. No flip after TP2.
    Gold v3: only reverse when effective score ≥ GOLD_REVERSE_MIN_SCORE
    (base score + reverse streak bonus).
    """
    if not ALLOW_REVERSE or not active or not analysis or not analysis.get("grade"):
        return False
    if analysis["side"] == active.get("side"):
        return False
    if active.get("tp2_hit"):
        return False
    if is_gold() and GOLD_SCORE_GRADING:
        base = analysis.get("gold_score")
        if base is None:
            return False
        st = int(analysis.get("streak") or 0)
        effective = int(base) + (1 if st >= 2 else 0)
        if effective < GOLD_REVERSE_MIN_SCORE:
            return False
    new_g = GRADE_RANK.get(analysis["grade"], 0)
    old_g = GRADE_RANK.get(active.get("grade"), 0)
    new_agree = float(analysis.get("agree") or 0)
    old_agree = float(active.get("agree") or 0)
    if new_g > old_g:
        return True
    if new_g == old_g and new_agree >= old_agree + REVERSE_MIN_AGREE_EDGE:
        return True
    if (
        is_gold()
        and not GOLD_SCORE_GRADING
        and analysis.get("gold_band") == "core"
        and active.get("gold_band") != "core"
    ):
        return True
    return False


def switch_timeframe(state, tf_min):
    """Telegram /m1 or /m5 — keep the symbol, change the chart."""
    tf_min = int(tf_min)
    if tf_min == SIGNAL_TF_MIN:
        send(
            f"Already on M{SIGNAL_TF_MIN} ({SYMBOL}).\n"
            f"Kronos next {PRED_LEN * SIGNAL_TF_MIN} min ({PRED_LEN} candles).\n\n"
            f"{choice_menu()}"
        )
        return
    old = SIGNAL_TF_MIN
    if state.get("active"):
        cancel_active_trade(state, f"switched chart M{old}→M{tf_min}")
    apply_timeframe(tf_min, state)
    save_state(state)
    send(
        f"Chart M{old} → M{SIGNAL_TF_MIN} on {SYMBOL}\n"
        f"Kronos next {PRED_LEN} × M{SIGNAL_TF_MIN} = {PRED_LEN * SIGNAL_TF_MIN} min\n"
        f"Scanning the next closed M{SIGNAL_TF_MIN} candle."
    )


# --------------------------------------------------------------------- data
def _mt5_init_kwargs():
    """Build mt5.initialize kwargs from env (path + optional XM/Exness login)."""
    kwargs = {}
    if MT5_PATH:
        kwargs["path"] = MT5_PATH
    if MT5_LOGIN and MT5_PASSWORD and MT5_SERVER:
        try:
            kwargs["login"] = int(MT5_LOGIN)
        except ValueError:
            log.error("MT5_LOGIN must be the numeric account number.")
            return None
        kwargs["password"] = MT5_PASSWORD
        kwargs["server"] = MT5_SERVER
    return kwargs


def _resolve_mt5_symbol(wanted):
    """
    Pick the broker's exact Market Watch name.
    Tries the configured name, then common XM/Exness aliases (GOLD ↔ XAUUSD).
    """
    wanted = (wanted or "").strip()
    if not wanted:
        return None
    candidates = [wanted]
    upper = wanted.upper()
    if upper in ("XAUUSD", "XAUUSDM", "GOLD", "GOLDM"):
        for alt in ("GOLD", "XAUUSD", "XAUUSDm", "GOLDm", "GOLD.", "XAUUSD."):
            if alt not in candidates:
                candidates.append(alt)
    elif "BTC" in upper:
        for alt in ("BTCUSD", "BTCUSDm", "Bitcoin", "BTCUSD."):
            if alt not in candidates:
                candidates.append(alt)
    elif "ETH" in upper:
        for alt in ("ETHUSD", "ETHUSDm", "Ethereum", "ETHUSD."):
            if alt not in candidates:
                candidates.append(alt)

    for name in candidates:
        if mt5.symbol_select(name, True):
            info = mt5.symbol_info(name)
            if info is not None:
                return name, info
    # Last resort: scan Market Watch for a close match.
    all_syms = mt5.symbols_get()
    if all_syms:
        needle = upper.replace(".", "").replace("M", "")
        for s in all_syms:
            n = (s.name or "").upper()
            if needle in n or n in needle or (
                ("GOLD" in needle or "XAU" in needle) and ("GOLD" in n or "XAU" in n)
            ):
                if mt5.symbol_select(s.name, True):
                    info = mt5.symbol_info(s.name)
                    if info is not None:
                        return s.name, info
    return None


def _sync_contract_from_mt5(info):
    """Use broker contract size for $ P/L when available (XM GOLD = 100)."""
    global GOLD_USD_PER_PRICE_PER_LOT, USD_PER_PRICE_PER_LOT, LOT_MIN
    if not MT5_SYNC_CONTRACT or info is None:
        return
    try:
        contract = float(getattr(info, "trade_contract_size", 0) or 0)
    except (TypeError, ValueError):
        contract = 0.0
    if contract <= 0:
        return
    if is_gold(info.name):
        if abs(GOLD_USD_PER_PRICE_PER_LOT - contract) > 1e-9:
            log.info(
                "MT5 gold contract %.4g → GOLD_USD_PER_PRICE_PER_LOT (was %.4g)",
                contract,
                GOLD_USD_PER_PRICE_PER_LOT,
            )
        GOLD_USD_PER_PRICE_PER_LOT = contract
    else:
        if abs(USD_PER_PRICE_PER_LOT - contract) > 1e-9:
            log.info(
                "MT5 %s contract %.4g → USD_PER_PRICE_PER_LOT (was %.4g)",
                info.name,
                contract,
                USD_PER_PRICE_PER_LOT,
            )
        USD_PER_PRICE_PER_LOT = contract
    try:
        vol_min = float(getattr(info, "volume_min", 0) or 0)
        if vol_min > 0:
            LOT_MIN = max(LOT_MIN, vol_min)
    except (TypeError, ValueError):
        pass


def ensure_mt5(force_symbol=False):
    """Connect to MetaTrader (XM/Exness/…) and bind the active SYMBOL's point size."""
    global HAVE_MT5, POINT, DIGITS, _mt5_warned, _bound_symbol, SYMBOL
    if mt5 is None:
        return False
    if HAVE_MT5 and _bound_symbol == SYMBOL and not force_symbol:
        return True
    if not HAVE_MT5:
        kwargs = _mt5_init_kwargs()
        if kwargs is None:
            return False
        if not mt5.initialize(**kwargs):
            if not _mt5_warned:
                hint = ""
                if MT5_LOGIN or MT5_SERVER:
                    hint = " Check MT5_LOGIN / MT5_PASSWORD / MT5_SERVER (XM uses a space, e.g. XMGlobal-MT5 6)."
                log.warning(
                    "MT5 is not open/logged in (%s). Prices will come from Yahoo.%s",
                    mt5.last_error(),
                    hint,
                )
                _mt5_warned = True
            return False
        HAVE_MT5 = True
        acc = mt5.account_info()
        if acc:
            log.info(
                "MT5 logged in · login=%s server=%s company=%s broker_profile=%s",
                acc.login,
                acc.server,
                getattr(acc, "company", "?"),
                BROKER,
            )
    resolved = _resolve_mt5_symbol(SYMBOL)
    if not resolved:
        log.error(
            "Symbol %s was not found on this MT5 account. "
            "For XM gold use SYMBOL_GOLD=GOLD (or BROKER=xm).",
            SYMBOL,
        )
        return False
    name, info = resolved
    if name != SYMBOL:
        log.info("MT5 symbol remap %s → %s", SYMBOL, name)
        SYMBOL = name
    POINT = float(info.point)
    DIGITS = int(info.digits)
    _sync_contract_from_mt5(info)
    _bound_symbol = SYMBOL
    log.info(
        "MT5 ready [%s]. %s point=%s digits=%s contract=%s",
        BROKER,
        SYMBOL,
        POINT,
        DIGITS,
        getattr(info, "trade_contract_size", "?"),
    )
    return True


def _normalize_ohlcv(raw):
    raw = raw.copy()
    raw.columns = [c[0] if isinstance(c, tuple) else c for c in raw.columns]
    raw = raw.rename(columns=str.lower).reset_index()
    raw = raw.rename(columns={raw.columns[0]: "time"})
    raw["time"] = pd.to_datetime(raw["time"], utc=True)
    if "volume" not in raw.columns:
        raw["volume"] = 0.0
    cols = ["time", "open", "high", "low", "close", "volume"]
    return raw[cols].dropna().reset_index(drop=True)


def _yahoo_download(ticker, tf_min, retries=3, min_rows=None):
    """Yahoo flakes a lot. Retry, prefer longer history, keep the best non-empty pull."""
    import yfinance as yf

    need = int(min_rows or (LOOKBACK + 5))
    attempts = []
    if tf_min <= 1:
        # 1d first used to "succeed" with ~280 bars and never try 5d/7d — lookback then crashed.
        attempts.extend([
            (f"{tf_min}m", "7d"),
            (f"{tf_min}m", "5d"),
            (f"{tf_min}m", "1d"),
        ])
    elif tf_min <= 5:
        attempts.extend([
            (f"{tf_min}m", "60d"),
            (f"{tf_min}m", "7d"),
            (f"{tf_min}m", "5d"),
            ("15m", "60d"),
        ])
    else:
        attempts.extend([(f"{tf_min}m", "60d"), (f"{tf_min}m", "730d")])

    last_err = None
    best = None
    for interval, period in attempts:
        for attempt in range(retries):
            try:
                raw = yf.download(
                    ticker,
                    interval=interval,
                    period=period,
                    progress=False,
                    auto_adjust=True,
                    threads=False,
                )
                if raw is None or raw.empty:
                    last_err = f"empty ({interval}/{period})"
                    time.sleep(0.8 * (attempt + 1))
                    continue
                df = _normalize_ohlcv(raw)
                if interval != f"{tf_min}m":
                    log.warning(
                        "Yahoo %s: using %s/%s fallback (wanted %sm)",
                        ticker, interval, period, tf_min,
                    )
                if best is None or len(df) > len(best):
                    best = df
                if len(df) >= need:
                    return df
                last_err = f"short ({interval}/{period} → {len(df)} bars, need {need})"
                break  # try a longer period, not the same short one again
            except Exception as exc:
                last_err = str(exc)
                time.sleep(0.8 * (attempt + 1))
    if best is not None and len(best) >= MIN_LOOKBACK:
        log.warning(
            "Yahoo %s: only %s bars (wanted %s). Using what we have.",
            ticker, len(best), need,
        )
        return best
    raise RuntimeError(f"Yahoo failed for {ticker} after retries: {last_err}")


def fetch_gold_spot():
    """Live spot XAUUSD-ish quote (closer to Exness than Yahoo GC=F futures)."""
    now = time.time()
    if (
        _gold_spot_cache["price"] is not None
        and now - _gold_spot_cache["ts"] < GOLD_BASIS_CACHE_SECONDS
    ):
        return float(_gold_spot_cache["price"])
    response = requests.get(GOLD_SPOT_URL, timeout=10)
    response.raise_for_status()
    data = response.json()
    price = data.get("price") or data.get("ask") or data.get("bid")
    if price is None and isinstance(data, list) and data:
        price = data[0].get("price")
    if price is None:
        raise RuntimeError(f"Gold spot feed missing price: {data}")
    price = float(price)
    _gold_spot_cache["price"] = price
    _gold_spot_cache["ts"] = now
    return price


def align_gold_candles_to_spot(df):
    """
    Shift Yahoo GC=F OHLC by (spot − last futures close) so levels match Exness-ish spot.
    Shape/volatility for Kronos stays the same; only the absolute level moves.
    """
    if df is None or df.empty:
        return df
    try:
        spot = fetch_gold_spot()
    except Exception as exc:
        log.warning("Gold spot feed failed (%s) — using raw GC=F", exc)
        return df
    futures_last = float(df["close"].iloc[-1])
    basis = spot - futures_last
    if abs(basis) < 0.05:
        return df
    out = df.copy()
    for col in ("open", "high", "low", "close"):
        out[col] = out[col].astype(float) + basis
    log.info(
        "Gold basis adjust: GC=F %.2f → spot %.2f (shift %+.2f)",
        futures_last, spot, basis,
    )
    return out


def fetch_biquote_gold_candles(tf_min, n=200):
    """
    Live XAUUSD OHLC for Railway/Yahoo-fallback mode.
    Yahoo GC=F can halt on holidays while spot gold is still open.
    Bars arrive newest-first; return chronological UTC candles.
    """
    interval = "1m" if int(tf_min) <= 1 else "5m"
    limit = max(int(n), MIN_LOOKBACK)
    url = f"https://biquote.io/api/XAUUSD/ohlc?interval={interval}&limit={limit}"
    last_err = None
    bars = []
    for attempt in range(3):
        try:
            response = requests.get(url, timeout=20)
            response.raise_for_status()
            bars = (response.json() or {}).get("bars") or []
            if bars:
                break
            last_err = "biquote XAUUSD returned no bars"
        except Exception as exc:
            last_err = exc
        time.sleep(0.6 * (attempt + 1))
    if not bars:
        raise RuntimeError(f"biquote XAUUSD failed: {last_err}")
    rows = []
    for bar in bars:
        rows.append(
            {
                "time": pd.Timestamp(bar["openTime"]),
                "open": float(bar["open"]),
                "high": float(bar["high"]),
                "low": float(bar["low"]),
                "close": float(bar["close"]),
                "volume": float(bar.get("tickVolume") or bar.get("volume") or 0.0),
            }
        )
    df = pd.DataFrame(rows)
    df["time"] = pd.to_datetime(df["time"], utc=True)
    df = df.dropna().sort_values("time").drop_duplicates("time").reset_index(drop=True)
    if df.empty:
        raise RuntimeError("biquote XAUUSD bars were empty after normalize")
    return df


def splice_gold_live_with_yahoo(live_df, tf_min, n):
    """
    Biquote M5 history is ~1 day, short of Kronos LOOKBACK 400.
    Keep live XAUUSD bars and prepend older Yahoo GC=F, shifted onto the
    overlapping live close so Kronos still sees a full window.
    """
    if live_df is None or live_df.empty:
        return live_df
    live = live_df.copy()
    live["time"] = pd.to_datetime(live["time"], utc=True)
    try:
        ydf = _yahoo_download(
            yahoo_ticker("XAUUSD"), tf_min, min_rows=max(int(n), LOOKBACK + 5)
        )
    except Exception as exc:
        log.warning("Gold Yahoo history splice failed (%s) — using live XAUUSD only", exc)
        return live.tail(n).reset_index(drop=True)
    ydf = ydf.copy()
    ydf["time"] = pd.to_datetime(ydf["time"], utc=True)
    overlap = ydf.merge(live[["time", "close"]], on="time", suffixes=("", "_live"))
    if not overlap.empty:
        # Align at the join bar so Kronos does not see a futures/spot gap.
        at_join = overlap[overlap["time"] == live["time"].iloc[0]]
        row = at_join.iloc[-1] if not at_join.empty else overlap.iloc[0]
        basis = float(row["close_live"]) - float(row["close"])
        if abs(basis) >= 0.05:
            for col in ("open", "high", "low", "close"):
                ydf[col] = ydf[col].astype(float) + basis
            log.info("Gold history splice basis %+.2f at join", basis)
    else:
        ydf = align_gold_candles_to_spot(ydf)
    older = ydf[ydf["time"] < live["time"].iloc[0]]
    out = pd.concat([older, live], ignore_index=True)
    out = out.dropna().sort_values("time").drop_duplicates("time", keep="last")
    return out.tail(n).reset_index(drop=True)


def get_candles(tf_min, n=200, symbol=None):
    """Candles with time (UTC), open, high, low, close, volume."""
    sym = symbol or SYMBOL
    cache_key = f"{sym}:{tf_min}"
    if HAVE_MT5:
        tf = {1: mt5.TIMEFRAME_M1, 5: mt5.TIMEFRAME_M5, 15: mt5.TIMEFRAME_M15}[tf_min]
        if not mt5.symbol_select(sym, True):
            raise RuntimeError(f"Cannot select {sym} in MT5")
        rates = mt5.copy_rates_from_pos(sym, tf, 0, n)
        if rates is None or len(rates) == 0:
            raise RuntimeError(f"MT5 returned no candles for {sym}")
        df = pd.DataFrame(rates)
        df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)
        df["volume"] = df["tick_volume"] if "tick_volume" in df.columns else 0.0
        df = df[["time", "open", "high", "low", "close", "volume"]].dropna().tail(n).reset_index(drop=True)
    else:
        df = None
        yahoo_err = None
        if is_gold(sym):
            try:
                df = fetch_biquote_gold_candles(tf_min, n=max(n, MIN_LOOKBACK))
                age = _candle_age_seconds(df)
                if age > 20 * 60:
                    raise RuntimeError(f"biquote XAUUSD stale — last candle {int(age // 60)} min ago")
                if int(n) >= MIN_LOOKBACK:
                    df = splice_gold_live_with_yahoo(df, tf_min, n)
                else:
                    df = df.tail(n).reset_index(drop=True)
            except Exception as exc:
                yahoo_err = exc
                log.warning("Gold biquote candles failed (%s) — falling back to Yahoo GC=F", exc)
                df = None
        if df is None:
            ticker = yahoo_ticker(sym)
            df = _yahoo_download(ticker, tf_min, min_rows=max(n, LOOKBACK + 5)).tail(n).reset_index(drop=True)
            if is_gold(sym):
                df = align_gold_candles_to_spot(df)
                if yahoo_err is not None:
                    log.warning("Gold using Yahoo GC=F after biquote miss (%s)", yahoo_err)
    _candle_cache[cache_key] = df
    return df


def latest_price():
    """(bid, ask). Without MT5: gold uses spot API; crypto uses Yahoo last close."""
    if HAVE_MT5:
        tick = mt5.symbol_info_tick(SYMBOL)
        if tick is None:
            raise RuntimeError(f"No tick for {SYMBOL}")
        return float(tick.bid), float(tick.ask)
    if is_gold():
        try:
            spot = fetch_gold_spot()
            return spot, spot
        except Exception as exc:
            log.warning("Gold spot unavailable (%s) — falling back to candles", exc)
    price = float(get_candles(1, 5)["close"].iloc[-1])
    return price, price


def _candle_age_seconds(candles):
    now = pd.Timestamp.now(tz="UTC")
    last = pd.Timestamp(candles["time"].iloc[-1])
    if last.tzinfo is None:
        last = last.tz_localize("UTC")
    return (now - last).total_seconds()


def market_status_for(symbol):
    """
    Return (state, detail) where state is "open", "closed", or "unknown".
    "unknown" = feed glitch. Never treat that as a real market close.
    """
    now = pd.Timestamp.now(tz="UTC")
    if HAVE_MT5:
        if not mt5.symbol_select(symbol, True):
            return "unknown", f"{symbol} not in Market Watch yet"
        info = mt5.symbol_info(symbol)
        if info is None:
            return "unknown", f"{symbol} not found in MetaTrader"
        if getattr(info, "trade_mode", None) == 0:
            return "closed", f"{symbol} trading disabled"
        tick = mt5.symbol_info_tick(symbol)
        if tick is None or not tick.time:
            return "unknown", f"No live tick for {symbol} (retrying)"
        age = (now - pd.Timestamp(tick.time, unit="s", tz="UTC")).total_seconds()
        stale = STALE_TICK_SECONDS * (3 if is_crypto(symbol) else 1)
        if age > stale:
            return "closed", f"{symbol} closed — last tick {int(age // 60)} min ago"
        return "open", f"{symbol} open — last tick {int(age)}s ago (bid {tick.bid})"

    candles = None
    err = None
    for tf in (1, 5):
        try:
            candles = get_candles(tf, 10, symbol=symbol)
            break
        except RuntimeError as exc:
            err = exc
            cached = _candle_cache.get(f"{symbol}:{tf}")
            if cached is not None and len(cached):
                candles = cached
                log.warning("%s Yahoo glitch (%s) — using cached %sm candles", symbol, exc, tf)
                break

    if candles is None or candles.empty:
        if is_crypto(symbol):
            return "unknown", (
                f"{symbol} feed glitch — Yahoo failed ({err}). "
                "Crypto is usually open 24/7; not marking closed."
            )
        return "closed", f"{symbol} closed — {err}"

    age = _candle_age_seconds(candles)
    if is_crypto(symbol):
        if age > 6 * 3600:
            return "closed", f"{symbol} looks dead — last Yahoo candle {int(age // 60)} min ago"
        if age > 90 * 60:
            return "unknown", f"{symbol} Yahoo lag {int(age // 60)} min — not marking closed"
        return "open", f"{symbol} open on Yahoo (last candle {int(age)}s ago)"

    if age > 20 * 60:
        # Spot gold can stay open after COMEX/Yahoo GC=F halts (Christmas Eve).
        if is_gold(symbol):
            try:
                spot = fetch_gold_spot()
                return "open", (
                    f"{symbol} open on spot {spot:.2f} — candle feed stale "
                    f"{int(age // 60)} min"
                )
            except Exception as spot_exc:
                return "closed", (
                    f"{symbol} closed — last candle {int(age // 60)} min ago "
                    f"and spot feed failed ({spot_exc})"
                )
        return "closed", f"{symbol} closed — last Yahoo candle {int(age // 60)} min ago"
    feed = "XAUUSD" if is_gold(symbol) else "Yahoo"
    return "open", f"{symbol} looks open on {feed} (last candle {int(age)}s ago)"


def market_status():
    return market_status_for(SYMBOL)


def open_alternatives():
    """Which preset symbols look open right now (excluding the active one)."""
    seen = []
    open_list = []
    for key in ("gold", "btc", "eth"):
        sym = SYMBOL_PRESETS[key]
        if sym in seen:
            continue
        seen.append(sym)
        if sym == SYMBOL:
            continue
        state, detail = market_status_for(sym)
        if state == "open":
            open_list.append((key, sym, detail))
    return open_list


def closed_message(detail):
    alts = open_alternatives()
    lines = [
        f"Market closed for {SYMBOL}",
        detail,
        "No new BUY/SELL on this symbol until it opens again.",
    ]
    if alts:
        lines.append("")
        lines.append("Still open right now — pick one:")
        for key, sym, alt_detail in alts:
            lines.append(f"/{key}  →  {sym}  ({alt_detail})")
    else:
        lines.append("")
        lines.append(choice_menu())
    return "\n".join(lines)


def sync_market_status(state):
    """
    Telegram once when the market truly closes or reopens.
    Returns True when signals should run.
    Feed glitches ("unknown") keep the previous open/closed state.
    """
    status, detail = market_status()
    was_open = state.get("market_open")
    log.info("market %s: %s | %s", SYMBOL, status.upper(), detail)

    if status == "unknown":
        # Keep trading if we already believed it was open; otherwise wait.
        if was_open:
            return True
        return False

    open_now = status == "open"

    if was_open is None:
        if open_now:
            send(f"Market open\n{detail}")
        else:
            send(closed_message(detail))
        state["market_open"] = open_now
        save_state(state)
        return open_now

    if open_now and not was_open:
        send(f"Market open again\n{detail}")
        state["market_open"] = True
        save_state(state)
        return True

    if (not open_now) and was_open:
        send(closed_message(detail))
        state["market_open"] = False
        save_state(state)
        return False

    return open_now


def switch_symbol(state, alias):
    """Change the active symbol from a Telegram command. Clears any open signal."""
    global SYMBOL, POINT, DIGITS
    key = alias.strip().lower().lstrip("/")
    if key not in SYMBOL_PRESETS:
        send(f"Unknown symbol. Use /gold, /btc, or /eth.\n\n{choice_menu()}")
        return
    new_sym = SYMBOL_PRESETS[key].upper()
    default_tf = DEFAULT_TF.get(key, 5)
    if new_sym == SYMBOL and SIGNAL_TF_MIN == default_tf:
        status, detail = market_status()
        send(
            f"Already on {SYMBOL} M{SIGNAL_TF_MIN}\n"
            f"{status.upper()} — {detail}\n\n{choice_menu()}"
        )
        return

    old = SYMBOL
    old_tf = SIGNAL_TF_MIN
    if state.get("active"):
        cancel_active_trade(state, f"switched {old}→{new_sym}")
    SYMBOL = new_sym
    apply_timeframe(default_tf, state)
    state["market_open"] = None
    state["symbol"] = SYMBOL
    save_state(state)

    ok = ensure_mt5(force_symbol=True)
    if not ok:
        POINT = default_point_for(SYMBOL)
        DIGITS = 2
    source = (
        f"MT5/{BROKER} ({SYMBOL})"
        if ok
        else f"Yahoo {yahoo_ticker()} (not {BROKER.upper()} live prices)"
    )
    status, detail = market_status()
    if status == "open":
        hint = "Ready."
    elif status == "unknown":
        hint = "Feed is flaky — retrying, not marking closed."
    else:
        hint = "This market is closed — pick another with /btc /eth /gold."
    tf_note = f"M{old_tf} → M{SIGNAL_TF_MIN}" if old_tf != SIGNAL_TF_MIN else f"M{SIGNAL_TF_MIN}"
    send(
        f"Switched {old} → {SYMBOL} ({tf_note})\n"
        f"Data: {source}\n"
        f"Chart: M{SIGNAL_TF_MIN} · Kronos next {PRED_LEN * SIGNAL_TF_MIN} min\n"
        f"1 pip = {pip_size():.2f} (10 pips ≈ $1 @ 0.01 lot on gold)\n"
        f"{status.upper()} — {detail}\n\n"
        f"Auto entries continue on {SYMBOL}. Change chart with /m1 or /m5. {hint}"
    )


# --------------------------------------------------------------- kronos judge
def load_kronos():
    global PREDICTOR
    if not os.path.isdir(KRONOS_REPO):
        sys.exit(
            f"Kronos code not found at {KRONOS_REPO}. "
            "Clone https://github.com/shiyu-coder/Kronos into that folder."
        )
    if KRONOS_REPO not in sys.path:
        sys.path.insert(0, KRONOS_REPO)
    from model import Kronos, KronosPredictor, KronosTokenizer

    if KRONOS_SIZE == "small":
        tokenizer_id = "NeoQuasar/Kronos-Tokenizer-base"
        model_id = "NeoQuasar/Kronos-small"
        max_context = 512
    else:
        tokenizer_id = "NeoQuasar/Kronos-Tokenizer-2k"
        model_id = "NeoQuasar/Kronos-mini"
        max_context = 2048

    log.info("Loading %s (first run downloads the weights)...", model_id)
    tokenizer = KronosTokenizer.from_pretrained(tokenizer_id)
    model = Kronos.from_pretrained(model_id)
    PREDICTOR = KronosPredictor(model, tokenizer, device="cpu", max_context=max_context)
    log.info("Kronos ready on %s", PREDICTOR.device)


def _window_inputs(closed):
    x_df = closed[["open", "high", "low", "close", "volume"]].reset_index(drop=True)
    x_timestamp = pd.Series(pd.to_datetime(closed["time"], utc=True)).reset_index(drop=True)
    last_time = x_timestamp.iloc[-1]
    y_timestamp = pd.Series(
        [last_time + pd.Timedelta(minutes=SIGNAL_TF_MIN * (i + 1)) for i in range(PRED_LEN)]
    )
    return x_df, x_timestamp, y_timestamp


def forecast(df):
    """Forecast from the latest closed candles (the last row of df is still forming)."""
    closed = df.iloc[:-1].tail(LOOKBACK).reset_index(drop=True)
    if len(closed) < MIN_LOOKBACK:
        raise RuntimeError(
            f"Need at least {MIN_LOOKBACK} closed candles for Kronos, have {len(closed)} "
            f"(Yahoo M1 history is short — try /m5 or wait for more bars)"
        )
    if len(closed) < LOOKBACK:
        log.warning("Lookback short: using %s closed candles (wanted %s)", len(closed), LOOKBACK)
    x_df, x_timestamp, y_timestamp = _window_inputs(closed)
    pred = PREDICTOR.predict(
        df=x_df,
        x_timestamp=x_timestamp,
        y_timestamp=y_timestamp,
        pred_len=PRED_LEN,
        T=1.0,
        top_p=0.9,
        sample_count=SAMPLE_COUNT,
        verbose=False,
    )
    return float(closed["close"].iloc[-1]), pred, x_timestamp.iloc[-1], closed.iloc[-1]


def forecast_guarded(df):
    """
    Run Kronos with a timeout so a slow Railway forecast cannot freeze TP/SL watch.
    A timed-out worker is left to finish; the next scan waits until it is idle.
    """
    global _FORECAST_BUSY
    if FORECAST_TIMEOUT_SECONDS <= 0:
        return forecast(df)
    if _FORECAST_BUSY:
        raise RuntimeError("Kronos forecast still running — watching the open trade")
    box = {}

    def _run():
        global _FORECAST_BUSY
        try:
            box["ok"] = forecast(df)
        except Exception as exc:
            box["err"] = exc
        finally:
            _FORECAST_BUSY = False

    _FORECAST_BUSY = True
    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(FORECAST_TIMEOUT_SECONDS)
    if worker.is_alive():
        raise RuntimeError(
            f"Kronos forecast timed out after {FORECAST_TIMEOUT_SECONDS:.0f}s"
        )
    if "err" in box:
        raise box["err"]
    return box["ok"]


def forecast_batch(windows):
    """Forecast several closed-candle windows of LOOKBACK rows in one Kronos call."""
    inputs = [_window_inputs(w) for w in windows]
    return PREDICTOR.predict_batch(
        df_list=[i[0] for i in inputs],
        x_timestamp_list=[i[1] for i in inputs],
        y_timestamp_list=[i[2] for i in inputs],
        pred_len=PRED_LEN,
        T=1.0,
        top_p=0.9,
        sample_count=SAMPLE_COUNT,
        verbose=False,
    )


def candle_confirms(side, last_candle):
    o, c = float(last_candle["open"]), float(last_candle["close"])
    if side == "BUY":
        return c > o
    return c < o


def max_sl_points_for_risk(lot=None, symbol=None):
    """Stop distance in POINT units so loss at `lot` ≤ MAX_RISK_USD."""
    lot = float(lot if lot is not None else LOT_SIZE)
    per = usd_per_price_per_lot(symbol) * max(lot, LOT_MIN)
    if per <= 0:
        return float(SL_POINTS)
    max_price_move = MAX_RISK_USD / per  # e.g. $8 / ($1 per $1 @ 0.01) = $8 → 800 pts
    return max_price_move / POINT


def sl_points_for(entry, adverse_pts=0.0, lot=None, symbol=None):
    """
    Crypto: % stop. Gold: beyond Kronos adverse (where we think it 'shouldn't' go),
    capped so account risk ≤ MAX_RISK_USD at the suggested lot — not a fixed 50 pips.
    """
    if is_btc(symbol):
        pct_pts = (abs(float(entry)) * BTC_SL_PCT) / POINT
        return int(max(CRYPTO_SL_POINTS_FLOOR, pct_pts, SL_POINTS))
    if is_crypto(symbol):
        pct_pts = (abs(float(entry)) * CRYPTO_SL_PCT) / POINT
        return int(max(CRYPTO_SL_POINTS_FLOOR, pct_pts, SL_POINTS))
    # Gold v4: flat 50-pip stop (1R). Else structure from adverse + $ risk cap.
    if is_gold(symbol) and GOLD_FIXED_PIPS:
        return int(max(1, pips_to_points(GOLD_SL_PIPS, symbol)))
    cap = max_sl_points_for_risk(lot=lot, symbol=symbol)
    struct = float(adverse_pts or 0.0) * 1.25 + GOLD_SL_CUSHION_POINTS
    sl = max(struct, GOLD_SL_FLOOR_POINTS)
    return int(max(1, min(sl, cap)))


def gold_tp_points(sl_pts, tp_source, tp2_r=None, tp3_r=None):
    """TPs as R-multiples of SL, or fixed 50/100/150 when GOLD_FIXED_PIPS."""
    if GOLD_FIXED_PIPS:
        _sl, tp1, tp2, tp3 = gold_fixed_level_points()
        return float(tp1), float(tp2), float(tp3)
    sl_pts = float(sl_pts)
    src = float(max(tp_source, sl_pts))
    r2 = float(tp2_r if tp2_r is not None else GOLD_TP2_R)
    r3 = float(tp3_r if tp3_r is not None else GOLD_TP3_R)
    tp1 = max(sl_pts * GOLD_TP1_R, min(src * 0.55, sl_pts * 1.5))
    tp2 = max(sl_pts * r2, src)
    tp3 = max(sl_pts * r3, src * 1.5, tp2 + tp1 * 0.5)
    if tp1 > tp2:
        tp1 = tp2
    return float(tp1), float(tp2), float(tp3)


def behind_daily_pip_floor():
    if not DAILY_PIP_GOAL or not is_gold():
        return False, 0.0
    try:
        pips, _, _ = today_closed_pip_pnl()
    except Exception:
        return False, 0.0
    return pips < DAILY_PIP_TARGET_MIN, pips


def want_hold_to_tp2(sig):
    """
    Optional: park SL at BE after TP1 so a runner can reach TP2.
    Restore pins this off — lock TP1 after TP1. Restore-week BEs hit TP1 then
    reversed to entry and never reached TP2 (~135 pips scratched).
    """
    if not sig or not DAILY_PIP_CATCHUP_HOLD_TP2:
        return False
    if not is_gold(sig.get("symbol")):
        return False
    behind, _ = behind_daily_pip_floor()
    if not behind:
        return False
    # Prefer the send-time flag; if missing (older signal / red-day path), still
    # hold on GUARANTEED or streak≥2 SAFE — otherwise v3 winners die at TP1.
    if sig.get("catchup_hold_tp2"):
        return True
    grade = (sig.get("grade") or "").upper()
    if grade == "GUARANTEED":
        return True
    try:
        st = int(sig.get("streak") or 0)
    except (TypeError, ValueError):
        st = 0
    return grade == "SAFE" and st >= 2


def early_streak(closes, last_close, side):
    """
    Count how many forecast closes in a row, starting from candle 1, keep pushing
    the same way (each further in the trade direction than the previous close).
    """
    prev = float(last_close)
    streak = 0
    for value in closes.astype(float):
        price = float(value)
        ok = price > prev if side == "BUY" else price < prev
        if not ok:
            break
        streak += 1
        prev = price
    return streak


def grade_entry(
    agree,
    move,
    need_move,
    adverse_pts,
    max_adverse,
    rr,
    confirmed,
    sl_pts,
    streak,
    early_move,
    allow_risky=True,
    min_agree=0.55,
    min_rr=0.8,
):
    """
    Label confidence only — not a promise the trade will win.
      GUARANTEED = first GUARANTEED_STREAK forecast candles push the same way
      SAFE       = solid setup on the full horizon
      RISKY      = weak / borderline (on for BTC when BTC_ALLOW_RISKY=1)
    """
    if not confirmed or move <= 0 or rr < min_rr or agree < min_agree:
        return None

    adverse_ok_guaranteed = adverse_pts <= max(sl_pts * 0.35, need_move * 0.25)
    adverse_ok_safe = adverse_pts <= max(sl_pts * 0.7, need_move * 0.5)
    adverse_ok_risky = adverse_pts <= max_adverse * 1.15

    # Strength can come from the early push or the full-horizon end.
    strength = max(move, early_move)
    # BTC uses min_rr >= 1.0 and a wide % stop — don't demand 0.45×SL of move (often impossible on M1).
    btc_style = min_rr >= 1.0
    strength_need = need_move if btc_style else max(need_move, sl_pts * 0.45)
    early_need = need_move if btc_style else max(need_move, sl_pts * 0.6)
    safe_rr_need = min_rr if btc_style else max(1.2, min_rr)
    guaranteed_rr_need = max(1.2, min_rr) if btc_style else 1.5

    # GUARANTEED: early streak, not "still agreeing by candle 8".
    if (
        streak >= GUARANTEED_STREAK
        and early_move >= early_need
        and adverse_ok_guaranteed
        and rr >= guaranteed_rr_need
        and confirmed
    ):
        return "GUARANTEED"
    if (
        agree >= max(0.75, min_agree)
        and strength >= strength_need
        and adverse_ok_safe
        and rr >= safe_rr_need
        and confirmed
    ):
        return "SAFE"
    if (
        allow_risky
        and agree >= max(0.55, min_agree)
        and strength >= need_move * 0.6
        and adverse_ok_risky
        and rr >= min_rr
    ):
        return "RISKY"
    return None


GRADE_META = {
    "GUARANTEED": {
        "title": "GUARANTEED ENTRY",
        "mark": "🟢🟢",
        "note": "Strong setup · Highest confidence grade",
    },
    "SAFE": {
        "title": "SAFE ENTRY",
        "mark": "🟡",
        "note": "Solid setup · Normal risk",
    },
    "RISKY": {
        "title": "RISKY ENTRY",
        "mark": "🔴",
        "note": "Weak / borderline · Smaller size or skip if unsure",
    },
}


def analyze(last_close, pred, last_candle):
    """
    Score one Kronos forecast. Returns None for a flat forecast, otherwise a dict
    with the direction, metrics, levels in points, and the grade (None = skip).
    grade_if_candle is the grade it would get if the last-candle rule were off.
    """
    closes = pred["close"].astype(float)
    highs = pred["high"].astype(float)
    lows = pred["low"].astype(float)
    end_pts = (float(closes.iloc[-1]) - last_close) / POINT

    if end_pts > 0:
        side = "BUY"
        with_it = int((closes > last_close).sum())
        # Crypto Kronos highs/lows are noisy — judge adverse on closes, not wicks.
        if is_crypto():
            adverse_pts = max(0.0, (last_close - float(closes.min())) / POINT)
            target_pts = max(0.0, (float(closes.max()) - last_close) / POINT)
        else:
            adverse_pts = (last_close - float(lows.min())) / POINT
            target_pts = (float(highs.max()) - last_close) / POINT
    elif end_pts < 0:
        side = "SELL"
        with_it = int((closes < last_close).sum())
        if is_crypto():
            adverse_pts = max(0.0, (float(closes.max()) - last_close) / POINT)
            target_pts = max(0.0, (last_close - float(closes.min())) / POINT)
        else:
            adverse_pts = (float(highs.max()) - last_close) / POINT
            target_pts = (last_close - float(lows.min())) / POINT
    else:
        return None

    streak = early_streak(closes, last_close, side)
    # Early move = how far the first GUARANTEED_STREAK candles get (or fewer if short).
    early_n = min(GUARANTEED_STREAK, len(closes))
    early_end = float(closes.iloc[early_n - 1])
    early_move = abs(early_end - last_close) / POINT

    agree = with_it / len(closes)
    move = abs(end_pts)
    # Gold SL uses adverse structure + $ risk cap; crypto still % based.
    sl_pts = sl_points_for(last_close, adverse_pts=adverse_pts, lot=LOT_SIZE)

    # BTC: size TPs from the early streak window — the full 8-candle end often overshoots
    # and never gets hit before a reverse. ETH/gold keep the full-horizon targets.
    if is_btc():
        tp_source = max(early_move, target_pts * 0.55)
        need_move = BTC_MIN_MOVE_POINTS
        allow_risky = BTC_ALLOW_RISKY
        min_agree = BTC_MIN_AGREE
        min_rr = BTC_MIN_RR
        # Hard band: only 75–90%. 90%+/100% prints lose on average in the journal.
        mid_band = BTC_MIN_AGREE <= agree <= BTC_MAX_AGREE
        high_agree = agree > BTC_MAX_AGREE
        if BTC_BAN_HIGH_AGREE:
            strong_ok = streak >= BTC_MIN_STREAK and mid_band
            soft_ok = streak >= BTC_SOFT_STREAK and streak < BTC_MIN_STREAK and mid_band
        else:
            # Legacy: strong streak may take 90%+; soft streak stays mid-band.
            strong_ok = streak >= BTC_MIN_STREAK and agree >= BTC_MIN_AGREE
            soft_ok = streak >= BTC_SOFT_STREAK and streak < BTC_MIN_STREAK and mid_band
        if not (strong_ok or soft_ok):
            confirmed = candle_confirms(side, last_candle)
            if BTC_BAN_HIGH_AGREE and high_agree:
                skip = (
                    f"BTC agree {agree:.0%} > {BTC_MAX_AGREE:.0%} "
                    f"(90%+ banned — journal edge is {BTC_MIN_AGREE:.0%}-{BTC_MAX_AGREE:.0%})"
                )
            elif streak < BTC_SOFT_STREAK:
                skip = f"BTC needs {BTC_SOFT_STREAK}+ early candles same way"
            elif agree < BTC_MIN_AGREE:
                skip = f"BTC agree {agree:.0%} < {BTC_MIN_AGREE:.0%}"
            elif not mid_band and not BTC_BAN_HIGH_AGREE and streak < BTC_MIN_STREAK:
                skip = (
                    f"BTC agree {agree:.0%} needs streak {BTC_MIN_STREAK}+ "
                    f"(soft streak only allows {BTC_MIN_AGREE:.0%}-{BTC_MAX_AGREE:.0%})"
                )
            else:
                skip = "BTC filters not met"
            reason = (
                f"M{SIGNAL_TF_MIN} scan | Kronos next {PRED_LEN * SIGNAL_TF_MIN} min: "
                f"{points_to_pips(end_pts):+.0f} pips, streak {streak}/{GUARANTEED_STREAK}, "
                f"{with_it}/{len(closes)} with it ({agree:.0%}), adverse {points_to_pips(adverse_pts):.0f}, "
                f"SL {points_to_pips(sl_pts):.0f} pips | SKIP: {skip}"
            )
            return {
                "side": side,
                "end_pts": float(end_pts),
                "with_it": with_it,
                "agree": float(agree),
                "move": float(move),
                "adverse_pts": float(adverse_pts),
                "sl_points": float(sl_pts),
                "tp1_points": float(max(MIN_TP1_POINTS, sl_pts * 0.5)),
                "tp2_points": float(max(MIN_TP2_POINTS, sl_pts)),
                "tp3_points": float(max(MIN_TP2_POINTS, sl_pts) * 1.5),
                "rr": 0.0,
                "candle_ok": bool(confirmed),
                "grade": None,
                "grade_if_candle": None,
                "skip_reason": skip,
                "reason": reason,
                "streak": streak,
            }
    elif is_gold():
        # Gold: 6-bar horizon. Bands set after levels — core 75–90% pushed hardest.
        tp_source = max(target_pts, move, early_move)
        need_move = MIN_MOVE_POINTS
        allow_risky = True
        # Low floor so grade_entry doesn't kill core-band setups; band rules apply later.
        min_agree = 0.50
        min_rr = 0.8
    else:
        tp_source = max(target_pts, move)
        need_move = CRYPTO_MIN_MOVE_POINTS if is_crypto() else MIN_MOVE_POINTS
        allow_risky = True
        min_agree = 0.55
        min_rr = 0.8

    if is_gold():
        if GOLD_FIXED_PIPS:
            sl_pts, tp1_pts, tp2_pts, tp3_pts = gold_fixed_level_points()
        else:
            tp1_pts, tp2_pts, tp3_pts = gold_tp_points(sl_pts, tp_source)
    else:
        tp2_pts = max(tp_source, MIN_TP2_POINTS, sl_pts)
        # GUARANTEED targets sit on the early window so we take profit before the stall.
        if streak >= GUARANTEED_STREAK and early_move > 0:
            guaranteed_tp2 = max(early_move, MIN_TP2_POINTS, sl_pts * 0.9)
            if guaranteed_tp2 / sl_pts >= 1.2:
                tp2_pts = guaranteed_tp2
        # BTC: earlier TP1 (default 35% of TP2) so more locks before timeout; others keep 50%.
        tp1_frac = BTC_TP1_FRAC if is_btc() else 0.5
        tp1_floor = (MIN_TP1_POINTS * 0.6) if is_btc() else MIN_TP1_POINTS
        tp1_pts = max(tp2_pts * tp1_frac, tp1_floor, sl_pts * tp1_frac)
        if tp1_pts > tp2_pts:
            tp1_pts = tp2_pts
        tp3_pts = max(tp2_pts * 1.5, tp2_pts + tp1_pts, MIN_TP2_POINTS * 1.5)
    rr = tp2_pts / sl_pts if sl_pts else 0

    max_adverse = (sl_pts * 2) if is_crypto() else max(move, sl_pts)
    raw_confirmed = candle_confirms(side, last_candle)
    # Candle gate off by default (REQUIRE_CANDLE=0). When on, BTC can waive on strong streak.
    if not REQUIRE_CANDLE:
        confirmed = True
    else:
        confirmed = raw_confirmed
        if (
            is_btc()
            and BTC_SKIP_CANDLE_IF_STREAK
            and streak >= BTC_MIN_STREAK
            and not raw_confirmed
        ):
            confirmed = True
    grade_kwargs = dict(
        agree=agree,
        move=move,
        need_move=need_move,
        adverse_pts=adverse_pts,
        max_adverse=max_adverse,
        rr=rr,
        sl_pts=sl_pts,
        streak=streak,
        early_move=early_move,
        allow_risky=allow_risky,
        min_agree=min_agree,
        min_rr=min_rr,
    )
    grade = grade_entry(confirmed=confirmed, **grade_kwargs)
    grade_if_candle = grade_entry(confirmed=True, **grade_kwargs)

    if not REQUIRE_CANDLE:
        candle_note = "OFF" if raw_confirmed else "OFF (was NO)"
    elif raw_confirmed:
        candle_note = "OK"
    elif confirmed:
        candle_note = "WAIVED"
    else:
        candle_note = "NO"
    reason = (
        f"M{SIGNAL_TF_MIN} scan | Kronos next {PRED_LEN * SIGNAL_TF_MIN} min: "
        f"{points_to_pips(end_pts):+.0f} pips, streak {streak}/{GUARANTEED_STREAK}, "
        f"{with_it}/{len(closes)} with it ({agree:.0%}), adverse {points_to_pips(adverse_pts):.0f}, "
        f"SL {points_to_pips(sl_pts):.0f} pips, RR {rr:.2f}, candle {candle_note}"
    )
    gold_band = None
    risk_tier = "normal"
    skip_reason = None
    gold_scored = False
    gold_score = None
    if is_gold() and GOLD_V4:
        hour_utc = int(pd.Timestamp.now(tz="UTC").hour)
        grade, skip_reason = gold_v4_structure_grade(streak, hour_utc, move)
        gold_band = "v4"
        risk_tier = "primary" if grade == "GUARANTEED" else ("secondary" if grade == "SAFE" else "normal")
        reason += (
            f" | v4 streak {streak} hour {hour_utc:02d} "
            f"book SL{GOLD_SL_PIPS:.0f}/TP{GOLD_TP1_PIPS:.0f}-{GOLD_TP2_PIPS:.0f}-{GOLD_TP3_PIPS:.0f}"
        )
        if grade:
            reason += f" | {grade} ENTRY · v4"
        elif skip_reason:
            reason += f" | SKIP: {skip_reason}"
    elif is_gold() and GOLD_GRADE_V6:
        gold_scored = True
        if GOLD_CORE_MIN <= agree <= GOLD_CORE_MAX:
            gold_band = "core"
        elif GOLD_SOFT_MIN <= agree < GOLD_CORE_MIN:
            gold_band = "soft"
        else:
            gold_band = "outer"
        end_pips = points_to_pips(abs(end_pts))
        sl_pips = points_to_pips(sl_pts)
        hour_utc = int(pd.Timestamp.now(tz="UTC").hour)
        gold_score, parts = gold_setup_score(
            agree,
            streak,
            end_pips,
            rr=rr,
            sl_pips=sl_pips,
            hour_utc=hour_utc,
            is_reverse=False,
        )
        score = gold_score
        reason += f" | score {score:+d} ({', '.join(parts)})"
        grade, skip_reason = gold_v6_grade(streak, agree, move, rr, min_rr)
        if grade:
            reason += (
                f" | {grade} ENTRY · v6 st{streak} agree {agree:.0%} "
                f"book −$5/+$5/+$10/+$15"
            )
        elif skip_reason:
            reason += f" | SKIP: {skip_reason}"
        if grade and GOLD_SKIP_ASIA_ALL and 0 <= int(hour_utc) <= 6:
            grade = None
            skip_reason = (
                f"Asia session skipped (hour {hour_utc:02d} UTC) — "
                f"protect 300 day for London"
            )
            reason += f" | SKIP: {skip_reason}"
        elif grade and GOLD_SKIP_LATE and int(hour_utc) >= 22:
            grade = None
            skip_reason = (
                f"late session skipped (hour {hour_utc:02d} UTC) — "
                f"protect 300 day from NY close chop"
            )
            reason += f" | SKIP: {skip_reason}"
    elif is_gold() and GOLD_SCORE_GRADING:
        gold_scored = True
        if GOLD_CORE_MIN <= agree <= GOLD_CORE_MAX:
            gold_band = "core"
        elif GOLD_SOFT_MIN <= agree < GOLD_CORE_MIN:
            gold_band = "soft"
        else:
            gold_band = "outer"
        end_pips = points_to_pips(abs(end_pts))
        sl_pips = points_to_pips(sl_pts)
        hour_utc = int(pd.Timestamp.now(tz="UTC").hour)
        gold_score, parts = gold_setup_score(
            agree,
            streak,
            end_pips,
            rr=rr,
            sl_pips=sl_pips,
            hour_utc=hour_utc,
            is_reverse=False,
        )
        score = gold_score
        reason += f" | score {score:+d} ({', '.join(parts)})"
        if move <= 0 or rr < min_rr:
            grade = None
            skip_reason = "gold needs move + RR"
        elif streak < GOLD_MIN_STREAK:
            grade = None
            skip_reason = (
                f"gold needs streak {GOLD_MIN_STREAK}+ (have {streak})"
            )
        elif GOLD_MAX_STREAK > 0 and streak > GOLD_MAX_STREAK:
            grade = None
            skip_reason = (
                f"gold streak {streak} exhausted (max {GOLD_MAX_STREAK})"
            )
        elif score >= GOLD_SCORE_GUARANTEED:
            grade = "SAFE" if GOLD_GUARANTEED_AS_SAFE else "GUARANTEED"
        elif (
            GOLD_SCORE_SAFE < score < GOLD_SCORE_GUARANTEED
            and streak < GOLD_MID_SCORE_MIN_STREAK
        ):
            # Soft mid scores (e.g. 3 when GUAR is 4) bled unless streak is strong.
            grade = None
            skip_reason = (
                f"gold mid-score {score:+d} needs streak "
                f"{GOLD_MID_SCORE_MIN_STREAK}+ (have {streak})"
            )
        elif score >= GOLD_SCORE_SAFE:
            grade = "SAFE"
        elif score >= GOLD_SCORE_RISKY and GOLD_SEND_RISKY:
            grade = "RISKY"
            risk_tier = "high"
        else:
            grade = None
            skip_reason = f"gold score {score:+d} too low"
        # SAFE streak-2 bled Dec 10–17; require stronger streak for SAFE label.
        if (
            grade == "SAFE"
            and streak < GOLD_SAFE_MIN_STREAK
        ):
            grade = None
            skip_reason = (
                f"SAFE needs streak {GOLD_SAFE_MIN_STREAK}+ "
                f"(have {streak}) — lean stronger / GUARANTEED for 300"
            )
        # Asia session: skip all gold entries 00–06 UTC (protect day for London).
        if grade and GOLD_SKIP_ASIA_ALL and 0 <= int(hour_utc) <= 6:
            grade = None
            skip_reason = (
                f"Asia session skipped (hour {hour_utc:02d} UTC) — "
                f"protect 300 day for London"
            )
        elif grade and GOLD_SKIP_LATE and int(hour_utc) >= 22:
            grade = None
            skip_reason = (
                f"late session skipped (hour {hour_utc:02d} UTC) — "
                f"protect 300 day from NY close chop"
            )
        elif (
            grade == "SAFE"
            and not GOLD_SKIP_ASIA_ALL
            and GOLD_SKIP_ASIA_SAFE
            and 0 <= int(hour_utc) <= 6
        ):
            grade = None
            skip_reason = (
                f"Asia SAFE skipped (hour {hour_utc:02d} UTC) — "
                f"lean GUARANTEED / London for 300"
            )
    elif is_gold():
        if GOLD_CORE_MIN <= agree <= GOLD_CORE_MAX:
            gold_band = "core"  # 75–90%: push every setup
        elif GOLD_SOFT_MIN <= agree < GOLD_CORE_MIN:
            gold_band = "soft"  # 60–75%: selective
        else:
            gold_band = "outer"  # <60% or >90%: high risk
            risk_tier = "high"

        if gold_band == "core":
            # Push every single one that has direction + basic RR.
            if grade is None and move > 0 and rr >= min_rr:
                grade = "RISKY"
            risk_tier = "core"
        elif gold_band == "soft":
            # Selective vs core, but streak 2+ is enough.
            if streak < GOLD_SOFT_MIN_STREAK:
                grade = None
                skip_reason = (
                    f"gold 60-75% needs streak {GOLD_SOFT_MIN_STREAK}+ "
                    f"(have {streak}) — selective band"
                )
            elif grade is None and move > 0 and rr >= min_rr:
                grade = "RISKY"
                risk_tier = "soft"
            elif grade is None:
                skip_reason = "gold 60-75% not strong enough"
            else:
                risk_tier = "soft"
        elif gold_band == "outer":
            if not GOLD_ALLOW_OUTER:
                grade = None
                skip_reason = f"gold agree {agree:.0%} outside bands (outer disabled)"
            elif move <= 0 or rr < min_rr:
                grade = None
                skip_reason = "gold outer band too weak (need move + RR)"
            else:
                # Increasing risk: always label RISKY, smaller size later.
                grade = "RISKY"
                risk_tier = "high"

    if grade is None:
        if skip_reason is None:
            if REQUIRE_CANDLE and not confirmed:
                skip_reason = "last candle did not confirm"
            elif is_btc() and not allow_risky and (grade_if_candle == "RISKY" or grade is None):
                skip_reason = "not SAFE/GUARANTEED (BTC RISKY off)"
            else:
                skip_reason = "not strong enough"
        # v4 path already stamped SKIP into reason — don't double it.
        skip_mark = f"SKIP: {skip_reason}"
        if skip_mark not in reason:
            reason += f" | {skip_mark}"
    elif gold_scored:
        skip_reason = None
        reason += f" | {grade} ENTRY · {gold_band}"
    elif is_gold() and grade in ("SAFE", "GUARANTEED") and gold_band != "outer":
        if gold_band == "v4":
            # Already stamped "GUARANTEED/SAFE ENTRY · v4" above — don't MARK twice.
            skip_reason = None
        elif GOLD_SKIP_SAFE_GUARANTEED:
            skip_reason = f"gold {grade} skipped (journal weak)"
            grade = None
            reason += f" | SKIP: {skip_reason}"
        else:
            skip_reason = None
            mark = f" · band {gold_band}" if gold_band else ""
            reason += f" | {grade} ENTRY (MARKED{mark})"
    else:
        skip_reason = None
        band_note = f" · {gold_band}/{risk_tier}" if gold_band else ""
        reason += f" | {grade} ENTRY{band_note}"
    return {
        "side": side,
        "end_pts": float(end_pts),
        "with_it": with_it,
        "agree": float(agree),
        "move": float(move),
        "adverse_pts": float(adverse_pts),
        "sl_points": float(sl_pts),
        "tp1_points": float(tp1_pts),
        "tp2_points": float(tp2_pts),
        "tp3_points": float(tp3_pts),
        "rr": float(rr),
        "candle_ok": bool(confirmed),
        "grade": grade,
        "grade_if_candle": grade_if_candle,
        "skip_reason": skip_reason,
        "reason": reason,
        "streak": streak,
        "gold_band": gold_band,
        "risk_tier": risk_tier,
        "gold_score": gold_score,
        "candle_note": candle_note,
        "pred_n": int(len(closes)),
    }


def make_levels(side, entry, level_pts):
    direction = 1 if side == "BUY" else -1
    tp3_pts = float(level_pts.get("tp3_points") or level_pts["tp2_points"] * 1.5)
    return {
        "sl": entry - direction * level_pts["sl_points"] * POINT,
        "tp1": entry + direction * level_pts["tp1_points"] * POINT,
        "tp2": entry + direction * level_pts["tp2_points"] * POINT,
        "tp3": entry + direction * tp3_pts * POINT,
        "sl_points": level_pts["sl_points"],
        "tp1_points": level_pts["tp1_points"],
        "tp2_points": level_pts["tp2_points"],
        "tp3_points": tp3_pts,
    }


def lock_sl_price(t, anchor_price):
    """
    Park SL near TP with a small account-$ buffer (LOCK_USD_MARGIN).
    Not disclosed in channel copy — messages just show the new stop price.
    """
    lot = lot_of(t)
    sym = t.get("symbol") or SYMBOL
    per = usd_per_price_per_lot(sym) * max(float(lot), LOT_MIN)
    margin = (LOCK_USD_MARGIN / per) if per > 0 else LOCK_USD_MARGIN
    anchor = float(anchor_price)
    if t.get("side") == "BUY":
        locked = anchor - margin
    else:
        locked = anchor + margin
    # Gold TP1 is often ~$2–3. A $3 buffer then parks SL past entry, so a
    # pullback that used to scratch BE never tags the lock and can sit until
    # expire. After TP1, never leave the stop worse than entry.
    if is_gold(sym):
        entry = float(t["entry"])
        if t.get("side") == "BUY":
            locked = max(locked, entry)
        else:
            locked = min(locked, entry)
    return locked


def _apply_bar(t, hi, lo, ct, events, lock_time):
    """One OHLC bar (or live tick hi/lo) against open trade. Mutates t, appends events."""
    update_excursion(t, hi, lo)
    buy = t["side"] == "BUY"
    tp3 = float(t["tp3"]) if t.get("tp3") is not None else float(t["tp2"])
    tp1_hit = hi >= t["tp1"] if buy else lo <= t["tp1"]
    tp2_hit = hi >= t["tp2"] if buy else lo <= t["tp2"]
    tp3_hit = hi >= tp3 if buy else lo <= tp3
    sl_hit = lo <= t["sl"] if buy else hi >= t["sl"]
    if lock_time is not None and ct <= lock_time:
        sl_hit = False

    if (tp1_hit or tp2_hit or tp3_hit) and not t.get("tp1_hit"):
        t["tp1_hit"] = True
        events.append("TP1")
        if MOVE_SL_TO_TP1_AFTER_TP1 and not t.get("sl_locked"):
            # Catch-up / behind-goal: BE after TP1 so runners can still reach TP2 (+100).
            hold_tp2 = DAILY_PIP_CATCHUP_HOLD_TP2 and (
                t.get("catchup_hold_tp2") or want_hold_to_tp2(t)
            )
            if hold_tp2:
                t["catchup_hold_tp2"] = True
                t["sl"] = float(t["entry"])
                t["catchup_be"] = True
            else:
                # Internal trail only — never tell users to move SL.
                t["sl"] = lock_sl_price(t, t["tp1"])
            t["sl_locked"] = True
            t["lock_time"] = ct.isoformat()
            lock_time = ct
            sl_hit = False

    if (tp2_hit or tp3_hit) and not t.get("tp2_hit"):
        t["tp2_hit"] = True
        events.append("TP2")
        if MOVE_SL_TO_TP1_AFTER_TP1:
            t["sl"] = lock_sl_price(t, t["tp2"])
            t["sl_locked"] = True
            t["catchup_be"] = False
            t["lock_time"] = ct.isoformat()
            lock_time = ct
            sl_hit = False

    if tp3_hit:
        events.append("TP3")
        t.update(status="closed", exit_reason="TP3", exit=tp3, exit_time=ct.isoformat())
        return lock_time, True

    if sl_hit:
        # Trailed stop after TP → book full TP win (ignore buffer). First SL → real loss.
        if t.get("tp2_hit"):
            events.append("TP2_LOCK")
            t.update(
                status="closed",
                exit_reason="TP2_LOCK",
                exit=float(t["tp2"]),
                exit_time=ct.isoformat(),
            )
        elif t.get("tp1_hit"):
            if t.get("catchup_be"):
                # Gave back to BE while hunting TP2 — scratch, not a phantom TP1 win.
                events.append("BE")
                t.update(
                    status="closed",
                    exit_reason="BE",
                    exit=float(t["entry"]),
                    exit_time=ct.isoformat(),
                )
            else:
                events.append("TP1_LOCK")
                t.update(
                    status="closed",
                    exit_reason="TP1_LOCK",
                    exit=float(t["tp1"]),
                    exit_time=ct.isoformat(),
                )
        else:
            events.append("SL")
            t.update(
                status="closed",
                exit_reason="SL",
                exit=float(t["sl"]),
                exit_time=ct.isoformat(),
            )
        return lock_time, True
    return lock_time, False


def advance_trade(t, candles):
    """
    Walk candles from t["start"] and update the trade dict in place.
    Events: TP1, TP2, TP3, TP1_LOCK, TP2_LOCK, SL.
    Internal SL trail after TP is silent (no LOCK spam / no "move SL" texts).
    """
    start = to_ts(t["start"])
    lock_time = to_ts(t["lock_time"]) if t.get("lock_time") else None
    events = []
    for _, candle in candles[candles["time"] >= start].iterrows():
        ct = to_ts(candle["time"])
        hi, lo = float(candle["high"]), float(candle["low"])
        lock_time, done = _apply_bar(t, hi, lo, ct, events, lock_time)
        if done:
            break
    return events


def advance_on_tick(t, bid, ask):
    """Instant TP/SL check on live quote — does not wait for the next M1 close."""
    if t.get("status") == "closed":
        return []
    hi, lo = max(float(bid), float(ask)), min(float(bid), float(ask))
    ct = pd.Timestamp.now(tz="UTC")
    lock_time = to_ts(t["lock_time"]) if t.get("lock_time") else None
    events = []
    _apply_bar(t, hi, lo, ct, events, lock_time)
    return events


def outcome_of(t):
    """TP3, TP2_LOCK, TP1_LOCK, BE, or SL."""
    reason = t.get("exit_reason")
    if reason in ("TP3", "TP2", "TP2_LOCK", "TP1_LOCK", "BE", "SL"):
        return reason
    if t.get("tp2_hit") and t.get("sl_locked"):
        return "TP2_LOCK"
    if t.get("catchup_be") and t.get("tp1_hit"):
        return "BE"
    return "TP1_LOCK" if t.get("sl_locked") else "SL"


def event_report_price(sig, event):
    """Price used in alerts — lock exits book the TP level (full win, no buffer)."""
    if event == "TP1":
        return float(sig["tp1"])
    if event == "TP2":
        return float(sig["tp2"])
    if event == "TP3":
        return float(sig.get("tp3", sig["tp2"]))
    if event == "TP1_LOCK":
        return float(sig["tp1"])
    if event == "TP2_LOCK":
        return float(sig["tp2"])
    if event == "BE":
        return float(sig.get("exit", sig["entry"]))
    if event == "SL":
        return float(sig.get("exit", sig["sl"]))
    return float(sig.get("exit", sig["sl"]))


def _pips_remaining_to(side, price, target, symbol=None):
    """How many pips still needed to tag target from price (0 = at/through)."""
    price, target = float(price), float(target)
    if side == "BUY":
        need = (target - price) / pip_size(symbol)
    else:
        need = (price - target) / pip_size(symbol)
    return max(0.0, need)


def update_excursion(sig, hi, lo):
    """Track MFE/MAE and closest approach to each TP while the trade is open."""
    entry = float(sig["entry"])
    sym = sig.get("symbol") or SYMBOL
    side = sig["side"]
    hi, lo = float(hi), float(lo)
    fav = hi if side == "BUY" else lo
    adv = lo if side == "BUY" else hi

    if sig.get("mfe_price") is None:
        sig["mfe_price"] = fav
        sig["mae_price"] = adv
    else:
        if side == "BUY":
            sig["mfe_price"] = max(float(sig["mfe_price"]), fav)
            sig["mae_price"] = min(float(sig["mae_price"]), adv)
        else:
            sig["mfe_price"] = min(float(sig["mfe_price"]), fav)
            sig["mae_price"] = max(float(sig["mae_price"]), adv)

    sig["mfe_pips"] = abs(pips_between(side, entry, sig["mfe_price"], sym))
    sig["mae_pips"] = abs(pips_between(side, entry, sig["mae_price"], sym))
    # If adverse went against us, mae is negative conceptually — store magnitude.
    if side == "BUY" and float(sig["mae_price"]) > entry:
        sig["mae_pips"] = 0.0
    if side == "SELL" and float(sig["mae_price"]) < entry:
        sig["mae_pips"] = 0.0
    if side == "BUY" and float(sig["mfe_price"]) < entry:
        sig["mfe_pips"] = 0.0
    if side == "SELL" and float(sig["mfe_price"]) > entry:
        sig["mfe_pips"] = 0.0

    for key, level in (
        ("peak_pips_to_tp1", sig["tp1"]),
        ("peak_pips_to_tp2", sig["tp2"]),
        ("peak_pips_to_tp3", sig.get("tp3", sig["tp2"])),
    ):
        rem = _pips_remaining_to(side, fav, level, sym)
        prev = sig.get(key)
        sig[key] = rem if prev is None else min(float(prev), rem)


def excursion_snapshot(sig, at_price=None):
    """Dict stored on close / events: how far from TPs, best/worst excursion."""
    sym = sig.get("symbol") or SYMBOL
    side = sig["side"]
    px = float(at_price if at_price is not None else sig.get("exit", sig["entry"]))
    tp3 = float(sig.get("tp3", sig["tp2"]))
    return {
        "exit_price": px,
        "mfe_price": sig.get("mfe_price"),
        "mae_price": sig.get("mae_price"),
        "mfe_pips": sig.get("mfe_pips"),
        "mae_pips": sig.get("mae_pips"),
        "pips_from_tp1": _pips_remaining_to(side, px, sig["tp1"], sym),
        "pips_from_tp2": _pips_remaining_to(side, px, sig["tp2"], sym),
        "pips_from_tp3": _pips_remaining_to(side, px, tp3, sym),
        "peak_pips_to_tp1": sig.get("peak_pips_to_tp1"),
        "peak_pips_to_tp2": sig.get("peak_pips_to_tp2"),
        "peak_pips_to_tp3": sig.get("peak_pips_to_tp3"),
        "tp1_hit": bool(sig.get("tp1_hit")),
        "tp2_hit": bool(sig.get("tp2_hit")),
        "sl_locked": bool(sig.get("sl_locked")),
    }


def points_between(side, entry, exit_price):
    direction = 1 if side == "BUY" else -1
    return (float(exit_price) - float(entry)) / POINT * direction


def settle(t, candles, expired):
    """
    Run a fresh trade dict over candles. Returns the outcome fields, or None if
    it is still open and not yet expired. Expired trades are marked to market.
    """
    advance_trade(t, candles)
    start = to_ts(t["start"])
    if t.get("status") == "closed":
        exit_at = to_ts(t["exit_time"])
        return {
            "outcome": outcome_of(t),
            "tp1_hit": bool(t.get("tp1_hit")),
            "exit_price": t["exit"],
            "exit_at": exit_at,
            "result_pts": points_between(t["side"], t["entry"], t["exit"]),
            "minutes_held": (exit_at - start).total_seconds() / 60,
        }
    if not expired:
        return None
    after = candles[candles["time"] >= start]
    if after.empty:
        return {"outcome": "UNRESOLVED"}
    last = after.iloc[-1]
    return {
        "outcome": "EXPIRED",
        "tp1_hit": bool(t.get("tp1_hit")),
        "exit_price": float(last["close"]),
        "exit_at": to_ts(last["time"]),
        "result_pts": points_between(t["side"], t["entry"], float(last["close"])),
        "minutes_held": (to_ts(last["time"]) - start).total_seconds() / 60,
    }


def scan_row(a, entry, bar_time, source, run_id=None, taken=False):
    """One row for the scans table: the setup plus its would-be levels."""
    levels = make_levels(a["side"], entry, a)
    return {
        "source": source,
        "run_id": run_id,
        "symbol": SYMBOL,
        "tf_min": SIGNAL_TF_MIN,
        "pred_len": PRED_LEN,
        "bar_time": to_ts(bar_time),
        "start_at": to_ts(bar_time) + pd.Timedelta(minutes=SIGNAL_TF_MIN),
        "side": a["side"],
        "entry": float(entry),
        "sl": levels["sl"],
        "tp1": levels["tp1"],
        "tp2": levels["tp2"],
        "sl_points": a["sl_points"],
        "tp1_points": a["tp1_points"],
        "tp2_points": a["tp2_points"],
        "end_pts": a["end_pts"],
        "agree": a["agree"],
        "adverse_pts": a["adverse_pts"],
        "move_pts": a["move"],
        "rr": a["rr"],
        "candle_ok": a["candle_ok"],
        "grade": a["grade"],
        "grade_if_candle": a["grade_if_candle"],
        "skip_reason": a["skip_reason"],
        "taken": taken,
    }


def trade_from_row(row):
    return {
        "side": row["side"],
        "entry": float(row["entry"]),
        "sl": float(row["sl"]),
        "tp1": float(row["tp1"]),
        "tp2": float(row["tp2"]),
        "start": to_ts(row["start_at"]),
    }


# ------------------------------------------------------------------ journal
def _barrier_chance(side, price, stop, target):
    """
    Rough P(hit target before stop) from current price (equal-vol random-walk barriers).
    Not a guarantee — just a live distance score for /stats.
    """
    price, stop, target = float(price), float(stop), float(target)
    if side == "BUY":
        to_sl = price - stop
        to_tp = target - price
    else:
        to_sl = stop - price
        to_tp = price - target
    if to_tp <= 0:
        return 100.0  # already at/through target
    if to_sl <= 0:
        return 0.0  # already at/through stop
    return 100.0 * to_sl / (to_sl + to_tp)


def open_signal_stats_block(sig):
    """Live open-trade snapshot for /stats: entry, now, floating, TP chances."""
    if not sig or sig.get("status") == "closed":
        return ""
    side = sig["side"]
    sym = sig.get("symbol") or SYMBOL
    try:
        bid, ask = latest_price()
        now_px = (float(bid) + float(ask)) / 2.0
    except Exception as exc:
        return f"Open signal: {side} {pretty_symbol(sym)} — price unavailable ({exc})\n\n"

    entry = float(sig["entry"])
    sl = float(sig["sl"])
    tp1 = float(sig["tp1"])
    tp2 = float(sig["tp2"])
    tp3 = float(sig.get("tp3", tp2))
    lot = lot_of(sig)
    float_pips = pips_between(side, entry, now_px, sym)
    float_usd = pnl_usd(entry, now_px, side, lot, sym)
    age_m = (pd.Timestamp.now(tz="UTC") - pd.Timestamp(sig["time"])).total_seconds() / 60

    c1 = _barrier_chance(side, now_px, sl, tp1)
    c2 = _barrier_chance(side, now_px, sl, tp2)
    c3 = _barrier_chance(side, now_px, sl, tp3)
    # If TP1 already tagged, bump TP1 to 100 and use current trail SL for further TPs.
    if sig.get("tp1_hit"):
        c1 = 100.0
    if sig.get("tp2_hit"):
        c2 = 100.0

    next_tp = "TP3" if sig.get("tp2_hit") else ("TP2" if sig.get("tp1_hit") else "TP1")
    grade = sig.get("grade") or "—"
    grade_icon = {"GUARANTEED": "🏆", "SAFE": "🟢", "RISKY": "🟡"}.get(grade, "📍")
    side_icon = "🟢" if side == "BUY" else "🔴"
    float_icon = "💰" if float_usd >= 0 else "💸"
    return (
        f"📍 Open signal (live)\n"
        f"{side_icon} {side} {pretty_symbol(sym)} · {grade_icon} {grade} · M{SIGNAL_TF_MIN}\n"
        f"Entry  {fmt(entry)}\n"
        f"Now    {fmt(now_px)}  ({float_pips:+.0f} pips · {float_icon} {money(float_usd)} @ {lot:.2f})\n"
        f"🛑 SL   {fmt(sl)}\n"
        f"🎯 TP1  {fmt(tp1)}  · ~{c1:.0f}%\n"
        f"🎯 TP2  {fmt(tp2)}  · ~{c2:.0f}%\n"
        f"🎯 TP3  {fmt(tp3)}  · ~{c3:.0f}%\n"
        f"Next → {next_tp} · open {age_m:.0f} min\n"
        f"(Chance = distance score vs SL, not a promise.)\n\n"
    )


STATS_SESSION_KEY = f"stats_session:{BOT_INSTANCE}"


def journal_symbol_clause(alias=""):
    """
    SQL fragment + params for matching the active symbol in the journal.
    Gold is stored as XAUUSD or GOLD depending on broker — match both.
    """
    col = f"{alias}symbol" if alias else "symbol"
    if is_gold():
        return f"{col} IN (%s, %s)", ("XAUUSD", "GOLD")
    return f"{col}=%s", (SYMBOL,)


def get_stats_session_cleared_at():
    """ISO timestamp of last /clearstats, or None if never cleared."""
    raw = JOURNAL.get_state(STATS_SESSION_KEY)
    if not raw:
        return None
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data.get("cleared_at")


def clear_stats_session():
    """Reset the clearable /stats window. /statsall is untouched."""
    now = pd.Timestamp.now(tz="UTC").isoformat()
    JOURNAL.set_state(STATS_SESSION_KEY, json.dumps({"cleared_at": now}))
    return now


_STATS_RULE = "━━━━━━━━━━━━━━━━━━"
_GRADE_ICONS = {
    "GUARANTEED": "🏆",
    "SAFE": "🟢",
    "RISKY": "🟡",
    "SKIPPED": "⏭",
}
_AGREE_ICONS = {
    "<60%": "🔴",
    "60-75%": "🟠",
    "75-90%": "🟡",
    "90%+": "🟢",
}


def _stats_money(usd):
    """+$4.17 / -$2.10"""
    usd = float(usd or 0)
    return f"+${usd:.2f}" if usd >= 0 else f"-${abs(usd):.2f}"


def _stats_pips(df):
    """Display pips from journal result_pts."""
    if df is None or df.empty or "result_pts" not in df.columns:
        return pd.Series(dtype=float)
    pts = df["result_pts"].astype(float)
    if is_gold():
        return pts / 10.0
    return pts


def _stats_outcome_counts(part):
    out = part["outcome"] if "outcome" in part.columns else pd.Series(dtype=object)
    return {
        "tp3": int((out == "TP3").sum()),
        "tp2": int((out == "TP2_LOCK").sum()),
        "tp1": int((out == "TP1_LOCK").sum()),
        "sl": int((out == "SL").sum()),
        "exp": int((out == "EXPIRED").sum()),
        "rev": int((out == "REVERSED").sum()),
    }


def _stats_grade_block(title_icon, title, part, with_usd=False):
    """One grade section matching the SESSION REPORT layout (plain Telegram text)."""
    n = len(part)
    if n == 0:
        return ""
    pips = _stats_pips(part)
    wins = int((pips > 0).sum())
    wr = 100.0 * wins / n
    avg = float(pips.mean()) if n else 0.0
    oc = _stats_outcome_counts(part)
    lines = [
        f"{title_icon} {title}",
        f"• Trades: {n}",
        f"• Win rate: {wr:.0f}%",
        f"• Average: {avg:+.0f} pips",
    ]
    if with_usd and "result_usd" in part.columns:
        usd = float(part["result_usd"].astype(float).sum())
        lines.append(f"• Profit: {_stats_money(usd)}")
    lines.append("")
    lines.append("Trade outcomes:")
    lines.append(f"✅ TP3: {oc['tp3']}")
    lines.append(f"🔒 TP2: {oc['tp2']}")
    lines.append(f"🔒 TP1: {oc['tp1']}")
    lines.append(f"🛑 SL: {oc['sl']}")
    lines.append(f"⏱ Expired: {oc['exp']}")
    if oc["rev"]:
        lines.append(f"🔁 Reversed: {oc['rev']}")
    return "\n".join(lines)


def _stats_scan_grade_block(title_icon, title, part):
    n = len(part)
    if n == 0:
        return ""
    pips = _stats_pips(part)
    wins = int((pips > 0).sum())
    wr = 100.0 * wins / n
    avg = float(pips.mean()) if n else 0.0
    oc = _stats_outcome_counts(part)
    return (
        f"{title_icon} {title}\n"
        f"• Trades: {n}\n"
        f"• Win rate: {wr:.0f}%\n"
        f"• Average: {avg:+.0f} pips\n\n"
        f"✅ TP3: {oc['tp3']} | 🔒 TP2: {oc['tp2']}\n"
        f"🔒 TP1: {oc['tp1']} | 🛑 SL: {oc['sl']}"
        + (f"\n🔁 Reversed: {oc['rev']}" if oc["rev"] else "")
    )


def _fmt_session_started(ts):
    """12:10 UTC · 09 Dec 2026"""
    t = pd.Timestamp(ts).tz_convert("UTC") if pd.Timestamp(ts).tzinfo else pd.Timestamp(ts, tz="UTC")
    return t.strftime("%H:%M UTC · %d %b %Y")


def stats_text(state=None, all_time=False):
    """
    /stats     → session since last /clearstats (clearable page)
    /statsall  → full journal history for this symbol (never cleared by /clearstats)
    Plain Telegram text (no HTML tags).
    """
    sym_sql, sym_params = journal_symbol_clause()
    cleared = get_stats_session_cleared_at()
    since = pd.Timestamp(cleared) if cleared else None

    if all_time:
        trades = JOURNAL.fetch_df(
            f"SELECT * FROM trades WHERE {sym_sql} AND outcome IS NOT NULL "
            "AND outcome <> 'open'",
            sym_params,
        )
        scans = JOURNAL.fetch_df(
            f"SELECT * FROM scans WHERE source='live' AND {sym_sql}",
            sym_params,
        )
        title = f"📈 {pretty_symbol(SYMBOL)} — ALL-TIME REPORT"
        when_line = (
            "🕒 All-time book · never cleared by /clearstats"
            if not cleared
            else (
                f"🕒 All-time book (session clear "
                f"{_fmt_session_started(cleared)} does not affect this)"
            )
        )
    else:
        if since is not None:
            trades = JOURNAL.fetch_df(
                f"SELECT * FROM trades WHERE {sym_sql} AND outcome IS NOT NULL "
                "AND outcome <> 'open' AND opened_at >= %s",
                sym_params + (since,),
            )
            scans = JOURNAL.fetch_df(
                f"SELECT * FROM scans WHERE source='live' AND {sym_sql} AND start_at >= %s",
                sym_params + (since,),
            )
            when_line = f"🕒 Session started: {_fmt_session_started(since)}"
        else:
            trades = JOURNAL.fetch_df(
                f"SELECT * FROM trades WHERE {sym_sql} AND outcome IS NOT NULL "
                "AND outcome <> 'open'",
                sym_params,
            )
            scans = JOURNAL.fetch_df(
                f"SELECT * FROM scans WHERE source='live' AND {sym_sql}",
                sym_params,
            )
            when_line = "🕒 Session started: not cleared yet (full history)"
        title = f"📊 {pretty_symbol(SYMBOL)} — SESSION REPORT"

    lines = [
        title,
        _STATS_RULE,
        "",
        when_line,
        f"🗄 Database: {JOURNAL.describe()}",
        "",
        "📌 /clearstats — Reset stats",
        "📈 /statsall — View all-time stats",
        "",
    ]

    if is_gold() and GOLD_GRADE_V6:
        lines += [
            "🏆 SIGNAL GRADING (v6)",
            _STATS_RULE,
            "🏆 GUARANTEED — Streak 4 · agree ≥ 90%",
            "🟢 SAFE — Streak 3 · agree ≥ 90%",
            "💵 Book — SL $5 · TP1 $5 · TP2 $10 · TP3 $15",
            f"🔒 Streak {GOLD_MIN_STREAK}–{GOLD_MAX_STREAK} only",
            "⏭ SKIP — Streak 0–2 / 5+ or agree under 90%",
            "",
        ]
    elif is_gold() and GOLD_SCORE_GRADING:
        risky_note = "ON" if GOLD_SEND_RISKY else "Withheld"
        if GOLD_GUARANTEED_AS_SAFE:
            grade_lines = [
                f"🟢 SAFE — Score ≥ {GOLD_SCORE_SAFE} (incl. ≥ {GOLD_SCORE_GUARANTEED})",
            ]
        else:
            grade_lines = [
                f"🏆 GUARANTEED — Score ≥ {GOLD_SCORE_GUARANTEED}",
                f"🟢 SAFE — Score ≥ {GOLD_SCORE_SAFE}",
            ]
        lines += [
            "🏆 SIGNAL GRADING (v3)",
            _STATS_RULE,
            *grade_lines,
            f"🟡 RISKY — Score ≥ {GOLD_SCORE_RISKY} ({risky_note})",
            f"🔒 Min streak {GOLD_MIN_STREAK}+ to send",
            f"🔁 Reverse only if score ≥ {GOLD_REVERSE_MIN_SCORE}",
            "⏭ SKIP — Below threshold",
            "",
        ]
    else:
        lines += [
            "🏆 SIGNAL GRADING",
            _STATS_RULE,
            "🏆 GUARANTEED",
            "🟢 SAFE",
            "🟡 RISKY",
            "",
        ]

    if is_gold() and DAILY_PIP_GOAL:
        day_pips, day_n, by_g = today_closed_pip_pnl()
        lo, hi = DAILY_PIP_TARGET_MIN, DAILY_PIP_TARGET_MAX
        if day_pips >= hi:
            status = "HIT MAX — new entries paused"
        elif day_pips >= lo:
            status = "in target zone"
        elif day_pips >= 0:
            status = f"need {lo - day_pips:.0f} more to min"
        else:
            status = f"down · need {lo - day_pips:.0f} to min"
        lines += [
            "🎯 DAILY PIP GOAL",
            _STATS_RULE,
            f"Target: {lo:.0f}–{hi:.0f} pips / day",
            f"Today: {day_pips:+.0f} pips · {day_n} trades · {status}",
        ]
        if by_g:
            bits = " · ".join(f"{g} {v:+.0f}" for g, v in sorted(by_g.items()))
            lines.append(f"By grade today: {bits}")
        if ADAPTIVE_GRADE:
            lines.append("Grade heat by side (BUY SAFE bleed ≠ SELL SAFE):")
            for side in ("BUY", "SELL"):
                heat_s = grade_heat_map(side=side)
                bits = []
                for g in ("GUARANTEED", "SAFE"):
                    h = heat_s.get(g) or {}
                    if not h.get("n"):
                        continue
                    tag = "COLD" if h.get("cold") else "ok"
                    bits.append(f"{g} {h.get('pips', 0):+.0f}/{h.get('n', 0)} {tag}")
                lines.append(f"{side}: " + (" · ".join(bits) if bits else "no samples"))
            lines.append("If one grade bleeds on that side, switch/skip it.")
        if ADAPTIVE_SIDE:
            sheat = side_heat_map()
            for side in ("BUY", "SELL"):
                h = sheat.get(side) or {}
                tag = "COLD — skip" if h.get("cold") else "ok"
                lines.append(
                    f"{side}: last {h.get('n', 0)} → {h.get('pips', 0):+.0f} pips ({tag})"
                )
            lines.append("If one side bleeds, bot leans on the other.")
        lines.append("")

    if state and state.get("active"):
        lines.append(open_signal_stats_block(state.get("active")).rstrip())
        lines.append("")

    lines += [
        "📤 1. SENT SIGNALS",
        _STATS_RULE,
    ]
    if trades is None or trades.empty:
        lines.append("No closed signals in this window yet.")
    else:
        tdf = trades.copy()
        tdf["result_pts"] = tdf["result_pts"].astype(float)
        pips = _stats_pips(tdf)
        n = len(tdf)
        wr = 100.0 * (pips > 0).mean()
        usd = float(tdf["result_usd"].astype(float).sum()) if "result_usd" in tdf else 0.0
        lines += [
            f"📊 Total trades: {n}",
            f"✅ Win rate: {wr:.0f}%",
            f"💰 Net profit: {_stats_money(usd)}",
            "",
        ]
        for grade in ("GUARANTEED", "SAFE", "RISKY"):
            part = tdf[tdf["grade"] == grade] if "grade" in tdf.columns else tdf.iloc[0:0]
            block = _stats_grade_block(_GRADE_ICONS[grade], f"{grade} GRADE", part, with_usd=True)
            if block:
                lines.append(block)
                lines.append("")
        if "grade" in tdf.columns and tdf["grade"].notna().sum() == 0:
            block = _stats_grade_block("🟡", "UNLABELED / LEGACY", tdf, with_usd=True)
            lines.append(block)
            lines.append("")

    lines += [
        "📡 2. ALL SCANNED SIGNALS",
        "Including skipped signals (shadow results)",
        _STATS_RULE,
    ]
    if scans is None or scans.empty:
        lines.append("No scans recorded yet.")
    else:
        sdf = scans.copy()
        pending = int(sdf["outcome"].isna().sum()) if "outcome" in sdf.columns else 0
        done = (
            sdf[sdf["outcome"].notna() & (sdf["outcome"] != "UNRESOLVED")].copy()
            if "outcome" in sdf.columns
            else sdf.iloc[0:0]
        )
        lines += [
            f"✅ Resolved: {len(done)}",
            f"⏳ Still open: {pending}",
            "",
        ]
        if not done.empty:
            done["result_pts"] = done["result_pts"].astype(float)
            done["bucket"] = done["grade"].fillna("SKIPPED")
            for grade in ("GUARANTEED", "SAFE", "RISKY", "SKIPPED"):
                part = done[done["bucket"] == grade]
                block = _stats_scan_grade_block(_GRADE_ICONS[grade], grade, part)
                if block:
                    lines.append(block)
                    lines.append("")

    lines += [
        "🎯 3. FORECAST AGREEMENT",
        _STATS_RULE,
    ]
    if scans is None or scans.empty:
        lines.append("No resolved scans yet.")
    else:
        sdf = scans.copy()
        done = (
            sdf[sdf["outcome"].notna() & (sdf["outcome"] != "UNRESOLVED")].copy()
            if "outcome" in sdf.columns
            else sdf.iloc[0:0]
        )
        if done.empty:
            lines.append("No resolved scans yet.")
        else:
            done["result_pts"] = done["result_pts"].astype(float)
            bins = [0, 0.6, 0.75, 0.9, 1.01]
            labels = ["<60%", "60-75%", "75-90%", "90%+"]
            done["agree_b"] = pd.cut(
                done["agree"].astype(float), bins=bins, labels=labels, right=False
            )
            any_band = False
            for label in labels:
                part = done[done["agree_b"] == label]
                if part.empty:
                    continue
                any_band = True
                pips = _stats_pips(part)
                wr = 100.0 * (pips > 0).mean()
                avg = float(pips.mean())
                icon = _AGREE_ICONS.get(label, "•")
                lines += [
                    f"{icon} Agreement {label}",
                    f"• Signals: {len(part)}",
                    f"• Win rate: {wr:.0f}%",
                    f"• Average: {avg:+.0f} pips",
                    "",
                ]
            if not any_band:
                lines.append("No agree-band data yet.")

    if is_gold() and GOLD_SCORE_GRADING:
        lines.append(_grading_whatif_block(scans))

    lines += [
        _STATS_RULE,
        f"🔰 {BRAND_NAME}",
        "Automated Gold Signal Statistics",
    ]
    return "\n".join(lines)


def _grading_whatif_block(scans):
    """
    Bottom of /stats: shadow P/L if each grading system had taken every
    matching resolved scan @ 0.01 lot (overlapping bars — not sequential).
    """
    lines = [
        "",
        "📉 4. GRADING WHAT-IF",
        "If each system took every matching scan @ 0.01 lot",
        "(shadow · overlapping bars · not live fills)",
        _STATS_RULE,
    ]
    if scans is None or scans.empty:
        lines.append("No resolved scans yet.")
        return "\n".join(lines)

    sdf = scans.copy()
    done = (
        sdf[sdf["outcome"].notna() & (sdf["outcome"] != "UNRESOLVED")].copy()
        if "outcome" in sdf.columns
        else sdf.iloc[0:0]
    )
    if done.empty:
        lines.append("No resolved scans yet.")
        return "\n".join(lines)

    streak_col = done["streak"] if "streak" in done.columns else None
    rows = []
    for _, r in done.iterrows():
        try:
            agree = float(r.get("agree") or 0)
            end_pts = float(r.get("end_pts") or 0)
            move = float(r.get("move_pts") or abs(end_pts))
            rr = float(r.get("rr") or 0)
            sl_pts = float(r.get("sl_points") or 0)
            usd = _scan_result_usd_01(r.get("result_pts"))
        except (TypeError, ValueError):
            continue
        end_pips = points_to_pips(abs(end_pts))
        sl_pips = points_to_pips(sl_pts)
        st = 0
        if streak_col is not None and pd.notna(r.get("streak")):
            try:
                st = int(r.get("streak"))
            except (TypeError, ValueError):
                st = 0
        hour_utc = None
        for key in ("bar_time", "start_at"):
            ts = r.get(key)
            if ts is None or (isinstance(ts, float) and pd.isna(ts)):
                continue
            try:
                ts = pd.Timestamp(ts)
                if ts.tzinfo is None:
                    ts = ts.tz_localize("UTC")
                else:
                    ts = ts.tz_convert("UTC")
                hour_utc = int(ts.hour)
                break
            except Exception:
                continue

        v3, _ = gold_setup_score(
            agree, st, end_pips, rr=rr, sl_pips=sl_pips, hour_utc=hour_utc
        )
        v2 = gold_setup_score_v2(agree, st, end_pips)
        band = _grade_old_band(agree, st, move, rr, min_rr=2.0)

        if st < GOLD_MIN_STREAK:
            g_v3 = None
        elif v3 >= GOLD_SCORE_GUARANTEED:
            g_v3 = "GUARANTEED"
        elif v3 >= GOLD_SCORE_SAFE:
            g_v3 = "SAFE"
        else:
            g_v3 = None
        g_prev = "GUARANTEED" if v2 >= 4 else ("SAFE" if v2 >= 2 else None)
        g_flat = "SAFE" if v2 >= 1 else None  # brief SAFE≥1 push on old score
        rows.append(
            {
                "usd": usd,
                "win": usd > 0,
                "v3": g_v3,
                "prev": g_prev,
                "flat": g_flat,
                "band": band,
            }
        )

    if not rows:
        lines.append("No resolvable scans for compare.")
        return "\n".join(lines)

    df = pd.DataFrame(rows)

    def _line(label, mark, col):
        part = df[df[col].notna()]
        if part.empty:
            return f"{mark} {label}: no signals"
        n = len(part)
        wr = 100.0 * part["win"].mean()
        usd = float(part["usd"].sum())
        return f"{mark} {label}: {n} sig · {wr:.0f}% · {_stats_money(usd)}"

    lines += [
        _line(
            f"v3 NOW (SAFE≥{GOLD_SCORE_SAFE} / GUAR≥{GOLD_SCORE_GUARANTEED}, "
            f"streak≥{GOLD_MIN_STREAK})",
            "✅",
            "v3",
        ),
        _line("Prev score (SAFE≥2 / GUAR≥4)", "📎", "prev"),
        _line("Loose v3 (SAFE≥1, no streak gate)", "📎", "flat"),
        _line("Old band (core/soft only)", "📎", "band"),
        "",
        "Streak missing on most skips → treated as 0.",
    ]
    return "\n".join(lines)


def agree_report_text(days=14):
    since = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days)
    sym_sql, sym_params = journal_symbol_clause()
    scans = JOURNAL.fetch_df(
        f"SELECT agree, result_pts, outcome FROM scans "
        f"WHERE source='live' AND {sym_sql} AND start_at >= %s "
        "AND outcome IS NOT NULL AND outcome <> 'UNRESOLVED'",
        sym_params + (since,),
    )
    if scans is None or scans.empty:
        return (
            f"🎯 {pretty_symbol(SYMBOL)} agree bands — no resolved scans yet "
            f"({JOURNAL.describe()})."
        )
    scans = scans.copy()
    scans["result_pts"] = scans["result_pts"].astype(float)
    # Display pips for gold
    if is_gold():
        scans["pips"] = scans["result_pts"] / 10.0
    else:
        scans["pips"] = scans["result_pts"]
    bins = [0, 0.6, 0.75, 0.9, 1.01]
    labels = ["<60%", "60-75%", "75-90%", "90%+"]
    icons = {"<60%": "🔴", "60-75%": "🟠", "75-90%": "🟡", "90%+": "🟢"}
    scans["band"] = pd.cut(scans["agree"].astype(float), bins=bins, labels=labels, right=False)
    lines = [
        f"🎯 {pretty_symbol(SYMBOL)} — agree bands · last {days}d",
        f"🗄 {JOURNAL.describe()}",
        "Shadow outcomes (sent + skipped).",
        "",
    ]
    for label in labels:
        part = scans[scans["band"] == label]
        if part.empty:
            continue
        wr = 100.0 * (part["pips"] > 0).mean()
        wr_icon = "🔥" if wr >= 65 else ("✅" if wr >= 50 else ("⚠️" if wr >= 40 else "❌"))
        lines.append(
            f"{icons.get(label, '•')} {label}: {len(part)}  "
            f"{wr_icon} {wr:.0f}% WR  avg {part['pips'].mean():+.0f} pips"
        )
    if is_gold() and GOLD_SCORE_GRADING:
        lines.append("")
        lines.append("🧠 Live gold grading prefers 🟢 90%+ with streak 2–3.")
    return "\n".join(lines)


def nearmiss_report_text(limit=15):
    sym_sql, sym_params = journal_symbol_clause()
    rows = JOURNAL.safe(
        f"""
        SELECT opened_at, side, grade, outcome, entry, exit_price,
               mfe_pips, mae_pips, peak_pips_to_tp1, pips_from_tp1, result_usd, result_pts
        FROM trades
        WHERE {sym_sql} AND outcome IN ('SL','EXPIRED','CANCELLED','REVERSED')
        ORDER BY opened_at DESC
        LIMIT %s
        """,
        sym_params + (limit,),
        fetch=True,
    )
    if not rows:
        return (
            f"🔍 {pretty_symbol(SYMBOL)} near-misses — no SL/expired rows yet "
            f"({JOURNAL.describe()})."
        )
    lines = [
        f"🔍 {pretty_symbol(SYMBOL)} — SL / near-misses",
        f"🗄 {JOURNAL.describe()}",
        "How close we got to TP1 before dying.",
        "",
    ]
    for r in rows:
        peak = r.get("peak_pips_to_tp1")
        short = r.get("pips_from_tp1")
        mfe = r.get("mfe_pips")
        mae = r.get("mae_pips")
        usd = r.get("result_usd")
        when = str(r.get("opened_at") or "")[:16]
        grade = r.get("grade") or "—"
        grade_icon = {"GUARANTEED": "🏆", "SAFE": "🟢", "RISKY": "🟡"}.get(grade, "•")
        peak_s = f"{float(peak):.0f}" if peak is not None else "?"
        short_s = f"{float(short):.0f}" if short is not None else "?"
        mfe_s = f"{float(mfe):.0f}" if mfe is not None else "?"
        mae_s = f"{float(mae):.0f}" if mae is not None else "?"
        usd_s = money(float(usd)) if usd is not None else "—"
        lines.append(
            f"🛑 {when} {r.get('side')} {grade_icon} {grade} → {r.get('outcome')}\n"
            f"  peak {peak_s} pips from TP1 · closed {short_s} short · "
            f"MFE {mfe_s} / MAE {mae_s} · {usd_s}"
        )
    return "\n".join(lines)


def trades_report_text(limit=12):
    sym_sql, sym_params = journal_symbol_clause()
    rows = JOURNAL.safe(
        f"""
        SELECT opened_at, side, grade, outcome, result_pts, result_usd,
               mfe_pips, peak_pips_to_tp1, agree, lot
        FROM trades
        WHERE {sym_sql} AND outcome IS NOT NULL AND outcome <> 'open'
        ORDER BY opened_at DESC
        LIMIT %s
        """,
        sym_params + (limit,),
        fetch=True,
    )
    if not rows:
        return (
            f"📜 {pretty_symbol(SYMBOL)} trades — none closed yet "
            f"({JOURNAL.describe()})."
        )
    lines = [
        f"📜 {pretty_symbol(SYMBOL)} — last {len(rows)} sent trades",
        f"🗄 {JOURNAL.describe()}",
        "",
    ]
    for r in rows:
        pts = r.get("result_pts")
        if pts is not None and is_gold():
            pips = float(pts) / 10.0
        else:
            pips = float(pts) if pts is not None else 0.0
        usd = r.get("result_usd")
        usd_s = money(float(usd)) if usd is not None else "—"
        when = str(r.get("opened_at") or "")[:16]
        agree = r.get("agree")
        agree_s = f"{float(agree):.0%}" if agree is not None else "—"
        grade = r.get("grade") or "—"
        grade_icon = {"GUARANTEED": "🏆", "SAFE": "🟢", "RISKY": "🟡"}.get(grade, "•")
        out = r.get("outcome") or "?"
        out_icon = (
            "✅" if out in ("TP1", "TP2", "TP3", "TP1_LOCK", "TP2_LOCK")
            else ("🛑" if out == "SL" else ("🔁" if out == "REVERSED" else "•"))
        )
        money_icon = "💰" if (usd is not None and float(usd) > 0) else (
            "💸" if (usd is not None and float(usd) < 0) else "➖"
        )
        lines.append(
            f"{out_icon} {when} {r.get('side')} {grade_icon} {grade} → {out}\n"
            f"  {pips:+.0f} pips · {money_icon} {usd_s} · agree {agree_s}"
        )
    return "\n".join(lines)


def backtest_text():
    run = JOURNAL.latest_backtest(SYMBOL) or JOURNAL.latest_backtest()
    if not run:
        return "No backtest saved yet. On your PC run:  python backtest.py --days 14"
    return run["summary"]


def resolve_shadow_scans(state, force=False):
    """Fill in the would-be outcome of past live scans, taken or skipped."""
    now = pd.Timestamp.now(tz="UTC")
    last = state.get("shadow_resolved_at")
    if not force and last and (now - pd.Timestamp(last)).total_seconds() < SHADOW_RESOLVE_SECONDS:
        return
    state["shadow_resolved_at"] = now.isoformat()
    pending = JOURNAL.pending_scans("live", SYMBOL)
    if not pending:
        return
    try:
        candles = get_candles(SIGNAL_TF_MIN, LOOKBACK + 5)
    except Exception as exc:
        log.debug("Shadow resolve skipped: %s", exc)
        return
    # Drop the candle that is still forming.
    candles = candles.iloc[:-1]
    first_bar = to_ts(candles["time"].iloc[0])
    for row in pending:
        start = to_ts(row["start_at"])
        expired = now - start > pd.Timedelta(hours=EXPIRE_HOURS)
        if start < first_bar:
            if expired:
                JOURNAL.resolve_scan(row["id"], {"outcome": "UNRESOLVED"})
            continue
        horizon = candles[candles["time"] < start + pd.Timedelta(hours=EXPIRE_HOURS)]
        result = settle(trade_from_row(row), horizon, expired)
        if result:
            JOURNAL.resolve_scan(row["id"], result)


def maybe_tune_from_journal():
    """
    Soft learning: if GUARANTEED win rate is poor, raise the bar in-process.
    Does not retrain Kronos — only our grade gates.
    """
    global MIN_AGREE
    rows = JOURNAL.safe(
        "SELECT outcome FROM trades WHERE grade='GUARANTEED' AND outcome IN ('TP3','TP2','TP2_LOCK','TP1_LOCK','SL')",
        fetch=True,
    )
    wins = sum(1 for r in rows if r["outcome"] in ("TP3", "TP2", "TP2_LOCK", "TP1_LOCK"))
    total = len(rows)
    if total < 8:
        return
    wr = wins / total
    if wr < 0.40 and MIN_AGREE < 0.80:
        MIN_AGREE = min(0.80, MIN_AGREE + 0.05)
        log.info("Tune: GUARANTEED WR %.0f%% — raised MIN_AGREE to %.2f", wr * 100, MIN_AGREE)
    elif wr > 0.55 and MIN_AGREE > 0.60:
        MIN_AGREE = max(0.60, MIN_AGREE - 0.02)
        log.info("Tune: GUARANTEED WR %.0f%% — eased MIN_AGREE to %.2f", wr * 100, MIN_AGREE)


# ----------------------------------------------------------------- telegram
def send_to(chat_id, text, parse_mode=None):
    if not TOKEN or not chat_id:
        log.warning("Telegram is not configured. Would send:\n%s", text)
        return
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            json=payload,
            timeout=15,
        )
        if not response.ok:
            # Retry plain text if HTML/Markdown fails (bad characters).
            if parse_mode and response.status_code == 400:
                payload.pop("parse_mode", None)
                response = requests.post(
                    f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                    json=payload,
                    timeout=15,
                )
            if not response.ok:
                log.error("Telegram error %s → %s: %s", response.status_code, chat_id, response.text)
    except requests.RequestException as exc:
        log.error("Telegram send failed: %s", exc)


def send(text):
    """Owner-only (commands, status, market notes). Never posts to the channel."""
    send_to(CHAT_ID, text)


def send_signal_alert(sig):
    """Detailed card → you; VIP ET card → channel (if set)."""
    send_to(CHAT_ID, owner_signal_message(sig))
    if CHANNEL_ID:
        send_to(CHANNEL_ID, channel_signal_message(sig), parse_mode="HTML")


def send_event_alert(sig, event, price):
    # Silent internal trail — never announce LOCK / "move your SL".
    if event in ("LOCK", "LOCK2"):
        return
    # Wins only: rare short hype (never on SL / losses). Closing cards skip a second smash.
    if event in ("TP1", "TP2", "TP3"):
        hype = _tp_hype_short(event)
        if hype:
            send_to(CHAT_ID, hype)
            if CHANNEL_ID:
                send_to(CHANNEL_ID, hype)
    # TP1_LOCK / TP2_LOCK / SL: detail card only — no sad hype on losses.
    send_to(CHAT_ID, owner_event_message(sig, event, price))
    if CHANNEL_ID:
        send_to(CHANNEL_ID, channel_event_message(sig, event, price), parse_mode="HTML")


def fmt(price):
    return f"{price:.{DIGITS}f}"


def price_move_usd(entry, exit_price, side):
    """Signed $ move on the quote (ETH/BTC/XAU priced in USD)."""
    direction = 1 if side == "BUY" else -1
    return (float(exit_price) - float(entry)) * direction


def suggested_lot(grade, risk_tier="normal"):
    """Pick lot from grade (+ gold band risk: soft/outer size down)."""
    mult = {
        "GUARANTEED": LOT_MULT_GUARANTEED,
        "SAFE": LOT_MULT_SAFE,
        "RISKY": LOT_MULT_RISKY,
    }.get(grade or "SAFE", LOT_MULT_SAFE)
    if risk_tier == "soft":
        mult *= GOLD_SOFT_LOT_MULT
    elif risk_tier == "high":
        mult *= GOLD_OUTER_LOT_MULT
    lot = LOT_SIZE * mult
    # Exness micro step
    lot = max(LOT_MIN, round(lot + 1e-9, 2))
    return lot


def lot_of(sig):
    if sig.get("lot") is not None:
        return float(sig["lot"])
    return suggested_lot(sig.get("grade"), sig.get("risk_tier") or "normal")


def pnl_usd(entry, exit_price, side, lot=None, symbol=None):
    """Estimated account $ at the given lot (gold $100/lot/$1, crypto ~$1/lot/$1)."""
    move = price_move_usd(entry, exit_price, side)
    return move * usd_per_price_per_lot(symbol) * float(lot if lot is not None else LOT_SIZE)


def money(n):
    sign = "+" if n >= 0 else ""
    return f"{sign}${n:.2f}"


def pts_from_entry(sig, level_price):
    return abs(float(level_price) - float(sig["entry"])) / POINT


def pips_from_entry(sig, level_price):
    sym = sig.get("symbol") or SYMBOL
    return abs(float(level_price) - float(sig["entry"])) / pip_size(sym)


def pretty_symbol(symbol=None):
    """Channel label: GOLD (XAUUSD), BTC (BTCUSD), ETH (ETHUSD)."""
    sym = (symbol or SYMBOL).upper()
    if "XAU" in sym or "GOLD" in sym:
        return "GOLD (XAUUSD)"
    if "BTC" in sym:
        return "BTC (BTCUSD)"
    if "ETH" in sym:
        return "ETH (ETHUSD)"
    return sym


def timeframe_label():
    if SIGNAL_TF_MIN == 1:
        return "1 Minute (M1)"
    return f"{SIGNAL_TF_MIN} Minute (M{SIGNAL_TF_MIN})"


def owner_signal_message(sig):
    """Private admin DM — short, scannable card."""
    grade = sig.get("grade") or "SAFE"
    side = sig["side"]
    sym = sig.get("symbol") or SYMBOL
    lot = lot_of(sig)
    tp3 = sig.get("tp3", sig["tp2"])
    tp1_pips = pips_from_entry(sig, sig["tp1"])
    tp2_pips = pips_from_entry(sig, sig["tp2"])
    tp3_pips = pips_from_entry(sig, tp3)
    sl_pips = pips_from_entry(sig, sig["sl"])
    sl_usd = abs(pnl_usd(sig["entry"], sig["sl"], side, lot, sym))
    tp1_usd = abs(pnl_usd(sig["entry"], sig["tp1"], side, lot, sym))
    tp2_usd = abs(pnl_usd(sig["entry"], sig["tp2"], side, lot, sym))
    tp3_usd = abs(pnl_usd(sig["entry"], tp3, side, lot, sym))
    streak = sig.get("streak")
    agree = float(sig.get("agree") or 0)
    end_pips = sig.get("end_pips")
    if end_pips is None and sig.get("end_pts") is not None:
        end_pips = points_to_pips(sig["end_pts"], sym)
    grade_tag = {
        "GUARANTEED": "PRIMARY · streak-3",
        "SAFE": "SECONDARY · streak 2/4",
        "RISKY": "RISKY",
    }.get(grade, grade)
    day_line = ""
    wr_line = ""
    note_line = ""
    if is_gold(sym) and DAILY_PIP_GOAL:
        try:
            day_pips, day_n, _ = today_closed_pip_pnl()
            need = max(0.0, DAILY_PIP_TARGET_MIN - day_pips)
            lock_at = daily_pip_lock_threshold()
            if day_pips >= lock_at:
                day_line = (
                    f"Day {day_pips:+.0f}p ({day_n}) · DONE "
                    f"(≥{lock_at:.0f}"
                    f"{' lock@min' if DAILY_PIP_LOCK_AT_MIN else ''})\n"
                )
            elif day_pips >= DAILY_PIP_TARGET_MIN:
                day_line = (
                    f"Day {day_pips:+.0f}p ({day_n}) · in goal band "
                    f"{DAILY_PIP_TARGET_MIN:.0f}–{DAILY_PIP_TARGET_MAX:.0f}\n"
                )
            else:
                day_line = (
                    f"Day {day_pips:+.0f}p ({day_n}) · need {need:.0f}p more "
                    f"(goal {DAILY_PIP_TARGET_MIN:.0f}–{DAILY_PIP_TARGET_MAX:.0f})\n"
                )
        except Exception:
            day_line = ""
        try:
            wr_map = grade_winrate_map(side=side)
            g, s = wr_map.get("GUARANTEED") or {}, wr_map.get("SAFE") or {}
            def _wr(h):
                if h.get("wr") is None:
                    return f"n={h.get('n') or 0}"
                return f"{h['wr']:.0%} n={h.get('n') or 0}"
            wr_line = f"WR {side}  GUAR {_wr(g)} · SAFE {_wr(s)}\n"
        except Exception:
            wr_line = ""
    adapt = (sig.get("adapt_note") or "").strip()
    if adapt:
        note_line = f"Note  {adapt}\n"
    forecast = f"{end_pips:+.0f}p" if end_pips is not None else "—"
    book = (
        f"Book  −{abs(sl_pips):.0f} / +{abs(tp1_pips):.0f} / "
        f"+{abs(tp2_pips):.0f} / +{abs(tp3_pips):.0f}\n"
        if is_gold(sym) and GOLD_FIXED_PIPS
        else ""
    )
    return (
        f"{BRAND_NAME} · ADMIN\n"
        f"{'─' * 22}\n"
        f"{side} {pretty_symbol(sym)} · {grade}\n"
        f"{grade_tag}\n"
        f"{book}"
        f"M{SIGNAL_TF_MIN} · streak {streak if streak is not None else '—'} · "
        f"agree {agree:.0%} · fc {forecast}\n"
        f"{day_line}"
        f"{wr_line}"
        f"{note_line}"
        f"{'─' * 22}\n"
        f"Entry  {fmt(sig['entry'])}\n"
        f"SL     {fmt(sig['sl'])}   (−{abs(sl_pips):.0f}p · ${sl_usd:.2f})\n"
        f"TP1    {fmt(sig['tp1'])}   (+{abs(tp1_pips):.0f}p · ${tp1_usd:.2f})\n"
        f"TP2    {fmt(sig['tp2'])}   (+{abs(tp2_pips):.0f}p · ${tp2_usd:.2f})\n"
        f"TP3    {fmt(tp3)}   (+{abs(tp3_pips):.0f}p · ${tp3_usd:.2f})\n"
        f"Lot    {lot:.2f}\n"
        f"{'─' * 22}\n"
        f"Risk 1 : 1 : 2 : 3  ·  bot manages live"
    )


def channel_signal_message(sig):
    """Public channel card — easy-read VIP ET format (HTML bold)."""
    side = sig["side"]
    sym = sig.get("symbol") or SYMBOL
    side_emoji = "🟢" if side == "BUY" else "🔴"
    dir_emoji = "📈" if side == "BUY" else "📉"
    tp1_pips = pips_from_entry(sig, sig["tp1"])
    tp2_pips = pips_from_entry(sig, sig["tp2"])
    tp3_pips = pips_from_entry(sig, sig.get("tp3", sig["tp2"]))
    tp3 = sig.get("tp3", sig["tp2"])
    label = pretty_symbol(sym)
    return (
        f"🔰 <b>{BRAND_NAME}</b>\n\n"
        f"{side_emoji} <b>{side} {label}</b>\n"
        f"⏱ Timeframe: {timeframe_label()}\n\n"
        f"📍 <b>ENTRY:</b> {fmt(sig['entry'])}\n"
        f"🛑 <b>STOP LOSS:</b> {fmt(sig['sl'])}\n\n"
        f"🎯 <b>TAKE PROFIT:</b>\n"
        f"- TP1: {fmt(sig['tp1'])}\n"
        f"  (+{tp1_pips:.0f} pips)\n"
        f"- TP2: {fmt(sig['tp2'])}\n"
        f"  (+{tp2_pips:.0f} pips)\n"
        f"- TP3: {fmt(tp3)}\n"
        f"  (+{tp3_pips:.0f} pips)\n\n"
        f"{dir_emoji} <b>Trade Direction:</b> {side}\n\n"
        f"⚠️ Keep the trade open until Stop Loss or TP3 is reached.\n\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"<b>{BRAND_NAME}</b>"
    )


# Rotate phrase style so we don't spam the same boom every time.
_HYPE_KINDS = ("boom", "smash", "yes", "letsgo", "cleaned", "there")
_last_hype_kind = None
_last_hype_at = 0.0  # epoch seconds — rate-limit win hype


def _tp_hype_short(level):
    """
    Win-only short hype. Emoji after the word. More o's on higher TPs.
    Returns None when cooling (HYPE_MIN_SECONDS) so we only hype once in a while.
    """
    global _last_hype_kind, _last_hype_at
    now = time.time()
    if HYPE_MIN_SECONDS > 0 and (now - _last_hype_at) < HYPE_MIN_SECONDS:
        return None

    lvl = str(level or "TP1").upper()
    o_map = {"TP1": (2, 3), "TP2": (4, 6), "TP3": (8, 12)}
    lo, hi = o_map.get(lvl, (2, 4))
    o = "o" * random.randint(lo, hi)

    kinds = [k for k in _HYPE_KINDS if k != _last_hype_kind] or list(_HYPE_KINDS)
    kind = random.choice(kinds)
    _last_hype_kind = kind

    if kind == "boom":
        word = f"b{o}m" if random.random() < 0.5 else f"B{o.upper()}M"
        emoji = "🔥"
    elif kind == "smash":
        word = f"smash{'h' * min(4, lo)}" if random.random() < 0.5 else f"smashed{'d' * min(3, lo)}"
        emoji = "✅"
    elif kind == "yes":
        word = f"yes{'s' * min(5, hi)}"
        emoji = "🔥"
    elif kind == "letsgo":
        word = f"lets g{'o' * min(5, hi)}"
        emoji = "🔥"
    elif kind == "cleaned":
        word = "cleaned it"
        emoji = "✅"
    else:
        word = "there it is" + ("s" * min(3, lo))
        emoji = "✅"
    _last_hype_at = now
    return f"{word} {emoji}"


def channel_pair(symbol=None):
    """Short pair for VIP closed cards: XAUUSD / BTCUSD / ETHUSD."""
    sym = (symbol or SYMBOL).upper()
    if "XAU" in sym or "GOLD" in sym:
        return "XAUUSD"
    if "BTC" in sym:
        return "BTCUSD"
    if "ETH" in sym:
        return "ETHUSD"
    return sym


def channel_closed_win_message(sig, pips):
    """Winning trade closed card (TP1/TP2 lock or TP3)."""
    side = sig["side"]
    pair = channel_pair(sig.get("symbol") or SYMBOL)
    side_mark = "🟢" if side == "BUY" else "🔴"
    return (
        f"🔰 <b>{BRAND_NAME}</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n\n"
        f"{side_mark} <b>{pair} · {side}</b>\n\n"
        f"✅ <b>TRADE CLOSED</b>\n"
        f"💰 Profit: <b>+{abs(pips):.0f} PIPS</b>\n\n"
        f"🏆 Another successful trade!\n\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"<b>{BRAND_NAME}</b>"
    )


def _owner_day_tail(sym):
    if not is_gold(sym) or not DAILY_PIP_GOAL:
        return ""
    try:
        day_pips, day_n, _ = today_closed_pip_pnl()
        need = max(0.0, DAILY_PIP_TARGET_MIN - day_pips)
        if day_pips >= daily_pip_lock_threshold():
            return f"\nDay {day_pips:+.0f}p ({day_n}) · goal done"
        if day_pips >= DAILY_PIP_TARGET_MIN:
            return f"\nDay {day_pips:+.0f}p ({day_n}) · in band"
        return f"\nDay {day_pips:+.0f}p ({day_n}) · need {need:.0f}p"
    except Exception:
        return ""


def owner_event_message(sig, event, price):
    side, sym = sig["side"], sig.get("symbol") or SYMBOL
    lot = lot_of(sig)
    gained = pnl_usd(sig["entry"], price, side, lot, sym)
    pips = pips_between(side, sig["entry"], price, sym)
    head = f"{side} {pretty_symbol(sym)} · {sig.get('grade') or '—'}"
    day = _owner_day_tail(sym)
    if event == "TP1":
        return (
            f"TP1 HIT\n"
            f"{head}\n"
            f"+{pips:.0f}p · {money(gained)}\n"
            f"Still open → TP2 / TP3"
            f"{day}"
        )
    if event in ("TP1_LOCK",):
        return (
            f"CLOSED · TP1\n"
            f"{head}\n"
            f"+{pips:.0f}p · {money(gained)}"
            f"{day}"
        )
    if event == "BE":
        return (
            f"CLOSED · BE\n"
            f"{head}\n"
            f"Scratch after TP1 pullback"
            f"{day}"
        )
    if event == "TP2":
        return (
            f"TP2 HIT\n"
            f"{head}\n"
            f"+{pips:.0f}p · {money(gained)}\n"
            f"Still open → TP3"
            f"{day}"
        )
    if event in ("TP2_LOCK",):
        return (
            f"CLOSED · TP2\n"
            f"{head}\n"
            f"+{pips:.0f}p · {money(gained)}"
            f"{day}"
        )
    if event == "TP3":
        return (
            f"CLOSED · TP3\n"
            f"{head}\n"
            f"+{pips:.0f}p · {money(gained)}"
            f"{day}"
        )
    if event == "SL":
        return (
            f"CLOSED · SL\n"
            f"{head}\n"
            f"{pips:+.0f}p · {money(gained)}"
            f"{day}"
        )
    if event == "EXPIRED":
        return (
            f"EXPIRED\n"
            f"{head}\n"
            f"{pips:+.0f}p · {money(gained)}"
            f"{day}"
        )
    return (
        f"{event}\n"
        f"{head}\n"
        f"{pips:+.0f}p · {money(gained)}"
        f"{day}"
    )


def channel_event_message(sig, event, price):
    side, sym = sig["side"], sig.get("symbol") or SYMBOL
    pips = pips_between(side, sig["entry"], price, sym)
    label = pretty_symbol(sym)
    if event == "TP1":
        return (
            f"✅✅ <b>TAKE PROFIT HIT!</b> ✅✅\n"
            f"{side} {label}\n\n"
            f"✅ <b>TP1 HIT</b>\n"
            f"+{abs(pips):.0f} pips\n\n"
            f"Still running → TP2 / TP3\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"<b>{BRAND_NAME}</b>"
        )
    if event == "TP2":
        return (
            f"✅✅ <b>TAKE PROFIT HIT!</b> ✅✅\n"
            f"{side} {label}\n\n"
            f"✅ <b>TP2 HIT</b>\n"
            f"+{abs(pips):.0f} pips\n\n"
            f"Still running → TP3\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"<b>{BRAND_NAME}</b>"
        )
    if event in ("TP1_LOCK", "TP2_LOCK", "TP3"):
        return channel_closed_win_message(sig, pips)
    if event == "SL":
        # Emojis first (unlike win hype, which keeps emoji after the word).
        return (
            f"🚨🛑 <b>STOP LOSS HIT</b>\n"
            f"<b>SIGNAL CLOSED</b>\n"
            f"{pips:+.0f} pips\n\n"
            f"Trade closed\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"<b>{BRAND_NAME}</b>"
        )
    if event == "EXPIRED":
        return (
            f"⏱ Timed out — no TP3 / SL in time\n"
            f"{side} {label}\n"
            f"{pips:+.0f} pips\n\n"
            f"Signal closed\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"<b>{BRAND_NAME}</b>"
        )
    return (
        f"🔰 <b>{BRAND_NAME}</b>\n{side} {label}\n\n"
        f"📊 {event}\n"
        f"{pips:+.0f} pips\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"<b>{BRAND_NAME}</b>"
    )


# Back-compat aliases used elsewhere if any
signal_message = owner_signal_message
event_message = owner_event_message


def poll_telegram_commands(state):
    """Read Telegram chats and switch symbol when you send /btc /eth /gold."""
    global _tg_offset
    if not TOKEN:
        return
    params = {"timeout": 0, "allowed_updates": ["message"]}
    if _tg_offset is not None:
        params["offset"] = _tg_offset
    try:
        response = requests.get(
            f"https://api.telegram.org/bot{TOKEN}/getUpdates",
            params=params,
            timeout=20,
        )
        response.raise_for_status()
        updates = response.json().get("result", [])
    except requests.RequestException as exc:
        log.warning("Telegram getUpdates failed: %s", exc)
        return

    for update in updates:
        _tg_offset = update["update_id"] + 1
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        if str(chat.get("id", "")) != CHAT_ID:
            continue
        text = (message.get("text") or "").strip()
        if not text:
            continue
        cmd = text.split()[0].split("@")[0].lower()
        if cmd in ("/gold", "/xau", "/xauusd", "/btc", "/btcusd", "/eth", "/ethusd"):
            switch_symbol(state, cmd)
        elif cmd in ("/m1", "/1", "/tf1"):
            switch_timeframe(state, 1)
        elif cmd in ("/m5", "/5", "/tf5"):
            switch_timeframe(state, 5)
        elif cmd in ("/status", "/now"):
            status, detail = market_status()
            alts = open_alternatives()
            extra = ""
            if alts:
                extra = "\nAlso open: " + ", ".join(f"/{k} ({s})" for k, s, _ in alts)
            active = state.get("active")
            if active:
                age_m = (
                    pd.Timestamp.now(tz="UTC") - pd.Timestamp(active["time"])
                ).total_seconds() / 60
                lot = active.get("lot") or suggested_lot(active.get("grade"))
                tp3 = active.get("tp3", active.get("tp2"))
                active_txt = (
                    f"{active['side']} {active.get('symbol') or SYMBOL} "
                    f"{active.get('grade') or ''} from {fmt(active['entry'])}\n"
                    f"Lot {float(lot):.2f} · SL {fmt(active['sl'])} · "
                    f"TP1 {fmt(active['tp1'])} · TP2 {fmt(active['tp2'])} · TP3 {fmt(tp3)}\n"
                    f"Open {age_m:.0f} min · expires ~{expire_limit_hours():.1f}h · monitoring ON"
                )
            else:
                active_txt = "none"
            send(
                f"Watching {SYMBOL} · M{SIGNAL_TF_MIN}\n"
                f"Kronos next {PRED_LEN * SIGNAL_TF_MIN} min ({PRED_LEN} candles)\n"
                f"{status.upper()} — {detail}\n"
                f"Active signal: {active_txt}"
                f"{extra}\n\n{choice_menu()}"
            )
        elif cmd in ("/help", "/start", "/symbols", "/menu"):
            send(
                choice_menu()
                + "\n\nThe bot only texts a BUY/SELL when a clean setup appears. "
                f"It scans each new M{SIGNAL_TF_MIN} candle. "
                "BTC starts on /m1; gold and ETH on /m5. Send /status anytime.\n"
                "While a signal is open it still watches — it will only reverse "
                "if a stronger OPPOSITE grade shows up (close old + open new).\n"
                "Auto-trade (MT5 orders): /auto on|off — off by default. Needs XM MT5 on this PC."
            )
        elif cmd in ("/why", "/last"):
            last = state.get("last_skip") or f"No scan yet — waiting for the next closed M{SIGNAL_TF_MIN} candle."
            send(f"Last scan on {SYMBOL} M{SIGNAL_TF_MIN}:\n{last}")
        elif cmd in ("/stats", "/journal", "/db"):
            resolve_shadow_scans(state, force=True)
            send(stats_text(state=state, all_time=False))
        elif cmd in ("/statsall", "/allstats", "/statsfull"):
            resolve_shadow_scans(state, force=True)
            send(stats_text(state=state, all_time=True))
        elif cmd in ("/clearstats", "/statsreset", "/resetstats"):
            when = clear_stats_session()
            send(
                f"🧹 Session stats cleared\n"
                f"🕒 {_fmt_session_started(when)}\n\n"
                f"📊 /stats now starts empty from this point.\n"
                f"📈 /statsall still has the full history."
            )
        elif cmd in ("/clearpause", "/resumetrade", "/unpause"):
            state["cooldown_until"] = None
            state["streak_cooldown"] = False
            state["safe_mode_remaining"] = 0
            state["loss_streak_usd"] = 0.0
            state["loss_streak_n"] = 0
            save_state(state)
            send("▶️ Pause cleared — scanning normal again.")
        elif cmd in ("/agree", "/bands", "/agreeband"):
            resolve_shadow_scans(state, force=True)
            send(agree_report_text())
        elif cmd in ("/nearmiss", "/near", "/miss"):
            send(nearmiss_report_text())
        elif cmd in ("/trades", "/history", "/closed"):
            send(trades_report_text())
        elif cmd in ("/backtest", "/bt"):
            send(backtest_text())
        elif cmd in ("/autostatus", "/auto?"):
            send(
                autotrade.status_text()
                + f"\nMT5 connected: {'yes' if HAVE_MT5 else 'NO — run bot next to XM MT5'}"
            )
        elif cmd in ("/pnl", "/profit", "/pl"):
            send(autotrade.pnl_text())
        elif cmd in ("/resetdaily", "/pnlreset", "/resetday"):
            autotrade.reset_daily()
            send("Today's P/L reset to zero.\nAll-time is unchanged.\n\n" + autotrade.pnl_text())
        elif cmd in ("/resetallpnl", "/pnlresetall"):
            # Explicit command — wipes lifetime book too.
            autotrade.reset_all()
            send("Daily + all-time P/L wiped.\n\n" + autotrade.pnl_text())
        elif cmd in ("/news", "/calendar", "/econ"):
            blocked, ev = news_calendar.news_blocks_entries()
            upcoming = []
            try:
                for item in news_calendar.fetch_events(force=True)[:8]:
                    note = news_calendar.gold_impact_note(
                        item.get("title") or "", item.get("impact") or ""
                    )
                    upcoming.append(
                        f"· {(item.get('impact') or '?').upper()} {item.get('title')}\n"
                        f"  {item.get('time')}\n"
                        f"  → {note}"
                    )
            except Exception as exc:
                upcoming = [f"(fetch failed: {exc})"]
            send(
                f"USD news guard (admin DM only): "
                f"{'ON' if news_calendar.enabled() else 'OFF'}\n"
                f"Watch impact: {news_calendar.NEWS_IMPACT}\n"
                f"Block entries: {'yes' if news_calendar.NEWS_BLOCK_ENTRIES else 'no'} "
                f"({news_calendar.NEWS_BLOCK_BEFORE_MIN:.0f}m before → "
                f"{news_calendar.NEWS_BLOCK_AFTER_MIN:.0f}m after) "
                f"on {', '.join(sorted(news_calendar.NEWS_BLOCK_IMPACT)) or '—'}\n"
                f"Now withholding signals: "
                f"{'YES — ' + ((ev or {}).get('title') or '') if blocked else 'no'}\n\n"
                f"Upcoming:\n" + ("\n".join(upcoming) if upcoming else "(none)")
            )
        elif cmd == "/auto":
            parts = text.split()
            if len(parts) < 2 or parts[1].lower() not in ("on", "off", "1", "0", "status"):
                send(
                    "Usage:\n/auto on  — enable MT5 order placement\n"
                    "/auto off — signals only\n/autostatus · /pnl · /resetdaily\n\n"
                    + autotrade.status_text()
                )
            elif parts[1].lower() in ("status",):
                send(autotrade.status_text())
            else:
                on = parts[1].lower() in ("on", "1")
                if on and not HAVE_MT5:
                    send("Cannot enable auto-trade: MetaTrader is not connected.")
                else:
                    autotrade.set_enabled(on)
                    send(("Auto-trade ON." if on else "Auto-trade OFF (signals only).") + "\n" + autotrade.status_text())


# -------------------------------------------------------------------- state
STATE_KEY = f"state:{BOT_INSTANCE}"


def load_state():
    """The database copy wins so a Railway redeploy keeps the open signal."""
    raw = JOURNAL.get_state(STATE_KEY)
    if raw is None:
        try:
            with open(STATE_FILE, encoding="utf-8") as handle:
                raw = handle.read()
        except FileNotFoundError:
            raw = None
    try:
        state = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        state = None
    return state or {"active": None, "last_candle": None, "market_open": None, "symbol": SYMBOL}


def save_state(state):
    state["symbol"] = SYMBOL
    state["tf_min"] = SIGNAL_TF_MIN
    raw = json.dumps(state)
    JOURNAL.set_state(STATE_KEY, raw)
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as handle:
            handle.write(raw)
    except OSError:
        pass


# --------------------------------------------------------------------- loop
def step(state):
    poll_telegram_commands(state)
    try:
        # Owner DM only — never posts news to the VIP channel.
        news_calendar.poll(state, send)
    except Exception as news_exc:
        log.debug("news poll failed: %s", news_exc)
    ensure_mt5()
    market_open = sync_market_status(state)
    # Shadow settlement can wait; an open gold trade cannot.
    if not state.get("active"):
        resolve_shadow_scans(state)

    sig = state.get("active")
    if sig:
        # Leftover from a prior symbol — close it properly (do not silent-drop).
        if sig.get("symbol") and sig["symbol"] != SYMBOL:
            cancel_active_trade(state, f"symbol is now {SYMBOL}")
            save_state(state)
            return
        sig.setdefault(
            "start", (pd.Timestamp(sig["time"]).floor("min") + pd.Timedelta(minutes=1)).isoformat()
        )
        try:
            events = []
            # 1) Live tick first — fire the moment price tags TP/SL (no wait for M1 close).
            try:
                bid, ask = latest_price()
                events = advance_on_tick(sig, bid, ask)
                last_px = (float(bid) + float(ask)) / 2.0
            except Exception as tick_exc:
                log.debug("live tick watch failed: %s", tick_exc)
                bid = ask = last_px = None

            # 2) Also walk M1 candles (fills gaps if a poll was missed).
            if sig.get("status") != "closed":
                try:
                    m1 = get_candles(1, 120)
                    more = advance_trade(sig, m1)
                    for ev in more:
                        if ev not in events:
                            events.append(ev)
                    if last_px is None and len(m1):
                        last_px = float(m1["close"].iloc[-1])
                except Exception as m1_exc:
                    log.debug("M1 watch failed: %s", m1_exc)

            if last_px is not None and sig.get("status") != "closed":
                update_excursion(sig, last_px, last_px)

            if events:
                for event in events:
                    price = event_report_price(sig, event)
                    snap = excursion_snapshot(sig, price)
                    note = None
                    if event == "SL":
                        note = (
                            f"SL near-miss: peak was {snap.get('peak_pips_to_tp1')} pips from TP1, "
                            f"closed {snap.get('pips_from_tp1')} pips short of TP1, "
                            f"MFE {snap.get('mfe_pips')} / MAE {snap.get('mae_pips')} pips"
                        )
                    # Broker SL trail after TP1/TP2; force-close when the signal ends.
                    if sig.get("mt5_ticket") and autotrade.is_enabled() and HAVE_MT5:
                        if event in ("TP1", "TP2") and sig.get("sl_locked"):
                            mod = autotrade.modify_sl_tp(
                                mt5,
                                symbol=sig.get("symbol") or SYMBOL,
                                ticket=sig.get("mt5_ticket"),
                                sl=sig["sl"],
                                tp=sig.get("tp3", sig.get("tp2")),
                            )
                            if not mod.get("ok") and not mod.get("skipped"):
                                send(f"Auto SL update failed: {mod.get('error')}")
                        if event in ("SL", "TP3", "TP1_LOCK", "TP2_LOCK", "BE"):
                            # Broker may already have closed; close if still open.
                            autotrade.close_position(
                                mt5,
                                symbol=sig.get("symbol") or SYMBOL,
                                ticket=sig.get("mt5_ticket"),
                                reason=event,
                            )
                    send_event_alert(sig, event, price)
                    JOURNAL.trade_event(
                        sig.get("id"), event, price, sl=sig["sl"],
                        extras={**snap, "note": note},
                    )
            elif last_px is not None:
                to_tp1 = abs(sig["tp1"] - last_px) / POINT
                to_sl = abs(sig["sl"] - last_px) / POINT
                log.info(
                    "watching %s %s entry=%s last=%s | %.0f pts to TP1 · %.0f pts to SL · "
                    "MFE %.0f MAE %.0f · age %.0f min",
                    sig["side"],
                    sig.get("symbol") or SYMBOL,
                    fmt(sig["entry"]),
                    fmt(last_px),
                    to_tp1,
                    to_sl,
                    float(sig.get("mfe_pips") or 0),
                    float(sig.get("mae_pips") or 0),
                    (pd.Timestamp.now(tz="UTC") - pd.Timestamp(sig["time"])).total_seconds() / 60,
                )
        except Exception as exc:
            log.warning("Could not check TP/SL while market status=%s: %s", market_open, exc)
        age_h = (pd.Timestamp.now(tz="UTC") - pd.Timestamp(sig["time"])).total_seconds() / 3600
        limit_h = expire_limit_hours()
        if sig["status"] != "closed" and age_h > limit_h:
            bid, ask = (None, None)
            try:
                bid, ask = latest_price()
            except Exception:
                pass
            mark = (bid if sig["side"] == "BUY" else ask) or sig["entry"]
            if sig.get("mt5_ticket") and autotrade.is_enabled() and HAVE_MT5:
                closed_at = autotrade.close_position(
                    mt5,
                    symbol=sig.get("symbol") or SYMBOL,
                    ticket=sig.get("mt5_ticket"),
                    reason="EXPIRED",
                )
                if closed_at.get("ok") and closed_at.get("price"):
                    mark = float(closed_at["price"])
            # Once TP1/TP2 is tagged the stop is locked — expire must bank that
            # lock, not mark-to-market back through the scratched runner.
            if sig.get("tp2_hit"):
                lock_ev, lock_px = "TP2_LOCK", float(sig["tp2"])
            elif sig.get("tp1_hit"):
                lock_ev, lock_px = "TP1_LOCK", float(sig["tp1"])
            else:
                lock_ev, lock_px = "EXPIRED", float(mark)
            send_event_alert(sig, lock_ev, lock_px)
            JOURNAL.trade_event(sig.get("id"), lock_ev, lock_px)
            sig.update(status="closed", exit_reason=lock_ev, exit=lock_px)
        if sig["status"] == "closed":
            outcome = "EXPIRED" if sig.get("exit_reason") == "EXPIRED" else outcome_of(sig)
            exit_px = float(sig["exit"])
            realized = pnl_usd(
                sig["entry"], exit_px, sig["side"], lot_of(sig), sig.get("symbol") or SYMBOL
            )
            if sig.get("mt5_ticket") and outcome not in ("EXPIRED",):
                # Ensure broker position is flat if price logic closed the signal.
                if autotrade.is_enabled() and HAVE_MT5:
                    closed_at = autotrade.close_position(
                        mt5,
                        symbol=sig.get("symbol") or SYMBOL,
                        ticket=sig.get("mt5_ticket"),
                        reason=outcome,
                    )
                    if closed_at.get("ok") and closed_at.get("pnl") is not None:
                        realized = float(closed_at["pnl"])
            JOURNAL.close_trade(
                sig.get("id"),
                outcome,
                points_between(sig["side"], sig["entry"], exit_px),
                realized,
                extras=excursion_snapshot(sig, exit_px),
            )
            autotrade.record_realized_pnl(realized, source=outcome)
            apply_post_close_cooldown(state, outcome, realized)
            state["active"] = None
            maybe_tune_from_journal()
        save_state(state)
        # Keep scanning while a trade is open so a stronger OPPOSITE can reverse it.
        if not market_open:
            return
        cool = state.get("cooldown_until")
        cooling = bool(cool and pd.Timestamp.now(tz="UTC") < pd.Timestamp(cool))
        if state.get("active") and not cooling:
            scan(state, allow_entry=False, allow_reverse=True)
        return

    if not market_open:
        maybe_heartbeat(state, "Market closed for this symbol — not scanning entries.")
        return

    cool = state.get("cooldown_until")
    cooling = bool(cool and pd.Timestamp.now(tz="UTC") < pd.Timestamp(cool))
    news_block, news_ev = news_calendar.news_blocks_entries()
    if news_block and not state.get("news_block_notified"):
        title = (news_ev or {}).get("title") or "USD release"
        when = (news_ev or {}).get("time") or ""
        send(
            f"⏸ News pause — no new entries\n"
            f"{title}\n"
            f"{when}\n"
            f"High-impact window active (before/after print)."
        )
        state["news_block_notified"] = True
        save_state(state)
    if not news_block and state.get("news_block_notified"):
        state["news_block_notified"] = False
        save_state(state)
    goal_hit = daily_pip_goal_hit()
    if goal_hit and not state.get("daily_goal_notified"):
        pips, n, _ = today_closed_pip_pnl()
        send(
            f"🎯 Daily pip goal hit\n"
            f"{pips:+.0f} pips today ({n} trades)\n"
            f"Target {DAILY_PIP_TARGET_MIN:.0f}–{DAILY_PIP_TARGET_MAX:.0f}\n"
            f"No new entries until tomorrow UTC."
        )
        state["daily_goal_notified"] = True
        save_state(state)
    if not goal_hit and state.get("daily_goal_notified"):
        # New UTC day (or goal no longer hit after /clearstats edge cases).
        state["daily_goal_notified"] = False
        save_state(state)
    utc_day = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d")
    prev_loss_day = state.get("daily_loss_stop_day")
    if prev_loss_day != utc_day:
        # Real rollover from a previous stamped day → clear. First stamp / migrate → keep latch.
        if prev_loss_day is not None:
            state["daily_loss_stop_notified"] = False
        state["daily_loss_stop_day"] = utc_day
        save_state(state)
    loss_stop, loss_pips = daily_loss_stop_hit()
    if loss_stop and not state.get("daily_loss_stop_notified"):
        send(
            f"🛑 Daily loss stop\n"
            f"{loss_pips:+.0f} pips today ≤ {DAILY_PIP_LOSS_STOP:.0f}\n"
            f"No new entries until tomorrow UTC.\n"
            f"Sitting out — resume next UTC day."
        )
        state["daily_loss_stop_notified"] = True
        state["daily_loss_stop_day"] = utc_day
        save_state(state)
    # Latch: once fired today, stay flat even if stop threshold is raised mid-day.
    if state.get("daily_loss_stop_notified") and state.get("daily_loss_stop_day") == utc_day:
        loss_stop = True
    allow_entry = not cooling and not news_block and not goal_hit and not loss_stop
    scan(state, allow_entry=allow_entry, allow_reverse=False)


def build_and_send_signal(state, a, reason, scan_id, preface=None):
    """Create levels, journal the trade, alert owner + channel, set active."""
    side = a["side"]
    bid, ask = latest_price()
    entry = ask if side == "BUY" else bid
    now = pd.Timestamp.now(tz="UTC")
    grade = a["grade"]
    risk_tier = a.get("risk_tier") or "normal"
    lot = suggested_lot(grade, risk_tier)
    level_pts = dict(a)
    level_pts["sl_points"] = sl_points_for(
        entry,
        adverse_pts=a.get("adverse_pts") or 0.0,
        lot=lot,
        symbol=SYMBOL,
    )
    catchup_hold_tp2 = False
    if is_gold():
        tp_src = max(
            abs(float(a.get("move") or 0)),
            abs(float(a.get("end_pts") or 0)),
            float(level_pts.get("tp2_points") or 0),
            float(level_pts["sl_points"]),
        )
        tp2_r = tp3_r = None
        catchup_note = None
        behind, pips_now = behind_daily_pip_floor()
        # Behind 300: always try hold→TP2 on quality setups (even if day is red).
        # catchup_allowed() only gates oversized R-stretch / dig entries — not winner
        # management. Under v3 restore, requiring green-day here left winners at TP1
        # after one SL and blocked the climb back to 300–500.
        if behind and side in ("BUY", "SELL") and DAILY_PIP_CATCHUP_HOLD_TP2:
            sheat = side_heat_map()
            side_ok = not (sheat.get(side) or {}).get("cold")
            try:
                st_i = int(a.get("streak") or 0)
            except (TypeError, ValueError):
                st_i = 0
            strong = _goal_keep_quality_ok(
                score=a.get("gold_score"), streak=a.get("streak")
            )
            if side_ok and (grade == "GUARANTEED" or st_i >= 2):
                catchup_hold_tp2 = True
            # Stretch TP R only while day still non-negative (don't widen while digging).
            if (
                not GOLD_FIXED_PIPS
                and catchup_allowed()
                and side_ok
                and (grade == "GUARANTEED" or strong)
            ):
                tp2_r = DAILY_PIP_CATCHUP_TP2_R
                tp3_r = DAILY_PIP_CATCHUP_TP3_R
            hold = " · hold→TP2 (BE after TP1)" if catchup_hold_tp2 else ""
            if GOLD_FIXED_PIPS:
                catchup_note = (
                    f"behind goal {pips_now:+.0f}/{DAILY_PIP_TARGET_MIN:.0f} · "
                    f"fixed book −{GOLD_SL_PIPS:.0f}/+{GOLD_TP1_PIPS:.0f}/"
                    f"+{GOLD_TP2_PIPS:.0f}/+{GOLD_TP3_PIPS:.0f}{hold}"
                )
            elif tp2_r is not None:
                catchup_note = (
                    f"catch-up TP R×{tp2_r:.1f}/×{tp3_r:.1f}{hold} "
                    f"(behind {pips_now:+.0f}/{DAILY_PIP_TARGET_MIN:.0f})"
                )
            elif hold:
                catchup_note = (
                    f"behind goal {pips_now:+.0f}/{DAILY_PIP_TARGET_MIN:.0f}{hold}"
                )
        tp1, tp2, tp3 = gold_tp_points(
            level_pts["sl_points"], tp_src, tp2_r=tp2_r, tp3_r=tp3_r
        )
        level_pts["tp1_points"], level_pts["tp2_points"], level_pts["tp3_points"] = tp1, tp2, tp3
        if catchup_note:
            reason = f"{reason} | {catchup_note}"
    else:
        if level_pts["tp2_points"] < level_pts["sl_points"]:
            level_pts["tp2_points"] = level_pts["sl_points"]
            level_pts["tp1_points"] = max(level_pts["tp1_points"], level_pts["sl_points"] * 0.5)
        level_pts["tp3_points"] = max(
            float(level_pts.get("tp3_points") or 0),
            level_pts["tp2_points"] * 1.5,
            level_pts["tp2_points"] + level_pts["tp1_points"],
        )
    levels = make_levels(side, entry, level_pts)
    # Fresh quote — abort if price already ate the SL (stops same-minute entry+SL spam).
    try:
        bid2, ask2 = latest_price()
    except Exception:
        bid2, ask2 = bid, ask
    ok, why = live_entry_still_valid(side, entry, levels["sl"], bid2, ask2)
    if not ok:
        state["last_skip"] = f"{reason} | ABORT SEND: {why}"
        log.info("abort send %s %s: %s", side, grade, why)
        send(
            f"⏭ Skipped send — live price already against the setup\n"
            f"{side} {pretty_symbol(SYMBOL)} {grade}\n"
            f"{why}"
        )
        return None
    entry = ask2 if side == "BUY" else bid2
    levels = make_levels(side, entry, level_pts)
    sig = {
        "side": side,
        "entry": entry,
        **levels,
        "time": now.isoformat(),
        "start": (now.floor("min") + pd.Timedelta(minutes=1)).isoformat(),
        "status": "open",
        "tp1_hit": False,
        "tp2_hit": False,
        "sl_locked": False,
        "catchup_hold_tp2": bool(catchup_hold_tp2),
        "catchup_be": False,
        "reason": reason,
        "symbol": SYMBOL,
        "grade": grade,
        "lot": lot,
        "agree": a["agree"],
        "rr": a["rr"],
        "gold_band": a.get("gold_band"),
        "risk_tier": risk_tier,
        "scan_id": scan_id,
        "streak": a.get("streak"),
        "with_it": a.get("with_it"),
        "pred_n": a.get("pred_n"),
        "end_pts": a.get("end_pts"),
        "adverse_pts": a.get("adverse_pts"),
        "gold_score": a.get("gold_score"),
        "candle_note": a.get("candle_note"),
        "adapt_note": (a.get("adapt_note") or "").strip() or None,
    }
    JOURNAL.open_trade(sig)
    if preface:
        # Owner DM only — channel already got the "close old" notice on reverse.
        send(preface)
    send_signal_alert(sig)
    if autotrade.is_enabled():
        if not HAVE_MT5:
            send("Auto-trade ON but MT5 is offline — signal sent, no order placed.")
        else:
            final_tp = sig.get("tp3", sig.get("tp2"))
            placed = autotrade.open_market(
                mt5,
                symbol=SYMBOL,
                side=side,
                lot=lot,
                sl=sig["sl"],
                tp=final_tp,
            )
            if placed.get("ok"):
                sig["mt5_ticket"] = placed["ticket"]
                sig["entry"] = float(placed.get("price") or sig["entry"])
                sig["lot"] = float(placed.get("lot") or lot)
                send(
                    f"AUTO ORDER filled\n"
                    f"{side} {pretty_symbol(SYMBOL)} {sig['lot']:.2f} lot\n"
                    f"Ticket {sig['mt5_ticket']} @ {fmt(sig['entry'])}\n"
                    f"SL {fmt(sig['sl'])} · TP {fmt(final_tp)} (broker TP3)"
                )
            else:
                send(f"AUTO ORDER failed — trade the signal manually.\n{placed.get('error')}")
    state["active"] = sig
    state["last_heartbeat"] = now.isoformat()
    return sig


def scan(state, allow_entry, allow_reverse=False):
    """
    Forecast each new closed candle and record it in the scans table.
    Sends when allow_entry, or reverses an open trade on a stronger opposite.
    """
    df = get_candles(SIGNAL_TF_MIN, LOOKBACK + 5)
    age = _candle_age_seconds(df)
    if is_gold() and age > 20 * 60:
        skip = f"gold candles stale {int(age // 60)} min — waiting for live XAUUSD bars"
        log.warning("scan paused: %s", skip)
        state["last_skip"] = skip
        save_state(state)
        return
    closed_time = str(pd.Timestamp(df["time"].iloc[-2]))
    if closed_time == state.get("last_candle"):
        maybe_heartbeat(
            state,
            f"Still watching {SYMBOL} M{SIGNAL_TF_MIN}. "
            f"Waiting for the next candle close.\n"
            f"Last scan: {state.get('last_skip') or 'none yet'}",
        )
        return

    try:
        last_close, pred, candle_time, last_candle = forecast_guarded(df)
    except RuntimeError as exc:
        # Yahoo M1 short history used to spam ERROR every 15s — wait quietly.
        log.warning("scan paused: %s", exc)
        state["last_skip"] = str(exc)
        save_state(state)
        return
    state["last_candle"] = str(candle_time)
    a = analyze(last_close, pred, last_candle)
    adapt_note = daily_pip_goal_block(a) if a else None
    reason = a["reason"] if a else "Kronos forecast is flat"
    if adapt_note:
        skip_txt = (a.get("skip_reason") or "") if a else ""
        # Avoid "SKIP: x | SKIP: x" when analyze already stamped skip_reason into reason.
        if a.get("grade"):
            reason += f" | {adapt_note}"
        elif skip_txt and skip_txt in reason:
            if adapt_note != skip_txt and adapt_note not in reason:
                reason += f" | {adapt_note}"
        else:
            reason += f" | SKIP: {skip_txt or adapt_note}"
    active = state.get("active")
    reverse = bool(
        a and a.get("grade") and active and allow_reverse and should_reverse(active, a)
    )
    taken = bool(a and a.get("grade") and (allow_entry or reverse))
    if a and a.get("grade") and not taken:
        reason += " (not sent: trade open or cooldown)"
    if reverse:
        reason += " | REVERSE stronger opposite"
    log.info("judge %s | %s", a["side"] if taken else "SKIP", reason)
    state["last_skip"] = reason
    scan_id = None
    if a:
        # Shadow copy priced at the candle close, so taken and skipped setups compare fairly.
        scan_id = JOURNAL.record_scan(scan_row(a, last_close, candle_time, "live", taken=taken))
    if taken:
        preface = None
        if reverse and active:
            old_side = active["side"]
            cancel_active_trade(
                state,
                reason=(
                    f"stronger opposite {a['grade']} {a['side']} "
                    f"(agree {float(a.get('agree') or 0):.0%} vs {float(active.get('agree') or 0):.0%})"
                ),
                channel_reason=f"stronger opposite {a['grade']} {a['side']}",
                outcome="REVERSED",
                notify_channel=True,
            )
            preface = (
                f"⚠️ REVERSE\n"
                f"Close the open {old_side} — stronger {a['side']} {a['grade']} replacing it.\n"
                f"New signal follows."
            )
        built = build_and_send_signal(state, a, reason, scan_id, preface=preface)
        if built is None and a:
            # Live-price abort — mark scan as not taken for honesty.
            try:
                JOURNAL.safe(
                    "UPDATE scans SET taken=%s WHERE id=%s",
                    (False, scan_id),
                )
            except Exception:
                pass
    # Skips stay in logs only — no Telegram spam every M5 candle.
    save_state(state)


def maybe_heartbeat(state, text):
    """Occasional 'still alive' ping so Telegram does not look frozen."""
    if HEARTBEAT_MINUTES <= 0:
        return
    now = pd.Timestamp.now(tz="UTC")
    last = state.get("last_heartbeat")
    if last:
        age_m = (now - pd.Timestamp(last)).total_seconds() / 60
        if age_m < HEARTBEAT_MINUTES:
            return
    send(f"Still online — searching\n{text}")
    state["last_heartbeat"] = now.isoformat()
    save_state(state)


def main():
    global SYMBOL
    if not TOKEN or not CHAT_ID:
        sys.exit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first.")
    try:
        JOURNAL.connect()
        journal_note = JOURNAL.describe()
    except Exception as exc:
        log.error("Journal connect failed (%s): %s", JOURNAL.describe(), exc)
        journal_note = f"{JOURNAL.describe()} — NOT CONNECTED, check DATABASE_URL"
    autotrade.bind_persist(JOURNAL.set_state)
    try:
        autotrade.load_books(JOURNAL.get_state(autotrade.PNL_STATE_KEY))
    except Exception as exc:
        log.warning("P/L books load failed: %s", exc)
    load_kronos()
    state = load_state()
    if state.get("symbol"):
        SYMBOL = str(state["symbol"]).upper()
    # Restore chart TF: saved state wins, else BTC→M1 / others→env default.
    if state.get("tf_min") in (1, 5):
        apply_timeframe(state["tf_min"], state)
    elif is_btc():
        apply_timeframe(1, state)
    ensure_mt5(force_symbol=True)
    source = (
        f"MT5/{BROKER} ({SYMBOL})"
        if HAVE_MT5
        else f"Yahoo {yahoo_ticker()} (not {BROKER.upper()} live prices)"
    )
    status, detail = market_status()
    active = state.get("active")
    resumed = f"Resumed open {active['side']} from {fmt(active['entry'])}\n" if active else ""
    deploy = (
        (os.getenv("RAILWAY_GIT_COMMIT_SHA") or os.getenv("GITHUB_SHA") or "")[:7]
        or "local"
    )
    state["deploy_sha"] = deploy
    save_state(state)
    goal_line = ""
    if is_gold() and DAILY_PIP_GOAL:
        day_pips, day_n, _ = today_closed_pip_pnl()
        if GOLD_V4:
            sec = (
                f"SAFE after GUAR ≥+{GOLD_V5_SAFE_UNLOCK_PIPS:.0f}p today"
                if GOLD_V5_PRIMARY_ONLY
                else f"SAFE streaks {sorted(GOLD_V4_SECONDARY_STREAKS)}"
            )
            asia = " · Asia 00-06 off" if GOLD_V5_SKIP_ASIA else ""
            grade_line = (
                f"Gold v5: streak {GOLD_V4_PRIMARY_STREAK}=GUAR · {sec}{asia}\n"
                f"Book: SL {GOLD_SL_PIPS:.0f} / TP {GOLD_TP1_PIPS:.0f}-"
                f"{GOLD_TP2_PIPS:.0f}-{GOLD_TP3_PIPS:.0f} · "
                f"loss stop {DAILY_PIP_LOSS_STOP:.0f}\n"
            )
        elif GOLD_GRADE_V6:
            asia = " · Asia ALL off" if GOLD_SKIP_ASIA_ALL else ""
            late = " · late 22–23 off" if GOLD_SKIP_LATE else ""
            grade_line = (
                f"Gold v6: SAFE=st3 · GUAR=st4 · agree≥{GOLD_V6_MIN_AGREE:.0%}"
                f"{asia}{late}\n"
                f"Book: SL $5 / TP $5-$10-$15 · loss stop {DAILY_PIP_LOSS_STOP:.0f}\n"
            )
        else:
            asia = (
                " · Asia ALL off"
                if GOLD_SKIP_ASIA_ALL
                else (" · Asia SAFE off" if GOLD_SKIP_ASIA_SAFE else "")
            )
            late = " · late 22–23 off" if GOLD_SKIP_LATE else ""
            grade_line = (
                f"Gold v3 RESTORED: score SAFE≥{GOLD_SCORE_SAFE} "
                f"(st {GOLD_MIN_STREAK}–{GOLD_MAX_STREAK}) · "
                f"GUAR≥{GOLD_SCORE_GUARANTEED}"
                f"{asia}{late}\n"
                f"Fixed-pip v4/v5 OFF · loss stop {DAILY_PIP_LOSS_STOP:.0f}\n"
            )
        lock_note = (
            f" · lock@{DAILY_PIP_TARGET_MIN:.0f}"
            if DAILY_PIP_LOCK_AT_MIN
            else f" · hunt to {DAILY_PIP_TARGET_MAX:.0f}"
        )
        goal_line = (
            f"Daily pip goal: {DAILY_PIP_TARGET_MIN:.0f}–{DAILY_PIP_TARGET_MAX:.0f}"
            f"{lock_note} (today {day_pips:+.0f} / {day_n})\n"
            f"{grade_line}"
            f"Adaptive side {'ON' if ADAPTIVE_SIDE else 'OFF'} · "
            f"loss stop {DAILY_PIP_LOSS_STOP:.0f}\n"
            f"Build: {deploy}\n"
        )
    send(
        f"Signal bot started — signal alerts ON\n"
        f"Auto-trade: {'ON' if autotrade.is_enabled() else 'OFF'} "
        f"(/auto on|off) · {autotrade.status_text().splitlines()[1]}\n"
        f"Broker profile: {BROKER.upper()}\n"
        f"Watching: {SYMBOL}\n"
        f"Data: {source}\n"
        f"Chart: M{SIGNAL_TF_MIN}\n"
        f"Brain: Kronos-{KRONOS_SIZE}, next {PRED_LEN * SIGNAL_TF_MIN} min\n"
        f"Journal: {journal_note}\n"
        f"{goal_line}"
        f"{resumed}"
        f"{status.upper()} — {detail}\n\n"
        f"Entries are labeled RISKY / SAFE / GUARANTEED (confidence only).\n"
        f"Private DM = detailed + suggested lot. "
        f"Channel = VIP ET card{' ON' if CHANNEL_ID else ' (set TELEGRAM_CHANNEL_ID)'}.\n"
        f"News guard = withhold entries around USD prints"
        f"{' ON' if news_calendar.enabled() else ' OFF'} (admin DM only · /news).\n"
        f"Only entries and trade updates go to the VIP channel.\n\n"
        f"{choice_menu()}"
    )
    state["market_open"] = None  # force a fresh open/closed notice after start
    while True:
        try:
            step(state)
        except Exception as exc:
            log.exception("step failed: %s", exc)
        # Faster loop while a signal is live so TP/SL alerts are near-instant.
        sleep_s = WATCH_POLL_SECONDS if state.get("active") else POLL_SECONDS
        time.sleep(sleep_s)


if __name__ == "__main__":
    main()
