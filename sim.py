#!/usr/bin/env python3
"""Local NDJSON simulator for Crosscurrent Flush Rotation (main.py).

Spawns main.py as a subprocess and speaks the real protocol: hello with
warmup bars, then 72 hourly batches; orders fill at the next bar's open
(latency 1) with 10bps fee + 5bps slippage, 25% per-name cap enforced by
the strategy itself, final flatten at the last close. Multi-regime
synthetic paths (deterministic seeds), determinism check (two runs must
produce byte-identical order logs), guardrails (trades>=10, DD<=25%) and
an equal-weight buy-and-hold comparison per regime.
"""
import json
import math
import random
import subprocess
import sys

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
BASE = {"FARTCOIN": 1.1, "JITOSOL": 170.0, "POPCAT": 0.9, "RAY": 2.4,
        "SOL": 125.0, "WETH": 3100.0, "WIF": 1.6}
MICRO = 1_000_000
CAPITAL = 10_000 * MICRO
FEE = 0.0010
SLIP = 0.0005
WARMUP = 48
BARS = 72


def gen_path(regime, seed):
    """Return {symbol: [close,...]} length WARMUP+BARS, deterministic."""
    import zlib
    rng = random.Random(zlib.crc32(("%s-%d" % (regime, seed)).encode()))
    n = WARMUP + BARS
    # market-wide hourly drift profile per regime
    drift = []
    for t in range(n):
        x = t - WARMUP  # 0..71 live window
        if regime == "up":
            d = 0.004
        elif regime == "down":
            d = -0.004
        elif regime == "chop":
            d = 0.006 * math.sin(t / 5.0)
        elif regime == "flat":
            d = 0.0
        elif regime == "crash-recovery":
            d = -0.022 if 6 <= x < 18 else (0.009 if 18 <= x < 48 else 0.001)
        elif regime == "v":
            d = -0.016 if 10 <= x < 26 else (0.014 if 26 <= x < 50 else 0.0)
        elif regime == "melt-dump":
            d = 0.008 if x < 40 else (-0.014 if x < 58 else 0.002)
        elif regime == "flush-rotation":
            d = 0.001
        else:
            d = 0.0
        drift.append(d)
    paths = {}
    for i, sym in enumerate(SYMBOLS):
        beta = 0.7 + 0.12 * i
        vol = 0.011 + 0.002 * (i % 4)
        price = BASE[sym]
        closes = []
        # idiosyncratic flush schedule for the rotation regime
        flush_at = WARMUP + 4 + i * 9
        for t in range(n):
            shock = rng.gauss(0, vol)
            idio = 0.0
            if regime == "flush-rotation":
                if flush_at <= t < flush_at + 6:
                    idio = -0.016          # ~-9% flush over 6h
                elif flush_at + 6 <= t < flush_at + 20:
                    idio = 0.007           # recovery leg
            elif regime in ("chop", "up", "down"):
                # occasional single-name flush + rebound in every regime
                cyc = (t + i * 13) % 37
                if cyc in (20, 21, 22, 23):
                    idio = -0.013
                elif cyc in (24, 25, 26, 27, 28, 29):
                    idio = 0.006
            price *= math.exp(beta * drift[t] + idio + shock)
            closes.append(price)
        paths[sym] = closes
    return paths


def bars_at(paths, t):
    bars = []
    for sym in SYMBOLS:
        c = paths[sym][t]
        o = paths[sym][t - 1] if t > 0 else c
        bars.append({"symbol": sym,
                     "o": int(o * MICRO), "h": int(max(o, c) * 1.002 * MICRO),
                     "l": int(min(o, c) * 0.998 * MICRO), "c": int(c * MICRO)})
    return bars


