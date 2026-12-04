"""Deterministic paper accounting. This module has no network or order API."""
import hashlib
import json
from pathlib import Path

from market import STEP, SYMBOLS

CAPITAL = 4000.0
TRADE_LIMIT = 0.015
BOOK_LIMIT = 0.045
STOP_DD = 0.10
DURATION = 336 * 3600
FEE = 0.0005
SLIP = 0.0002
MAX_GROSS = 3.0
TERMINAL = {"HALTED", "COMPLETED"}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def new_state():
    return {"schema": 1, "mode": "PAPER", "status": "READY", "start": None, "end": None,
            "stopped": None, "cursor": None, "cash": CAPITAL, "equity": CAPITAL, "peak": CAPITAL,
            "worst_dd": 0.0, "open_risk": 0.0, "positions": {}, "pending": {},
            "signal_checked": 0, "quotes": {}, "curve": [], "validation": {}, "observed": None,
            "limits": {"capital": CAPITAL, "trade": TRADE_LIMIT, "book": BOOK_LIMIT,
                       "drawdown": STOP_DD, "hours": 336, "symbols": list(SYMBOLS)}}


def record(events, kind, at, **details):
    row = {"id": len(events) + 1, "at": at, "type": kind, **details}
    events.append(row)


def save(directory, state, events):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    journal = b"".join(canonical(event) + b"\n" for event in events)
    state["journal_count"] = len(events)
    state["journal_sha256"] = digest(journal)
    state["recent"] = events[-18:]
    state.pop("sha256", None)
    state["sha256"] = digest(canonical(state))
    for filename, raw in (("journal.jsonl", journal), ("state.json", canonical(state) + b"\n")):
        target = directory / filename
        temp = target.with_suffix(".tmp")
        temp.write_bytes(raw)
        temp.replace(target)


def restore(directory):
    directory = Path(directory)
    state = json.loads((directory / "state.json").read_bytes())
    claimed = state.pop("sha256")
    raw = (directory / "journal.jsonl").read_bytes()
    if digest(canonical(state)) != claimed or digest(raw) != state["journal_sha256"]:
        raise ValueError("Journal or state checksum failed")
    events = [json.loads(row) for row in raw.splitlines()]
    if state["journal_count"] != len(events) or any(row["id"] != n for n, row in enumerate(events, 1)):
        raise ValueError("Journal sequence failed")
    if state["schema"] != 1 or state["mode"] != "PAPER" or state["limits"] != new_state()["limits"]:
        raise ValueError("Unexpected lab identity or risk limits")
    state["sha256"] = claimed
    return state, events


