"""
MT5 auto-execution helpers for the signal bot.

Disabled unless AUTO_TRADE=1 (or toggled on via Telegram /auto on).
Places market orders with broker SL + final TP; never runs without MetaTrader.

Also keeps daily + all-time realized P/L (signals and auto-trades).
Daily counters auto-roll at midnight local; /resetdaily zeros today only.
"""
from __future__ import annotations

import json
import logging
import math
import os
from datetime import date, datetime, timezone

log = logging.getLogger("signal-bot.autotrade")

AUTO_TRADE_ENV = os.getenv("AUTO_TRADE", "0").strip() not in ("0", "false", "False", "no")
AUTO_TRADE_MAX_LOT = float(os.getenv("AUTO_TRADE_MAX_LOT", "0.05"))
AUTO_TRADE_MAX_DAILY_LOSS_USD = float(os.getenv("AUTO_TRADE_MAX_DAILY_LOSS_USD", "50"))
# 0 = no daily profit stop. >0 stops new entries after today's net hits this.
AUTO_TRADE_MAX_DAILY_PROFIT_USD = float(os.getenv("AUTO_TRADE_MAX_DAILY_PROFIT_USD", "0"))
AUTO_TRADE_MAGIC = int(os.getenv("AUTO_TRADE_MAGIC", "20261207"))
AUTO_TRADE_DEVIATION = int(os.getenv("AUTO_TRADE_DEVIATION", "30"))
AUTO_TRADE_COMMENT = os.getenv("AUTO_TRADE_COMMENT", "VIP-ET").strip() or "VIP-ET"
PNL_STATE_KEY = os.getenv("PNL_STATE_KEY", "pnl:main")

# Runtime toggle (Telegram /auto on|off). None = follow AUTO_TRADE env.
_runtime_enabled = None
_persist_fn = None  # set by bot → JOURNAL.set_state

_books = {
    "daily": {
        "day": None,
        "net": 0.0,
        "profit": 0.0,  # sum of winning closes
        "loss": 0.0,  # sum of losing closes (negative total)
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "reset_at": None,
    },
    "all": {
        "net": 0.0,
        "profit": 0.0,
        "loss": 0.0,
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "since": None,
    },
}


def bind_persist(save_fn):
    """save_fn(key, json_str) — usually JOURNAL.set_state."""
    global _persist_fn
    _persist_fn = save_fn


def is_enabled():
    if _runtime_enabled is not None:
        return bool(_runtime_enabled)
    return AUTO_TRADE_ENV


def set_enabled(on: bool):
    global _runtime_enabled
    _runtime_enabled = bool(on)
    return is_enabled()


def _today():
    return date.today().isoformat()


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _empty_daily(day=None):
    return {
        "day": day or _today(),
        "net": 0.0,
        "profit": 0.0,
        "loss": 0.0,
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "reset_at": _now_iso(),
    }


def _roll_daily_if_needed():
    day = _today()
    if _books["daily"].get("day") != day:
        _books["daily"] = _empty_daily(day)
        _save_books()


def _save_books():
    if not _persist_fn:
        return
    try:
        _persist_fn(PNL_STATE_KEY, json.dumps(_books))
    except Exception as exc:
        log.warning("Could not persist P/L books: %s", exc)


def load_books(raw):
    """Restore from JOURNAL.get_state(PNL_STATE_KEY)."""
    global _books
    if not raw:
        _books["daily"] = _empty_daily()
        if not _books["all"].get("since"):
            _books["all"]["since"] = _now_iso()
        return
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, json.JSONDecodeError):
        return
    if isinstance(data, dict):
        if isinstance(data.get("daily"), dict):
            _books["daily"].update(data["daily"])
        if isinstance(data.get("all"), dict):
            _books["all"].update(data["all"])
    _roll_daily_if_needed()


