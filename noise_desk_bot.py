#!/usr/bin/env python3
"""
CRYPTO NOISE DESK BOT  -  free 24/7 phone alerts, no paid TradingView plan needed.

Runs on GitHub Actions every 10 minutes. Each run it downloads 5-minute candles from
Binance's public market data, replays the Crypto Noise Desk rules for yesterday and
today (UTC), and pushes any new BUY NOW / SELL NOW / MOVE STOP / CLOSE NOW event to
your phone through ntfy (free app, no account).

Same rules as the TradingView script:
  Paper 1 (Zarattini & Aziz 2023): first 5-min candle of the day sets direction,
          stop at its other end, target 10R.
  Paper 2 (Barbon, Aziz & Zarattini 2024): noise band = 14-day average move from the
          day open by time of day; act only at :00/:30 checks on a CLOSE outside the
          band; exit when price is back behind max(band, VWAP).
  House rules: fees > 10% of 1R = skip (20% on a momentum override), breakeven at
          +3R, max 5 trades per coin per day, flat by 23:55 UTC.

Only the Python standard library is used. Nothing here places orders.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

# =============================== SETTINGS =====================================
COINS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT"]   # Binance spot symbols

DAY_START_UTC_HOUR = 0       # the "day" starts at this UTC hour (0 = midnight UTC)
LOOKBACK_DAYS = 14           # noise band history (paper 2)
BAND_MULT = 1.0              # noise band multiplier (paper base 1.0)
TARGET_R = 10.0              # profit target in R (paper 1)
BREAKEVEN_R = 3.0            # move stop to entry at +3R
FEE_PCT = 0.10               # round-trip fees + slippage, % of price
MAX_FEE_SHARE = 0.10         # skip if fees > 10% of 1R
OVERRIDE_FEE_SHARE = 0.20    # ... or > 20% of 1R on a momentum override
MOMENTUM_OVERRIDE = True     # trade a band breakout even against the first candle
MAX_TRADES_PER_DAY = 5       # per coin
FLAT_AT_DAY_END = True       # close 5 minutes before the day rolls over

BALANCE = 10.0               # your challenge balance in $ (update it as it changes)
RISK_FRACTION = 0.10         # 10% of the balance at risk per trade

NEWS_DAYS = []               # e.g. ["2026-12-10", "2026-12-17"]  (UTC dates)
SKIP_NEWS_DAYS = False       # False = trade but flag them

LATE_WARNING_MIN = 15        # say "LATE" if an alert goes out this many minutes after its check
MAX_EVENT_AGE_MIN = 120      # never push events older than this (they are only recorded)
DAILY_HEARTBEAT = True       # one "desk is running" message a day, so you know it works
# ==============================================================================

HOSTS = [
    "https://data-api.binance.vision",   # public market data, works from US servers
    "https://api.binance.com",
    "https://api1.binance.com",
]
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
DAY_MS = 86_400_000
BAR_MS = 300_000
SHIFT_MS = DAY_START_UTC_HOUR * 3_600_000


# ------------------------------------------------------------------ utilities
def now_ms():
    return int(time.time() * 1000)


def utc_str(ms, fmt="%Y-%m-%d %H:%M"):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime(fmt)


def day_index(ms):
    return (ms - SHIFT_MS) // DAY_MS


def day_label(idx):
    return utc_str(idx * DAY_MS + SHIFT_MS, "%Y-%m-%d")


def fmt_px(p):
    if p is None:
        return "-"
    a = abs(p)
    d = 2 if a >= 1000 else 3 if a >= 100 else 4 if a >= 1 else 6
    return f"{p:.{d}f}"


def fmt_qty(q):
    if q is None:
        return "-"
    if q >= 100:
        return f"{q:.2f}"
    if q >= 1:
        return f"{q:.4f}"
    return f"{q:.8f}".rstrip("0").rstrip(".")


def hhmm(minutes):
    m = minutes % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


# ------------------------------------------------------------------ data
def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "crypto-noise-desk-bot/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_bars(symbol, start_ms, end_ms):
    """5-minute klines from start_ms to now, all from one host (no mixed sources)."""
    errors = []
    for host in HOSTS:
        try:
            bars, t = [], start_ms
            while t < end_ms:
                url = f"{host}/api/v3/klines?symbol={symbol}&interval=5m&startTime={t}&limit=1000"
                rows = http_json(url)
                if not rows:
                    break
                for r in rows:
                    bars.append({"t": int(r[0]), "o": float(r[1]), "h": float(r[2]), "l": float(r[3]),
                                 "c": float(r[4]), "v": float(r[5]), "ct": int(r[6])})
                nxt = int(rows[-1][0]) + BAR_MS
                if nxt <= t or len(rows) < 1000:
                    break
                t = nxt
            done = [b for b in bars if b["ct"] < end_ms]      # completed bars only
            if not done:
                raise RuntimeError("no completed bars")
            return done
        except Exception as e:   # try the next host
            errors.append(f"{host.split('//')[1]}: {e}")
    raise RuntimeError("; ".join(errors))


# ------------------------------------------------------------------ strategy
def noise_sigma(days, target_day):
    """Average |close/day open - 1| per 5-min slot over the last LOOKBACK clean days."""
    clean = [d for d in sorted(days) if d < target_day and 0 in days[d]][-LOOKBACK_DAYS:]
    sums, counts = [0.0] * 288, [0] * 288
    for d in clean:
        slots = days[d]
        d_open = slots[0]["o"]
        for k, b in slots.items():
            sums[k] += abs(b["c"] / d_open - 1)
            counts[k] += 1
    sigma = [sums[k] / counts[k] if counts[k] else None for k in range(288)]
    return sigma, len(clean)


def simulate_day(symbol, bars, day):
    """Replay one day bar by bar, the same way the TradingView script runs."""
    by_day = {}
    for b in bars:
        k = ((b["t"] - SHIFT_MS) % DAY_MS) // BAR_MS
        by_day.setdefault(day_index(b["t"]), {})[k] = b
    if day not in by_day:
        return [], {"status": "no data"}
    sigma, filled = noise_sigma(by_day, day)
    warm = filled >= LOOKBACK_DAYS
    today = [by_day[day][k] for k in sorted(by_day[day])]
    first = today[0]
    before = [b for b in bars if b["t"] < first["t"]]
    prev_close = before[-1]["c"] if before else None
    day_open = first["o"]
    ref_hi = max(day_open, prev_close) if prev_close else day_open
    ref_lo = min(day_open, prev_close) if prev_close else day_open
    bias = 1 if first["c"] > first["o"] else -1 if first["c"] < first["o"] else 0
    or_hi, or_lo = first["h"], first["l"]
    dstr = day_label(day)
    news = dstr in NEWS_DAYS

    events, pos, trades = [], None, 0
    cum_pv = cum_v = 0.0
    status = "FIRST CANDLE"

    def ev(kind, b, title, body, prio="default"):
        events.append({"id": f"{symbol}|{dstr}|{b['t']}|{kind}", "t": b["ct"] + 1, "kind": kind,
                       "title": title, "body": body + ("\nNews day: take care." if news else ""),
                       "prio": prio})

    for idx, b in enumerate(today):
        rel = ((b["t"] - SHIFT_MS) % DAY_MS) // 60_000
        rel_c = rel + 5
        is_check = rel_c % 30 == 0 and 30 <= rel_c <= 1410
        last_bar = rel == 1430
        k = rel // 5
        cum_pv += (b["h"] + b["l"] + b["c"]) / 3 * b["v"]
        cum_v += b["v"]
        vwap = cum_pv / cum_v if cum_v > 0 else None
        s = sigma[k]
        upper = ref_hi * (1 + BAND_MULT * s) if s is not None else None
        lower = ref_lo * (1 - BAND_MULT * s) if s is not None else None

        # 1) resting stop / target orders fill during the bar (active from the bar after entry)
        if pos and idx > pos["idx"]:
            d, fill = pos["dir"], None
            if d == 1:
                if b["l"] <= pos["stop"]:
                    fill = min(b["o"], pos["stop"])
                elif b["h"] >= pos["tgt"]:
                    fill = max(b["o"], pos["tgt"])
            else:
                if b["h"] >= pos["stop"]:
                    fill = max(b["o"], pos["stop"])
                elif b["l"] <= pos["tgt"]:
                    fill = min(b["o"], pos["tgt"])
            if fill is not None:
                r = (fill - pos["entry"]) * d / pos["risk"]
                status = "TARGET HIT" if r >= TARGET_R - 0.5 else "BREAKEVEN STOP" if r > -0.2 else "STOPPED OUT"
                ev("CLOSED", b, f"{status} {symbol} {pos['side']}",
                   f"Exit ~{fmt_px(fill)} ({r:.2f}R). Check your Paper Trading stop / target filled too.")
                pos = None

        # 2) half-hour check: entries
        if is_check and pos is None:
            if trades >= MAX_TRADES_PER_DAY:
                status = "MAX TRADES TODAY - NO TRADE"
            elif not warm:
                status = f"WARMING UP {filled}/{LOOKBACK_DAYS}"
            elif news and SKIP_NEWS_DAYS:
                status = "NEWS DAY - NO TRADE"
            elif bias == 0 and not MOMENTUM_OVERRIDE:
                status = "FLAT FIRST CANDLE - NO TRADE"
            elif upper is None or lower is None:
                status = "NO BAND YET - WAIT"
            else:
                up, dn = b["c"] > upper, b["c"] < lower
                agree_l, agree_s = bias == 1 and up, bias == -1 and dn
                over_l = MOMENTUM_OVERRIDE and up and not agree_l
                over_s = MOMENTUM_OVERRIDE and dn and not agree_s
                if agree_l or agree_s or over_l or over_s:
                    d = 1 if (agree_l or over_l) else -1
                    is_ov = over_l or over_s
                    e = b["c"]
                    if is_ov:
                        if d == 1:
                            sp = min(upper, vwap) if vwap is not None else upper
                        else:
                            sp = max(lower, vwap) if vwap is not None else lower
                    else:
                        sp = or_lo if d == 1 else or_hi
                    risk = abs(e - sp)
                    cost = e * FEE_PCT / 100
                    cap = OVERRIDE_FEE_SHARE if is_ov else MAX_FEE_SHARE
                    if risk <= 0 or (d == 1 and sp >= e) or (d == -1 and sp <= e):
                        status = "STOP ON WRONG SIDE - NO TRADE"
                    elif cost / risk > cap:
                        status = f"FEES {cost / risk * 100:.0f}% OF 1R - SKIP"
                    else:
                        risk_usd = BALANCE * RISK_FRACTION
                        qty = risk_usd / risk
                        tgt = e + d * TARGET_R * risk
                        side = "LONG" if d == 1 else "SHORT"
                        pos = {"dir": d, "side": side, "entry": e, "risk": risk, "stop": sp, "tgt": tgt,
                               "be": False, "idx": idx}
                        trades += 1
                        status = ("MOMENTUM " if is_ov else "") + side + " SIGNAL"
                        ev("SIGNAL", b, ("BUY NOW " if d == 1 else "SELL NOW ") + symbol + (" (momentum)" if is_ov else ""),
                           f"Market order, qty {fmt_qty(qty)} · Stop Loss {fmt_px(sp)} · Take Profit {fmt_px(tgt)}\n"
                           f"Entry ~{fmt_px(e)} · risk {fmt_px(risk)} = ${risk_usd:.2f} · fees {cost / risk * 100:.0f}% of 1R\n"
                           f"Notional ${qty * e:,.2f} on a ${BALANCE:.2f} balance", "high")
                elif up or dn:
                    status = "PAPERS DISAGREE - NO TRADE"
                else:
                    status = "INSIDE NOISE - WAIT"

        # 3) managing an open trade (from the bar after the entry fill)
        if pos and idx > pos["idx"]:
            d = pos["dir"]
            armed_now = False
            if not pos["be"] and ((d == 1 and b["h"] >= pos["entry"] + BREAKEVEN_R * pos["risk"]) or
                                  (d == -1 and b["l"] <= pos["entry"] - BREAKEVEN_R * pos["risk"])):
                pos["be"], pos["stop"], armed_now = True, pos["entry"], True
                status = "BREAKEVEN ARMED"
                ev("BREAKEVEN", b, f"MOVE STOP TO {fmt_px(pos['entry'])}",
                   f"{symbol} {pos['side']} is +{BREAKEVEN_R:g}R. Move the stop loss to your entry.")
            if upper is not None and lower is not None:
                trail = (max(upper, vwap) if vwap is not None else upper) if d == 1 else \
                        (min(lower, vwap) if vwap is not None else lower)
            else:
                trail = None
            if is_check and trail is not None and ((d == 1 and b["c"] < trail) or (d == -1 and b["c"] > trail)):
                status = "NOISE EXIT"
                ev("EXIT_NOISE", b, f"CLOSE NOW {symbol} {pos['side']}",
                   f"Noise exit: price is back behind the band / VWAP at {fmt_px(b['c'])}", "high")
                pos = None
            elif last_bar and FLAT_AT_DAY_END:
                status = "CLOSED AT DAY END"
                ev("EXIT_DAY", b, f"CLOSE NOW {symbol} {pos['side']}",
                   f"End of the crypto day ({hhmm(DAY_START_UTC_HOUR * 60 - 5)} UTC). Never hold into the next day.", "high")
                pos = None
            elif is_check and not armed_now:
                status = "IN TRADE - HOLD"

    info = {"status": status, "warm": f"{filled}/{LOOKBACK_DAYS}",
            "bias": {1: "LONG", -1: "SHORT", 0: "FLAT"}[bias], "price": today[-1]["c"],
            "upper": upper, "lower": lower, "open": pos is not None}
    return events, info


# ------------------------------------------------------------------ phone
def notify(title, body, prio="default", tags=""):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print(f"[no NTFY_TOPIC set] {title}\n{body}\n")
        return True
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    title_ascii = title.encode("ascii", "replace").decode("ascii")   # HTTP headers must be plain text
    req = urllib.request.Request(f"{server}/{topic}", data=body.encode("utf-8"), method="POST",
                                 headers={"Title": title_ascii, "Priority": prio, "Tags": tags})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return 200 <= r.status < 300
    except Exception as e:
        print(f"notify failed: {e}")
        return False


# ------------------------------------------------------------------ state
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"sent": {}, "heartbeat_day": "", "last_error_ms": 0}


def save_state(st):
    cutoff = now_ms() - 4 * DAY_MS
    st["sent"] = {k: v for k, v in st.get("sent", {}).items() if v >= cutoff}
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1, sort_keys=True)
        f.write("\n")


# ------------------------------------------------------------------ main
def main():
    mode = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("MODE", "run")).strip().lower()
    if mode == "test":
        ok = notify("NOISE DESK TEST", f"Test message sent {utc_str(now_ms())} UTC.\n"
                    f"If you can read this on your phone, alerts work.", "high", "white_check_mark")
        print("test sent" if ok else "test FAILED")
        return 0 if ok else 1

    st = load_state()
    st.setdefault("sent", {})
    now = now_ms()
    today = day_index(now)
    start = (today - LOOKBACK_DAYS - 4) * DAY_MS + SHIFT_MS
    pushed, errors, summary = 0, [], []

    for sym in COINS:
        try:
            bars = fetch_bars(sym, start, now)
        except Exception as e:
            errors.append(f"{sym}: {e}")
            continue
        info_today = None
        for day in (today - 1, today):          # yesterday catches the 23:55 close after midnight
            events, info = simulate_day(sym, bars, day)
            if day == today:
                info_today = info
            for e in events:
                if e["id"] in st["sent"]:
                    continue
                age_min = (now - e["t"]) / 60_000
                st["sent"][e["id"]] = now
                if age_min > MAX_EVENT_AGE_MIN:
                    print(f"skip old event ({age_min:.0f} min): {e['title']}")
                    continue
                title, body = e["title"], e["body"]
                if age_min > LATE_WARNING_MIN:
                    title = f"LATE {age_min:.0f}m: {title}"
                    body += f"\nThis alert is {age_min:.0f} minutes late. Check the price before you act."
                body += f"\nCheck time {utc_str(e['t'])} UTC"
                if notify(title, body, e["prio"]):
                    pushed += 1
                else:
                    st["sent"].pop(e["id"], None)   # retry next run
        if info_today:
            summary.append(f"{sym}: {info_today['status']} · bias {info_today.get('bias', '-')}"
                           f" · warm {info_today.get('warm', '-')}")

    print("\n".join(summary) or "no summary")
    if errors:
        print("ERRORS:\n" + "\n".join(errors))
        if now - st.get("last_error_ms", 0) > 3 * 3_600_000:
            notify("NOISE DESK ERROR", "Could not get data for:\n" + "\n".join(errors)[:1500], "high", "warning")
            st["last_error_ms"] = now

    rel_now = ((now - SHIFT_MS) % DAY_MS) // 60_000
    label = day_label(today)
    if DAILY_HEARTBEAT and st.get("heartbeat_day") != label and rel_now >= 30 and summary:
        notify("Noise Desk running", f"{label} · {len(summary)}/{len(COINS)} coins OK\n" + "\n".join(summary),
               "low", "robot")
        st["heartbeat_day"] = label

    save_state(st)
    print(f"pushed {pushed} alert(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