def arm(state, events, now):
    if state["status"] != "READY" or not state["validation"].get("ok"):
        raise ValueError("Starting requires a validated, never-started lab")
    start = (now // STEP + 1) * STEP
    state.update(status="ACTIVE", start=start, end=start + DURATION, cursor=start)
    record(events, "ARM", now, start=start, end=state["end"], cash=state["cash"])


def exit_value(position, price):
    side = position["side"]
    fill = price * (1 - side * SLIP)
    return position["qty"] * (side * (fill - position["entry"]) - FEE * fill)


def risk(position, mark):
    at_stop = exit_value(position, position["stop"])
    return max(0.0, position["entry_fee"] - at_stop, exit_value(position, mark) - at_stop)


def equity(state, prices):
    return state["cash"] + sum(exit_value(p, prices[s]) for s, p in state["positions"].items())


def close(state, events, symbol, price, at, reason):
    p = state["positions"].pop(symbol)
    result = exit_value(p, price)
    state["cash"] += result
    record(events, "EXIT", at, symbol=symbol, side=p["side"], price=price * (1 - p["side"] * SLIP),
           pnl=result - p["entry_fee"], reason=reason, cash=state["cash"])


def open_trade(state, events, symbol, side, price, atr, at, prices):
    positions = state["positions"]
    if symbol in positions or len(positions) >= 3 or atr <= 0 or side not in (-1, 1):
        return
    entry = price * (1 + side * SLIP)
    stop = entry - side * 1.5 * atr
    if stop <= 0:
        return
    p = {"side": side, "entry": entry, "stop": stop, "qty": 1.0, "entry_fee": entry * FEE}
    # Target covers twice the projected loss after fees and adverse execution.
    unit_risk = risk(p, price)
    slope = (side - FEE) * (1 - side * SLIP)
    target = ((side + FEE) * entry + 2 * unit_risk) / slope
    if target <= 0 or unit_risk <= 0:
        return
    book = equity(state, prices)
    used = sum(risk(item, prices[s]) for s, item in positions.items())
    exposure = sum(item["qty"] * prices[s] for s, item in positions.items())
    entry_drag = p["entry_fee"] - exit_value(p, price)
    qty = min(book * TRADE_LIMIT / (unit_risk + TRADE_LIMIT * entry_drag),
              (book * BOOK_LIMIT - used) / (unit_risk + BOOK_LIMIT * entry_drag),
              (book * MAX_GROSS - exposure) / (entry + MAX_GROSS * entry_drag))
    if qty <= 1e-12:
        return
    p.update(qty=qty, entry_fee=qty * entry * FEE, target=target, at=at)
    state["cash"] -= p["entry_fee"]
    positions[symbol] = p
    record(events, "ENTRY", at, symbol=symbol, side=side, price=entry, qty=qty,
           stop=stop, target=target, risk=risk(p, price), fee=p["entry_fee"])


def rebalance_stops(state, events, prices, at):
    # Revalue risk at marks as well as against entry. Stops only tighten.
    book = equity(state, prices)
    for symbol, p in list(state["positions"].items()):
        if risk(p, prices[symbol]) <= book * TRADE_LIMIT + 1e-8:
            continue
        side = p["side"]
        slope = (side - FEE) * (1 - side * SLIP)
        budget = max(0.0, book * TRADE_LIMIT) / p["qty"]
        stop_from_entry = ((side + FEE) * p["entry"] - budget) / slope
        stop_from_mark = prices[symbol] - budget / slope
        tighten = max if side == 1 else min
        p["stop"] = tighten(p["stop"], stop_from_entry, stop_from_mark)
        if side * (prices[symbol] - p["stop"]) <= 0:
            close(state, events, symbol, prices[symbol], at, "RISK_LIMIT")


def finish(state, events, prices, at, status):
    for symbol in list(state["positions"]):
        close(state, events, symbol, prices[symbol], at, status)
    state["pending"].clear()
    state.update(status=status, stopped=at, open_risk=0.0, equity=state["cash"])
    record(events, status, at, equity=state["cash"])


def guard(state, events, prices, at, update_peak=True):
    book = equity(state, prices)
    if update_peak:
        state["peak"] = max(state["peak"], book)
    dd = max(0.0, 1 - book / state["peak"])
    state["worst_dd"] = max(state["worst_dd"], dd)
    if dd + 1e-12 >= STOP_DD:
        finish(state, events, prices, at, "HALTED")
        return False
    return True


def process_bar(state, events, bars, at):
    opens = {s: bar.o for s, bar in bars.items()}
    closes = {s: bar.c for s, bar in bars.items()}
    if not guard(state, events, opens, at):
        return
    for symbol, p in list(state["positions"].items()):
        side, price = p["side"], opens[symbol]
        if side * (price - p["stop"]) <= 0:
            close(state, events, symbol, price, at, "STOP_GAP")
        elif side * (price - p["target"]) >= 0:
            close(state, events, symbol, p["target"], at, "TARGET")
    rebalance_stops(state, events, opens, at)
    for symbol in SYMBOLS:
        order = state["pending"].get(symbol)
        if order and order["at"] <= at:
            del state["pending"][symbol]
            if order["at"] == at:
                open_trade(state, events, symbol, order["side"], opens[symbol], order["atr"], at, opens)
    rebalance_stops(state, events, opens, at)
    if not guard(state, events, opens, at):
        return
    adverse = dict(opens)
    for symbol, p in state["positions"].items():
        bar = bars[symbol]
        adverse[symbol] = max(bar.l, p["stop"]) if p["side"] == 1 else min(bar.h, p["stop"])
    if not guard(state, events, adverse, at + STEP, update_peak=False):
        return
    for symbol, p in list(state["positions"].items()):
        bar = bars[symbol]
        stop_hit, target_hit = ((bar.l <= p["stop"], bar.h >= p["target"]) if p["side"] == 1
                                else (bar.h >= p["stop"], bar.l <= p["target"]))
        if stop_hit or target_hit:
            close(state, events, symbol, p["stop"] if stop_hit else p["target"], at + STEP,
                  "STOP" if stop_hit else "TARGET")
    if guard(state, events, closes, at + STEP):
        rebalance_stops(state, events, closes, at + STEP)
        state["equity"] = equity(state, closes)
        state["open_risk"] = sum(risk(p, closes[s]) for s, p in state["positions"].items())


def refresh_quotes(state, data, decisions, cutoff):
    for symbol in SYMBOLS:
        q = state["quotes"].setdefault(symbol, {})
        q.update(price=data[symbol][cutoff - STEP].c, at=cutoff, **decisions.get(symbol, {}))


def advance(state, events, data, cutoff):
    if state["status"] != "ACTIVE":
        return
    until = min(cutoff, state["end"])
    for at in range(state["cursor"], until, STEP):
        # Missing even one required bar fails the whole run before publication.
        bars = {symbol: data[symbol][at] for symbol in SYMBOLS}
        process_bar(state, events, bars, at)
        state["cursor"] = at + STEP
        if at + STEP >= state["end"] and state["status"] == "ACTIVE":
            finish(state, events, {s: b.c for s, b in bars.items()}, state["end"], "COMPLETED")
        if (at + STEP) % 3600 == 0 or state["status"] in TERMINAL:
            state["curve"].append([state["stopped"] or at + STEP, round(state["equity"], 6)])
        if state["status"] in TERMINAL:
            break


def queue_signals(state, events, decisions, now):
    if state["status"] != "ACTIVE" or not state["start"] <= now < state["end"]:
        return
    signal_at = decisions[SYMBOLS[0]]["signal_at"]
    if signal_at < state["start"] or signal_at <= state["signal_checked"] or not 0 <= now - signal_at <= 1800:
        return
    if any(decisions[s]["signal_at"] != signal_at for s in SYMBOLS):
        raise ValueError("Mixed signal times")
    state["signal_checked"] = signal_at
    execute_at = (now // STEP + 1) * STEP
    if execute_at >= state["end"]:
        return
    for symbol in SYMBOLS:
        d = decisions[symbol]
        if d["side"] and symbol not in state["positions"] and symbol not in state["pending"]:
            state["pending"][symbol] = {"side": d["side"], "atr": d["atr"], "at": execute_at}
            record(events, "SIGNAL", now, symbol=symbol, side=d["side"],
                   signal_at=signal_at, eligible_at=execute_at)