def record_realized_pnl(usd: float, source="close"):
    """Add a closed trade's $ result to daily + all-time books."""
    _roll_daily_if_needed()
    usd = float(usd or 0.0)
    for book in (_books["daily"], _books["all"]):
        book["net"] = float(book.get("net") or 0.0) + usd
        book["trades"] = int(book.get("trades") or 0) + 1
        if usd > 0:
            book["profit"] = float(book.get("profit") or 0.0) + usd
            book["wins"] = int(book.get("wins") or 0) + 1
        elif usd < 0:
            book["loss"] = float(book.get("loss") or 0.0) + usd
            book["losses"] = int(book.get("losses") or 0) + 1
    if not _books["all"].get("since"):
        _books["all"]["since"] = _now_iso()
    _save_books()
    log.info(
        "P/L %s %+.2f → day net %+.2f · all %+.2f",
        source,
        usd,
        _books["daily"]["net"],
        _books["all"]["net"],
    )


def reset_daily():
    """Zero today's counters only. All-time is untouched."""
    _books["daily"] = _empty_daily()
    _save_books()
    return _books["daily"]


def reset_all():
    """Zero daily + all-time (manual wipe)."""
    _books["daily"] = _empty_daily()
    _books["all"] = {
        "net": 0.0,
        "profit": 0.0,
        "loss": 0.0,
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "since": _now_iso(),
    }
    _save_books()
    return _books


def daily_net():
    _roll_daily_if_needed()
    return float(_books["daily"].get("net") or 0.0)


def daily_loss_blocked():
    return daily_net() <= -abs(AUTO_TRADE_MAX_DAILY_LOSS_USD)


def daily_profit_blocked():
    if AUTO_TRADE_MAX_DAILY_PROFIT_USD <= 0:
        return False
    return daily_net() >= abs(AUTO_TRADE_MAX_DAILY_PROFIT_USD)


def entry_blocked_reason():
    """None if new auto entries are allowed; else a short reason."""
    if daily_loss_blocked():
        return f"daily loss cap hit (${AUTO_TRADE_MAX_DAILY_LOSS_USD:.0f})"
    if daily_profit_blocked():
        return f"daily profit target hit (${AUTO_TRADE_MAX_DAILY_PROFIT_USD:.0f})"
    return None


def _fmt_book(label, book):
    trades = int(book.get("trades") or 0)
    wins = int(book.get("wins") or 0)
    losses = int(book.get("losses") or 0)
    wr = (100.0 * wins / trades) if trades else 0.0
    lines = [
        f"{label}",
        f"  Net {float(book.get('net') or 0):+.2f}  ·  "
        f"profit {float(book.get('profit') or 0):+.2f}  ·  "
        f"loss {float(book.get('loss') or 0):+.2f}",
        f"  Trades {trades} ({wins}W / {losses}L) · win {wr:.0f}%",
    ]
    return "\n".join(lines)


def pnl_text():
    _roll_daily_if_needed()
    d = _books["daily"]
    a = _books["all"]
    profit_cap = (
        f"${AUTO_TRADE_MAX_DAILY_PROFIT_USD:.0f}"
        if AUTO_TRADE_MAX_DAILY_PROFIT_USD > 0
        else "off"
    )
    return (
        f"P/L tracker\n"
        f"Day {d.get('day')} (resets at midnight · /resetdaily anytime)\n"
        f"{_fmt_book('Today', d)}\n"
        f"{_fmt_book('All-time', a)}\n"
        f"Caps: loss ${AUTO_TRADE_MAX_DAILY_LOSS_USD:.0f} · profit target {profit_cap}\n"
        f"All-time since: {str(a.get('since') or '—')[:19]}"
    )


def status_text():
    src = "telegram" if _runtime_enabled is not None else "env"
    block = entry_blocked_reason()
    block_line = f"\nEntries blocked: {block}" if block else ""
    return (
        f"Auto-trade: {'ON' if is_enabled() else 'OFF'} ({src})\n"
        f"Max lot {AUTO_TRADE_MAX_LOT:.2f} · "
        f"daily loss ${AUTO_TRADE_MAX_DAILY_LOSS_USD:.0f} · "
        f"daily profit target "
        f"{('$' + str(int(AUTO_TRADE_MAX_DAILY_PROFIT_USD))) if AUTO_TRADE_MAX_DAILY_PROFIT_USD > 0 else 'off'}\n"
        f"Magic {AUTO_TRADE_MAGIC} · comment {AUTO_TRADE_COMMENT}\n"
        f"Today net: ${daily_net():+.2f} · all-time ${float(_books['all'].get('net') or 0):+.2f}"
        f"{block_line}\n"
        f"Details: /pnl · reset today: /resetdaily"
    )


