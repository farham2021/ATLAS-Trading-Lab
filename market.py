"""Public Kraken USD candles. Network access is read-only and needs no credentials."""
import concurrent.futures
import json
import math
import time
from dataclasses import dataclass
from urllib.parse import urlencode
from urllib.request import Request, urlopen

SYMBOLS = tuple("BTC ETH SOL XRP DOGE ADA TRX LINK XLM SUI AVAX LTC SHIB HBAR DOT BCH NEAR ONDO TAO ZEC AAVE UNI ATOM RENDER".split())
ALIASES = {"BTC": "XBT", "DOGE": "XDG"}
STEP = 300
FOUR_HOURS = 14400


@dataclass(frozen=True)
class Bar:
    t: int
    o: float
    h: float
    l: float
    c: float


def closed_bars(rows, interval, cutoff):
    result = {}
    for row in rows:
        t = int(row[0])
        if t + interval > cutoff:
            continue
        prices = list(map(float, row[1:5]))
        o, h, low, c = prices
        if (t % interval or t in result or not all(math.isfinite(x) and x > 0 for x in prices)
                or not low <= min(o, c) <= max(o, c) <= h):
            raise ValueError(f"Invalid candle at {t}")
        result[t] = Bar(t, o, h, low, c)
    if cutoff - interval not in result:
        raise ValueError(f"Missing latest closed {interval}-second candle")
    return result


def candles(symbol, interval, cutoff):
    query = urlencode({"pair": ALIASES.get(symbol, symbol) + "USD", "interval": interval // 60})
    url = "https://api.kraken.com/0/public/OHLC?" + query
    for attempt in range(4):
        try:
            request = Request(url, headers={"User-Agent": "ATLAS-Trading-Lab/1.0", "Accept": "application/json"})
            with urlopen(request, timeout=14) as response:
                payload = json.load(response)
            if payload["error"]:
                raise ValueError(", ".join(payload["error"]))
            rows, = [v for k, v in payload["result"].items() if k != "last"]
            return closed_bars(rows, interval, cutoff)
        except (OSError, ValueError, KeyError) as error:
            if attempt == 3:
                raise RuntimeError(f"{symbol} ({interval}s): {error}") from error
            time.sleep(2 ** attempt)


def ema(values, length):
    alpha = 2 / (length + 1)
    result = [values[0]]
    for value in values[1:]:
        result.append(result[-1] + alpha * (value - result[-1]))
    return result


def wilder(values, length=14):
    average = sum(values[:length]) / length
    for value in values[length:]:
        average += (value - average) / length
    return average


def signal(bars, cutoff):
    # A common 260-bar warm-up makes a calculation reproducible after restarts.
    history = [bars[t] for t in range(cutoff - 260 * FOUR_HOURS, cutoff, FOUR_HOURS)]
    closes = [bar.c for bar in history]
    diffs = [b - a for a, b in zip(closes, closes[1:])]
    gain = wilder([max(0, x) for x in diffs])
    loss = wilder([max(0, -x) for x in diffs])
    rsi = 100 * gain / (gain + loss) if gain + loss else 50
    macd = [a - b for a, b in zip(ema(closes, 12), ema(closes, 26))]
    line = ema(macd, 9)
    trend = ema(closes, 200)[-1]
    atr = wilder([max(b.h - b.l, abs(b.h - a.c), abs(b.l - a.c)) for a, b in zip(history, history[1:])])
    side = 0
    if closes[-1] > trend and 38 <= rsi <= 55 and macd[-2] <= line[-2] and macd[-1] > line[-1]:
        side = 1
    if closes[-1] < trend and 45 <= rsi <= 62 and macd[-2] >= line[-2] and macd[-1] < line[-1]:
        side = -1
    return {"side": side if atr > 0 else 0, "atr": atr, "rsi": round(rsi, 2), "signal_at": cutoff}


def market_snapshot(now, cutoff=None, want_signals=True):
    end = cutoff if cutoff is not None else (now - 20) // STEP * STEP
    h4 = end // FOUR_HOURS * FOUR_HOURS
    def load(symbol):
        bars = candles(symbol, STEP, end)
        decision = signal(candles(symbol, FOUR_HOURS, h4), h4) if want_signals else {}
        return symbol, bars, decision
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        rows = list(pool.map(load, SYMBOLS))
    return end, {s: b for s, b, _ in rows}, {s: d for s, _, d in rows}
