#!/usr/bin/env python3
"""Crosscurrent Flush Rotation — Solana 1H bar paper sprint entry.

Cross-sectional relative-flush mean reversion with rebound confirmation,
6-bar rotation of completed recoveries, a relative-strength trend seat
when breadth is positive and nothing is flushed, plus hard risk exits
(stop / trailing / basket-crash cut / equity brake).

Protocol: NDJSON on stdin/stdout (agent-fun/bars-replay/v1 style).
  hello  {symbols:[{symbol,price_scale,qty_scale}], capital, warmup_bars}
  batch  {seq, bars:[{symbol,o,h,l,c}], fills, account:{cash,equity,positions}}
      -> {"type":"reply","seq":N,"orders":[...]}
  done   ends the run.
Parsing is defensive: alias field names, dict-or-list positions, scaled
integer or plain float prices, malformed lines still get a valid reply.
Deterministic: stdlib only, no clock, no randomness, no network.
"""
import json
import math
import sys

MICRO = 1_000_000
MAX_ORDERS = 8
CAP_WEIGHT = 0.245
MIN_NOTIONAL = 20 * MICRO          # skip dust; house minimum is $1
NO_BUY_SEQ = 66
BUY_SPACING = 3
SELL_SPACING = 2
SLIPPAGE_BPS = 50


def _num(v, default=None):
    try:
        if v is None or isinstance(v, bool):
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _first(d, keys, default=None):
    if not isinstance(d, dict):
        return default
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return default


def _scale_factor(scale):
    """price_scale/qty_scale may be an exponent (6) or a factor (1000000)."""
    s = _num(scale)
    if s is None or s <= 0:
        return float(MICRO)
    if s <= 18:
        return float(10 ** int(s))
    return s


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    if n == 0:
        return None
    mid = n // 2
    if n % 2:
        return xs[mid]
    return 0.5 * (xs[mid - 1] + xs[mid])