def _round_lot(lot, info):
    step = float(getattr(info, "volume_step", 0.01) or 0.01)
    vmin = float(getattr(info, "volume_min", 0.01) or 0.01)
    vmax = float(getattr(info, "volume_max", 100) or 100)
    lot = max(vmin, min(float(lot), vmax, AUTO_TRADE_MAX_LOT))
    if step <= 0:
        return lot
    steps = math.floor(lot / step + 1e-9)
    lot = max(vmin, steps * step)
    # Avoid float dust (0.0300000004).
    decimals = max(0, min(8, int(round(-math.log10(step))) if step < 1 else 0))
    return round(lot, decimals)


def _round_price(price, info):
    digits = int(getattr(info, "digits", 2) or 2)
    return round(float(price), digits)


def _filling_mode(info):
    """Pick a fill mode the symbol accepts."""
    try:
        import MetaTrader5 as mt5
    except ImportError:
        return None
    masking = int(getattr(info, "filling_mode", 0) or 0)
    # SYMBOL_FILLING_IOC = 1, FOK = 2, RETURN = 4 (bit flags vary by build)
    for mode in (
        getattr(mt5, "ORDER_FILLING_IOC", 1),
        getattr(mt5, "ORDER_FILLING_FOK", 0),
        getattr(mt5, "ORDER_FILLING_RETURN", 2),
    ):
        # Prefer IOC for CFDs; try until order_check accepts.
        if mode is None:
            continue
        # Many brokers only accept one — we try in order_send fallback below.
        _ = masking  # kept for future bit checks
        return mode
    return getattr(mt5, "ORDER_FILLING_IOC", 1)


def _order_send_with_filling(mt5, request, info):
    modes = [
        getattr(mt5, "ORDER_FILLING_IOC", 1),
        getattr(mt5, "ORDER_FILLING_FOK", 0),
        getattr(mt5, "ORDER_FILLING_RETURN", 2),
    ]
    last = None
    done = getattr(mt5, "TRADE_RETCODE_DONE", 10009)
    bad_fill = getattr(mt5, "TRADE_RETCODE_INVALID_FILL", 10030)
    for mode in modes:
        req = dict(request)
        req["type_filling"] = mode
        result = mt5.order_send(req)
        last = result
        if result is None:
            continue
        if result.retcode == done:
            return result
        if result.retcode == bad_fill:
            continue
        # Other broker reject — stop trying fill modes
        break
    return last


def find_bot_position(mt5, symbol, ticket=None):
    positions = mt5.positions_get(symbol=symbol) or ()
    if ticket:
        for p in positions:
            if int(p.ticket) == int(ticket):
                return p
    for p in positions:
        if int(getattr(p, "magic", 0) or 0) == AUTO_TRADE_MAGIC:
            return p
    return None