def run_once(regime, seed):
    paths = gen_path(regime, seed)
    proc = subprocess.Popen([sys.executable, "main.py"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True)
    order_log = []

    def send(msg):
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    # real harness protocol: capital dict, warmup_bars = count, then
    # warm-up batches (seq < warmup, reply with no orders) + live batches
    send({"type": "hello",
          "symbols": [{"symbol": s, "price_scale": 6, "qty_scale": 6}
                      for s in SYMBOLS],
          "capital": {"quote_units": str(CAPITAL), "quote_scale": 6},
          "fees": {"min_notional_quote_units": str(MICRO)},
          "warmup_bars": WARMUP})
    for wseq in range(WARMUP):
        send({"type": "batch", "seq": wseq, "bars": bars_at(paths, wseq),
              "fills": [],
              "account": {"cash_quote_units": str(CAPITAL),
                          "equity_quote_units": str(CAPITAL),
                          "positions": []}})
        wreply = json.loads(proc.stdout.readline())
        assert wreply["type"] == "reply" and wreply["seq"] == wseq, wreply
        assert wreply["orders"] == [], wreply   # trading closed in warm-up

    cash = float(CAPITAL)
    positions = {}          # symbol -> qty (real units)
    pending = []            # orders to fill at this bar's open
    trades = 0
    equity_curve = []
    for seq in range(BARS):
        t = WARMUP + seq
        fills = []
        for order in pending:                       # latency-1 fills
            sym = order["symbol"]
            open_px = paths[sym][t - 1]
            if order["side"] == "buy":
                assert isinstance(order["notional_quote_units"], str), order
                notional = min(int(order["notional_quote_units"]), cash)
                if notional < MICRO:
                    continue
                eff = open_px * (1 + SLIP)
                qty = (notional / MICRO) * (1 - FEE) / eff
                cash -= notional
                positions[sym] = positions.get(sym, 0.0) + qty
                fills.append({"symbol": sym, "side": "buy",
                              "price": int(eff * MICRO),
                              "qty": int(qty * MICRO)})
                trades += 1
            else:
                assert isinstance(order["qty"], str), order
                qty = min(int(order["qty"]) / MICRO, positions.get(sym, 0.0))
                if qty <= 0:
                    continue
                eff = open_px * (1 - SLIP)
                cash += qty * eff * (1 - FEE) * MICRO
                positions[sym] -= qty
                if positions[sym] <= 1e-12:
                    del positions[sym]
                fills.append({"symbol": sym, "side": "sell",
                              "price": int(eff * MICRO),
                              "qty": int(qty * MICRO)})
                trades += 1
        equity = cash + sum(q * paths[s][t] * MICRO
                            for s, q in positions.items())
        equity_curve.append(equity)
        raw_seq = WARMUP + seq
        send({"type": "batch", "seq": raw_seq, "bars": bars_at(paths, t),
              "fills": fills,
              "account": {"cash_quote_units": str(int(cash)),
                          "equity_quote_units": str(int(equity)),
                          "positions": [{"symbol": s, "qty": str(int(q * MICRO)),
                                         "cost_quote_units": "0"}
                                        for s, q in sorted(positions.items())]}})
        line = proc.stdout.readline()
        reply = json.loads(line)
        assert reply["type"] == "reply" and reply["seq"] == raw_seq, reply
        assert len(reply["orders"]) <= 16
        order_log.append(line.strip())
        pending = reply["orders"]
    # flatten at final close
    t = WARMUP + BARS - 1
    for sym, qty in list(positions.items()):
        cash += qty * paths[sym][t] * (1 - SLIP) * (1 - FEE) * MICRO
        trades += 1
    send({"type": "done"})
    proc.stdin.close()
    proc.wait(timeout=10)
    assert proc.returncode == 0, proc.returncode

    peak, max_dd = CAPITAL, 0.0
    for e in equity_curve:
        peak = max(peak, e)
        max_dd = max(max_dd, 1 - e / peak)
    net = (cash - CAPITAL) / MICRO
    # equal-weight buy-and-hold over the live window, same costs
    bh = 0.0
    for sym in SYMBOLS:
        start = paths[sym][WARMUP - 1] * (1 + SLIP)
        qty = (10_000 / len(SYMBOLS)) * (1 - FEE) / start
        bh += qty * paths[sym][t] * (1 - SLIP) * (1 - FEE)
    bh_net = bh - 10_000
    return {"regime": regime, "seed": seed, "net": net, "bh": bh_net,
            "trades": trades, "dd": max_dd, "log": "\n".join(order_log)}


def main():
    regimes = ["up", "down", "chop", "flat", "crash-recovery", "v",
               "melt-dump", "flush-rotation"]
    rows = []
    print("%-16s %5s %10s %10s %7s %7s  %s" %
          ("regime", "seed", "net $", "B&H $", "trades", "maxDD", "guard"))
    for regime in regimes:
        for seed in (1, 2, 3):
            r = run_once(regime, seed)
            rows.append(r)
            guard = "OK" if r["trades"] >= 10 and r["dd"] <= 0.25 else "FAIL"
            print("%-16s %5d %10.2f %10.2f %7d %6.2f%%  %s" %
                  (regime, seed, r["net"], r["bh"], r["trades"],
                   r["dd"] * 100, guard))
    # determinism: same scenario twice, byte-identical order log
    a = run_once("flush-rotation", 7)
    b = run_once("flush-rotation", 7)
    det = a["log"] == b["log"]
    print("determinism (flush-rotation seed7 x2 byte-identical):", det)
    wins = sum(1 for r in rows if r["net"] > r["bh"])
    guard_ok = sum(1 for r in rows if r["trades"] >= 10 and r["dd"] <= 0.25)
    print("beat B&H: %d/%d   guardrails OK: %d/%d   avg net $%.2f  avg B&H $%.2f"
          % (wins, len(rows), guard_ok, len(rows),
             sum(r["net"] for r in rows) / len(rows),
             sum(r["bh"] for r in rows) / len(rows)))
    ok = det and guard_ok == len(rows)
    print("SIM RESULT:", "PASS" if ok else "CHECK")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