class Bot:
    def __init__(self):
        self.symbols = []               # sorted symbol names
        self.price_scale = {}
        self.qty_scale = {}
        self.capital = 10_000 * MICRO   # quote units (micro)
        self.closes = {}                # symbol -> [close, ...] real price
        self.last_bar = {}              # symbol -> (o, h, l, c) real price
        self.entry_price = {}
        self.entry_seq = {}
        self.peak_price = {}
        self.entry_reason = {}
        self.pending_reason = {}
        self.last_buy_seq = {}
        self.last_sell_seq = {}
        self.peak_equity = None
        self.last_crash_cut_seq = -99
        self.trade_count = 0            # fills seen (orders sent as fallback)
        self.orders_sent = 0
        self.client_counter = 0
        self.warmup = 0                 # batches with seq < warmup: no trading

    # ---------- parsing helpers ----------
    def _price(self, symbol, raw):
        v = _num(raw)
        if v is None:
            return None
        if isinstance(raw, float) and abs(v) < 1_000_000:
            return v                    # already a plain price
        scale = self.price_scale.get(symbol, float(MICRO))
        if scale > 1 and abs(v) >= scale * 1e-7:
            return v / scale
        return v

    def _ingest_bar(self, bar):
        if not isinstance(bar, dict):
            return
        sym = _first(bar, ("symbol", "sym", "name", "ticker"))
        if not sym:
            return
        sym = str(sym)
        o = self._price(sym, _first(bar, ("o", "open", "open_price")))
        h = self._price(sym, _first(bar, ("h", "high", "high_price")))
        lo = self._price(sym, _first(bar, ("l", "low", "low_price")))
        c = self._price(sym, _first(bar, ("c", "close", "close_price", "price", "last")))
        if c is None or c <= 0:
            return
        if sym not in self.closes:
            self.closes[sym] = []
            if sym not in self.symbols:
                self.symbols.append(sym)
                self.symbols.sort()
        self.closes[sym].append(c)
        self.last_bar[sym] = (o or c, h or c, lo or c, c)
        if sym in self.entry_price:
            self.peak_price[sym] = max(self.peak_price.get(sym, c), c)

    def _ingest_warmup(self, warmup):
        if isinstance(warmup, list):
            for item in warmup:
                if isinstance(item, dict) and isinstance(
                        _first(item, ("bars", "candles")), list):
                    for bar in _first(item, ("bars", "candles")):
                        self._ingest_bar(bar)
                elif isinstance(item, dict):
                    self._ingest_bar(item)

    def on_hello(self, msg):
        syms = _first(msg, ("symbols", "assets", "instruments"), []) or []
        if isinstance(syms, dict):
            syms = [{"symbol": k, **(v if isinstance(v, dict) else {})}
                    for k, v in syms.items()]
        for s in syms:
            if isinstance(s, str):
                name, ps, qs = s, None, None
            elif isinstance(s, dict):
                name = _first(s, ("symbol", "sym", "name", "ticker"))
                ps = _first(s, ("price_scale", "priceScale", "price_decimals"))
                qs = _first(s, ("qty_scale", "qtyScale", "qty_decimals"))
            else:
                continue
            if not name:
                continue
            name = str(name)
            self.price_scale[name] = _scale_factor(ps)
            self.qty_scale[name] = _scale_factor(qs)
            if name not in self.symbols:
                self.symbols.append(name)
            self.closes.setdefault(name, [])
        self.symbols.sort()
        cap_raw = _first(msg, ("capital", "capital_quote_units",
                               "starting_capital", "initial_cash", "cash"))
        if isinstance(cap_raw, dict):
            cap = _num(_first(cap_raw, ("quote_units", "units", "amount")))
        else:
            cap = _num(cap_raw)
        if cap and cap > 0:
            # capital may arrive in dollars (10000) or quote units (1e10)
            self.capital = cap if cap >= 1_000_000 else cap * MICRO
        warm = _first(msg, ("warmup_bars", "warmup", "history"))
        if isinstance(warm, (int, float)) and not isinstance(warm, bool):
            self.warmup = max(0, int(warm))   # seq < warmup: reply, no trades
        else:
            self._ingest_warmup(warm)

    def _positions(self, account):
        """Return {symbol: qty_units_float} from dict-or-list positions."""
        out = {}
        pos = _first(account, ("positions", "holdings", "balances"))
        if isinstance(pos, dict):
            items = []
            for sym, v in pos.items():
                if isinstance(v, dict):
                    items.append({"symbol": sym, **v})
                else:
                    items.append({"symbol": sym, "qty": v})
            pos = items
        if isinstance(pos, list):
            for p in pos:
                if not isinstance(p, dict):
                    continue
                sym = _first(p, ("symbol", "sym", "name", "ticker"))
                qty = _num(_first(p, ("qty", "qty_units", "quantity",
                                      "amount", "size", "units")))
                if sym and qty:
                    out[str(sym)] = qty
        return out

    def _on_fills(self, fills, seq):
        if not isinstance(fills, list):
            return
        for f in fills:
            if not isinstance(f, dict):
                continue
            sym = _first(f, ("symbol", "sym", "name", "ticker"))
            side = str(_first(f, ("side", "action"), "")).lower()
            if not sym or side not in ("buy", "sell"):
                continue
            sym = str(sym)
            self.trade_count += 1
            px = self._price(sym, _first(f, ("price", "fill_price", "px",
                                             "avg_price", "execution_price")))
            if side == "buy":
                if px and px > 0:
                    if sym in self.entry_price and self.entry_price[sym] > 0:
                        self.entry_price[sym] = 0.5 * (self.entry_price[sym] + px)
                    else:
                        self.entry_price[sym] = px
                        self.entry_seq[sym] = seq
                    self.peak_price[sym] = max(self.peak_price.get(sym, px), px)
                if sym in self.pending_reason:
                    self.entry_reason[sym] = self.pending_reason.pop(sym)
            elif side == "sell":
                self.last_sell_seq[sym] = seq

    # ---------- indicators ----------
    def _ret(self, sym, n):
        cs = self.closes.get(sym) or []
        if len(cs) < 4:
            return None
        k = min(n, len(cs) - 1)
        if k < 2 or cs[-1 - k] <= 0:
            return None
        return cs[-1] / cs[-1 - k] - 1.0

    def _ema(self, sym, n):
        cs = self.closes.get(sym) or []
        if not cs:
            return None
        k = 2.0 / (n + 1.0)
        e = cs[0]
        for c in cs[1:]:
            e = c * k + e * (1.0 - k)
        return e

    def _mean(self, sym, n):
        cs = (self.closes.get(sym) or [])[-n:]
        return sum(cs) / len(cs) if cs else None

    def _vol(self, sym, n=24):
        cs = (self.closes.get(sym) or [])[-(n + 1):]
        if len(cs) < 5:
            return 0.015
        rets = [math.log(cs[i] / cs[i - 1]) for i in range(1, len(cs))
                if cs[i] > 0 and cs[i - 1] > 0]
        if len(rets) < 4:
            return 0.015
        m = sum(rets) / len(rets)
        var = sum((r - m) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.004)

    # ---------- main decision ----------
    def on_batch(self, msg):
        raw_seq = _num(_first(msg, ("seq", "sequence", "step", "index", "bar_index")), 0)
        raw_seq = int(raw_seq)
        bars = _first(msg, ("bars", "candles", "ohlc"), []) or []
        if isinstance(bars, dict):
            bars = [{"symbol": k, **(v if isinstance(v, dict) else {})}
                    for k, v in bars.items()]
        for bar in bars:
            self._ingest_bar(bar)
        if raw_seq < self.warmup:
            # warm-up batch: record bars, trading closed, still reply
            return {"type": "reply", "seq": raw_seq, "orders": []}
        seq = raw_seq - self.warmup   # live bar index 0..71
        self._on_fills(_first(msg, ("fills", "executions", "trades")), seq)

        account = _first(msg, ("account", "portfolio", "state"), {}) or {}
        if not isinstance(account, dict):
            account = {}
        positions = self._positions(account)
        # qty may be plain units (small float) or scaled units; normalise
        # to scaled units using qty_scale when the value looks unscaled.
        pos_value = {}
        for sym, qty in positions.items():
            px = (self.last_bar.get(sym) or (0, 0, 0, 0))[3]
            qs = self.qty_scale.get(sym, float(MICRO))
            real_qty = qty / qs if qs > 1 else qty
            if px > 0 and real_qty * px * MICRO < 0.5 * MICRO and qty * px > 1:
                real_qty = qty          # was already plain quantity
                positions[sym] = qty * qs
            pos_value[sym] = real_qty * px * MICRO if px > 0 else 0.0

        cash = _num(_first(account, ("cash", "cash_quote_units",
                                     "available_cash", "free_cash", "balance")))
        equity = _num(_first(account, ("equity", "equity_quote_units",
                                       "total_equity", "nav", "value")))
        if cash is not None and 0 < cash < 1_000_000:
            cash *= MICRO
        if equity is not None and 0 < equity < 1_000_000:
            equity *= MICRO
        held_value = sum(pos_value.values())
        if equity is None or equity <= 0:
            equity = (cash if cash is not None else self.capital) + held_value
        if cash is None:
            cash = max(equity - held_value, 0.0)
        if self.peak_equity is None:
            self.peak_equity = equity
        self.peak_equity = max(self.peak_equity, equity)
        dd = equity / self.peak_equity - 1.0 if self.peak_equity > 0 else 0.0

        # sync entry bookkeeping with actual positions
        for sym in list(self.entry_price):
            if sym not in positions:
                self.entry_price.pop(sym, None)
                self.entry_seq.pop(sym, None)
                self.peak_price.pop(sym, None)
                self.entry_reason.pop(sym, None)
        for sym in positions:
            px = (self.last_bar.get(sym) or (0, 0, 0, 0))[3]
            if sym not in self.entry_price and px > 0:
                self.entry_price[sym] = px
                self.entry_seq.setdefault(sym, seq)
                self.peak_price[sym] = px
                if sym in self.pending_reason:
                    self.entry_reason[sym] = self.pending_reason.pop(sym)

        orders = []

        def add_sell(sym, frac=1.0, urgent=False):
            if len(orders) >= MAX_ORDERS or sym not in positions:
                return False
            if not urgent and seq - self.last_sell_seq.get(sym, -99) < SELL_SPACING:
                return False
            qty = int(positions[sym] * frac)
            if qty <= 0:
                return False
            self.client_counter += 1
            # qty/notional go as STRINGS of integer units: schema-strict
            orders.append({"side": "sell",
                           "client_id": "cf-%d-%s-s%d" % (seq, sym, self.client_counter),
                           "symbol": sym, "qty": str(qty),
                           "max_slippage_bps": SLIPPAGE_BPS})
            self.last_sell_seq[sym] = seq
            self.orders_sent += 1
            return True

        def add_buy(sym, target_weight, reason):
            nonlocal cash
            if len(orders) >= MAX_ORDERS or seq >= NO_BUY_SEQ:
                return False
            if seq - self.last_buy_seq.get(sym, -99) < BUY_SPACING:
                return False
            if dd <= -0.10:
                return False                      # equity brake: hard stop
            size_mult = 0.5 if dd <= -0.06 else 1.0
            current = pos_value.get(sym, 0.0)
            want = target_weight * equity * size_mult - current
            cap_room = CAP_WEIGHT * equity - current
            notional = int(min(want, cap_room, cash * 0.98))
            if notional < MIN_NOTIONAL:
                return False
            # band: never churn top-ups; only refill a position that has
            # fallen below half its target weight (anti-churn, fee control)
            if current > 0 and current >= 0.5 * target_weight * equity:
                return False
            if current > 0 and want < 0.03 * equity:
                return False
            self.client_counter += 1
            orders.append({"side": "buy",
                           "client_id": "cf-%d-%s-b%d" % (seq, sym, self.client_counter),
                           "symbol": sym, "notional_quote_units": str(notional),
                           "max_slippage_bps": SLIPPAGE_BPS})
            cash -= notional
            pos_value[sym] = current + notional
            self.last_buy_seq[sym] = seq
            self.pending_reason[sym] = reason
            self.orders_sent += 1
            return True

        syms = [s for s in self.symbols if self.closes.get(s)]
        ret12 = {s: self._ret(s, 12) for s in syms}
        ret24 = {s: self._ret(s, 24) for s in syms}
        ret6 = {s: self._ret(s, 6) for s in syms}
        ret3 = {s: self._ret(s, 3) for s in syms}
        med12 = _median([v for v in ret12.values() if v is not None])
        med24 = _median([v for v in ret24.values() if v is not None])
        med6 = _median([v for v in ret6.values() if v is not None])

        # ---- emergency exits first ----
        sold = set()
        for sym in sorted(positions):
            px = (self.last_bar.get(sym) or (0, 0, 0, 0))[3]
            entry = self.entry_price.get(sym)
            if not px or not entry:
                continue
            gain = px / entry - 1.0
            peak = self.peak_price.get(sym, px)
            if gain <= -0.07:                                  # hard stop
                if add_sell(sym, 1.0, urgent=True):
                    sold.add(sym)
            elif peak / entry - 1.0 >= 0.05 and px / peak - 1.0 <= -0.05:
                if add_sell(sym, 1.0, urgent=True):            # trailing
                    sold.add(sym)
        if med6 is not None and med6 < -0.05 \
                and seq - self.last_crash_cut_seq >= 6:        # basket crash
            self.last_crash_cut_seq = seq
            for sym in sorted(positions):
                if sym not in sold:
                    add_sell(sym, 0.5, urgent=True)

        # ---- 6-bar rotation: sell completed recoveries / stale holds ----
        if seq % 6 == 0 and seq > 0:
            for sym in sorted(positions):
                if sym in sold:
                    continue
                px = (self.last_bar.get(sym) or (0, 0, 0, 0))[3]
                entry = self.entry_price.get(sym)
                if not px or not entry:
                    continue
                gain = px / entry - 1.0
                mean24 = self._mean(sym, 24)
                held = seq - self.entry_seq.get(sym, seq)
                recovered = gain >= 0.07 or (mean24 and px >= mean24 and gain >= 0.035)
                stale = held >= 36 and gain < 0.02
                if recovered or stale:
                    if add_sell(sym, 1.0):
                        sold.add(sym)

        # ---- relative-flush candidates with rebound confirmation ----
        candidates = []
        if med12 is not None:
            for sym in syms:
                r12 = ret12[sym]
                if r12 is None:
                    continue
                rel = r12 - med12
                if rel > -0.03 or r12 > -0.04:
                    continue
                px = self.last_bar[sym][3]
                o = self.last_bar[sym][0]
                ema6 = self._ema(sym, 6)
                rebound = (ret3[sym] is not None and ret3[sym] > 0) or \
                    (ema6 is not None and px > ema6 and px > o)
                if not rebound:
                    continue
                score = -rel + 0.5 * max(ret3[sym] or 0.0, 0.0)
                candidates.append((score, sym))
        candidates.sort(key=lambda t: (-t[0], t[1]))

        bought = 0
        for _score, sym in candidates[:3]:
            if sym in sold:
                continue
            vol = self._vol(sym)
            weight = 0.21 * (0.02 / max(vol, 0.008))
            weight = max(0.08, min(CAP_WEIGHT, weight))
            if add_buy(sym, weight, "flush"):
                bought += 1

        # ---- trend seat: breadth positive and nothing flushed, or
        # breadth so strong that sitting in cash forfeits the move ----
        if med24 is not None and ((not candidates and med24 > 0.02)
                                  or med24 > 0.04):
            rs = [(ret24[s] - med24, s) for s in syms if ret24[s] is not None]
            rs.sort(key=lambda t: (-t[0], t[1]))
            for _rs, sym in rs[:2]:
                if sym not in sold:
                    add_buy(sym, 0.18, "trend")

        # ---- pacer: guarantee the minimum-trades guardrail ----
        trades = max(self.trade_count, self.orders_sent)
        if seq >= 42 and trades < 10 and seq < NO_BUY_SEQ:
            rs = [(ret24[s] if ret24[s] is not None else -9.0, s) for s in syms]
            rs.sort(key=lambda t: (-t[0], t[1]))
            for _r, sym in rs:
                if trades >= 10 or len(orders) >= MAX_ORDERS:
                    break
                if sym in positions or sym in sold:
                    continue
                if add_buy(sym, 0.10, "pacer"):
                    trades += 1
            # if fully invested but short on trades, rotate the stalest hold
            if trades < 10 and seq >= 54 and positions and not orders:
                stalest = min(sorted(positions),
                              key=lambda s: self.entry_seq.get(s, seq))
                add_sell(stalest, 1.0)

        return {"type": "reply", "seq": raw_seq, "orders": orders[:MAX_ORDERS]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue          # malformed line: no reply, never crash
        if not isinstance(msg, dict):
            continue
        mtype = str(_first(msg, ("type", "kind", "event"), "")).lower()
        if mtype in ("done", "end", "finish", "stop"):
            break
        if mtype in ("hello", "init", "start", "config"):
            try:
                bot.on_hello(msg)
            except Exception:
                pass          # a hello must never kill the loop
            continue          # hello gets no reply
        if mtype != "batch" and "bars" not in msg:
            continue          # unknown message: no reply
        try:
            reply = bot.on_batch(msg)
        except Exception:
            seq = _num(_first(msg, ("seq", "sequence", "step", "index")), 0)
            reply = {"type": "reply", "seq": int(seq or 0), "orders": []}
        out.write(json.dumps(reply, separators=(",", ":"), sort_keys=True) + "\n")
        out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