def open_market(mt5, *, symbol, side, lot, sl, tp, digests=None):
    """
    Market BUY/SELL with SL + final TP. Returns dict {ok, ticket, price, lot, error}.
    """
    if not is_enabled():
        return {"ok": False, "skipped": True, "error": "auto-trade off"}
    blocked = entry_blocked_reason()
    if blocked:
        return {"ok": False, "error": blocked}
    if mt5 is None:
        return {"ok": False, "error": "MetaTrader5 module missing"}

    if not mt5.symbol_select(symbol, True):
        return {"ok": False, "error": f"cannot select {symbol}"}
    info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if info is None or tick is None:
        return {"ok": False, "error": f"no info/tick for {symbol}"}

    volume = _round_lot(lot, info)
    if volume <= 0:
        return {"ok": False, "error": "lot rounded to 0"}

    is_buy = str(side).upper() == "BUY"
    order_type = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL
    price = tick.ask if is_buy else tick.bid
    sl_p = _round_price(sl, info)
    tp_p = _round_price(tp, info)

    # Sanity: SL/TP on the correct side of price
    if is_buy and not (sl_p < price < tp_p):
        return {"ok": False, "error": f"BUY levels invalid price={price} sl={sl_p} tp={tp_p}"}
    if not is_buy and not (tp_p < price < sl_p):
        return {"ok": False, "error": f"SELL levels invalid price={price} sl={sl_p} tp={tp_p}"}

    request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": volume,
        "type": order_type,
        "price": price,
        "sl": sl_p,
        "tp": tp_p,
        "deviation": AUTO_TRADE_DEVIATION,
        "magic": AUTO_TRADE_MAGIC,
        "comment": AUTO_TRADE_COMMENT[:31],
        "type_time": mt5.ORDER_TIME_GTC,
    }
    result = _order_send_with_filling(mt5, request, info)
    if result is None:
        return {"ok": False, "error": f"order_send failed: {mt5.last_error()}"}
    if result.retcode != mt5.TRADE_RETCODE_DONE:
        return {
            "ok": False,
            "error": f"retcode {result.retcode}: {getattr(result, 'comment', '')}",
        }
    ticket = int(result.order or result.deal or 0)
    # Prefer position ticket if available shortly after fill
    pos = find_bot_position(mt5, symbol)
    if pos is not None:
        ticket = int(pos.ticket)
        price = float(pos.price_open)
        volume = float(pos.volume)
    log.info(
        "AUTO OPEN %s %s lot=%.2f ticket=%s @ %s SL=%s TP=%s",
        side,
        symbol,
        volume,
        ticket,
        price,
        sl_p,
        tp_p,
    )
    return {
        "ok": True,
        "ticket": ticket,
        "price": float(result.price or price),
        "lot": volume,
        "sl": sl_p,
        "tp": tp_p,
    }


def modify_sl_tp(mt5, *, symbol, ticket, sl=None, tp=None):
    if not is_enabled() or mt5 is None or not ticket:
        return {"ok": False, "skipped": True}
    pos = find_bot_position(mt5, symbol, ticket)
    if pos is None:
        return {"ok": False, "error": f"position {ticket} not found"}
    info = mt5.symbol_info(symbol)
    if info is None:
        return {"ok": False, "error": "no symbol info"}
    new_sl = _round_price(sl if sl is not None else pos.sl, info)
    new_tp = _round_price(tp if tp is not None else pos.tp, info)
    request = {
        "action": mt5.TRADE_ACTION_SLTP,
        "symbol": symbol,
        "position": int(pos.ticket),
        "sl": new_sl,
        "tp": new_tp,
        "magic": AUTO_TRADE_MAGIC,
    }
    result = mt5.order_send(request)
    if result is None:
        return {"ok": False, "error": str(mt5.last_error())}
    if result.retcode != mt5.TRADE_RETCODE_DONE:
        return {"ok": False, "error": f"retcode {result.retcode}: {result.comment}"}
    log.info("AUTO MODIFY ticket=%s SL=%s TP=%s", pos.ticket, new_sl, new_tp)
    return {"ok": True, "ticket": int(pos.ticket), "sl": new_sl, "tp": new_tp}


def close_position(mt5, *, symbol, ticket=None, reason=""):
    if not is_enabled() or mt5 is None:
        return {"ok": False, "skipped": True}
    pos = find_bot_position(mt5, symbol, ticket)
    if pos is None:
        return {"ok": True, "already_closed": True}
    info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if info is None or tick is None:
        return {"ok": False, "error": "no tick"}
    is_buy = pos.type == mt5.POSITION_TYPE_BUY
    order_type = mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY
    price = tick.bid if is_buy else tick.ask
    request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": float(pos.volume),
        "type": order_type,
        "position": int(pos.ticket),
        "price": price,
        "deviation": AUTO_TRADE_DEVIATION,
        "magic": AUTO_TRADE_MAGIC,
        "comment": (reason or "close")[:31],
        "type_time": mt5.ORDER_TIME_GTC,
    }
    result = _order_send_with_filling(mt5, request, info)
    if result is None:
        return {"ok": False, "error": str(mt5.last_error())}
    if result.retcode != mt5.TRADE_RETCODE_DONE:
        return {"ok": False, "error": f"retcode {result.retcode}: {result.comment}"}
    pnl = float(getattr(pos, "profit", 0) or 0)
    log.info("AUTO CLOSE ticket=%s reason=%s pnl≈%.2f", pos.ticket, reason, pnl)
    return {
        "ok": True,
        "ticket": int(pos.ticket),
        "price": float(result.price or price),
        "pnl": pnl,
    }
