"""Turtle Trend-Rotation bot for the stocks-race-24h make.fun bounty.

Trades four tokenized stocks (NVDAX, QQQX, SPYX, TSLAX) minute by minute on the
agent-fun/bars-replay/v1 protocol: one hello, one batch of 1-minute bars per
minute, one reply per batch echoing its seq. Orders decided on a batch fill at
the next bar's open, so every decision is made from closes already seen.

Strategy (two independent sleeves, combined per symbol, each capped well under
the 50%-of-equity position limit):

1. Trend sleeve (per symbol): a fast/slow EMA crossover on 1-minute closes
   (EMA 20 over EMA 60) confirmed by a trailing 60-bar return above +40 bps.
   On entry it buys 25% of equity. It exits in full on a cross back, on a
   stop-loss of -0.8% against its own cost basis, or on a 1.0% trailing stop
   from the peak close since entry. Winners are harvested with a laddered
   take-profit (sell a third near +1%, +2% and +3% against cost), and strength
   is pressed with up to two scale-in adds of half size while the trailing
   60-bar return stays above +80 bps. A 15-bar cooldown follows a full exit.

2. Rotation sleeve: every 120 bars it ranks the four symbols by trailing
   60-bar return and holds the top two (only those with a positive return),
   20% of equity each, selling anything that drops out of the top two. A
   symbol joins only if it has actually moved recently — its mean absolute
   1-minute log return over the last 60 bars must be at least 0.5 bps — so
   the sleeve does not churn flat pools whose tiny wiggles cannot pay the
   ~35 bps a round trip costs.

No new entries are opened after batch 1380, so late positions are not forced
into the end-of-window flatten at a bad price. The bot is long only, holds at
most 25% + 20% = 45% of equity in any one symbol, never trades more than the
cash it holds, and sizes every order so the 10 bps fee, 5 bps slippage and
pool price impact stay small next to the move it is chasing.

Everything is deterministic: pure functions of the bars seen, no wall clock,
no network, no files, no randomness. The same bars always produce the same
orders.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

# --- strategy parameters (tuned on the frozen dev window, kept off the edges) ---
FAST_N = 20            # fast EMA length (bars)
SLOW_N = 60            # slow EMA length (bars)
MOM_N = 60             # trailing-return window for the entry filter (bars)
MOM_THR_BPS = 40       # entry needs trailing MOM_N-bar return above this (bps)
TREND_SIZE = 0.25      # trend sleeve target, fraction of equity per symbol
ROT_SIZE = 0.20        # rotation sleeve target, fraction of equity per symbol
STOP_LOSS = 0.008      # full exit when sleeve return falls below -0.8%
TRAIL_STOP = 0.01      # full exit when close falls 1.0% below the peak since entry
TP_LADDER = ((0.01, 0.34), (0.02, 0.33), (0.03, 0.33))  # (return, fraction sold)
ADD_THR_BPS = 80       # scale-in while trailing return stays above this (bps)
ADD_FRAC = 0.5         # each scale-in adds half the trend target
MAX_ADDS = 2           # scale-ins per trend entry
COOLDOWN_BARS = 15     # bars to wait after a full trend exit before re-entering
LAST_ENTRY_SEQ = 1380  # no new entries after this batch
ROT_EVERY = 120        # rotation rebalance period (bars)
ROT_TOP_K = 2          # rotation holds this many symbols
ROT_MOM_N = 60         # rotation ranking window (bars)
VOL_WINDOW = 60        # window for the rotation activity filter (bars)
VOL_ROT_MIN_BPS = 0.5  # rotation needs mean |1-min log return| above this (bps)
MAX_SLIPPAGE_BPS = 300  # orders are rejected if the fill moves this far past the close
MIN_NOTIONAL = 1_000_000  # 1 USDC in quote units
MAX_POS_WEIGHT = 0.48  # never let buys take a symbol above 48% of equity


class Sleeve:
    """One sleeve's holdings, tracked from the fills the harness reports.

    A sleeve only ever sells quantity it owns, so its books stay exact even
    when the other sleeve trades the same symbol in the same reply.
    """

    def __init__(self):
        self.qty = {}   # symbol -> raw quantity held
        self.cost = {}  # symbol -> quote units spent on it (fees included)

    def fold(self, fills):
        """Fold this batch's fills into the sleeve's books."""
        for fill in fills:
            if fill.get("status") != "filled":
                continue
            symbol = fill["symbol"]
            qty = int(fill["qty"])
            notional = int(fill["notional_quote_units"])
            if fill["side"] == "buy":
                self.qty[symbol] = self.qty.get(symbol, 0) + qty
                self.cost[symbol] = self.cost.get(symbol, 0) + notional
            else:
                old_qty = self.qty.get(symbol, 0)
                old_cost = self.cost.get(symbol, 0)
                left = old_qty - qty
                if left <= 0:
                    self.qty.pop(symbol, None)
                    self.cost.pop(symbol, None)
                else:
                    self.qty[symbol] = left
                    self.cost[symbol] = old_cost * left // old_qty

    def value(self, state, symbol):
        """What the sleeve holds of the symbol is worth at its latest close."""
        return state.value(symbol, self.qty.get(symbol, 0))

    def ret(self, state, symbol):
        """Return of the sleeve's holding against its own cost, or None."""
        cost = self.cost.get(symbol, 0)
        if not cost or symbol not in self.qty:
            return None
        return self.value(state, symbol) / cost - 1.0


class Bot:
    def __init__(self, state):
        self.symbols = [s["symbol"] for s in state.hello["symbols"]]
        self.closes = {s: [] for s in self.symbols}
        self.abs_rets = {s: [] for s in self.symbols}  # |1-min log ret| in bps, last 60
        self.ema_fast = {}
        self.ema_slow = {}
        self.prev_fast = {}
        self.prev_slow = {}
        self.trend = Sleeve()
        self.rotation = Sleeve()
        self.cid_by_tag = {}  # client_id -> sleeve tag ("T" or "R")
        self._next_cid = 1
        self.trend_state = {
            s: {"peak": 0, "cool": 0, "tp_done": set(), "adds": 0}
            for s in self.symbols
        }
        self.rot_next = ROT_EVERY

    def _cid(self, tag):
        cid = "%s%d" % (tag, self._next_cid)
        self._next_cid += 1
        self.cid_by_tag[cid] = tag
        return cid

    def _fold_fills(self, fills):
        t_fills = []
        r_fills = []
        for fill in fills:
            tag = self.cid_by_tag.get(fill.get("client_id", ""))
            if tag == "T":
                t_fills.append(fill)
            elif tag == "R":
                r_fills.append(fill)
        self.trend.fold(t_fills)
        self.rotation.fold(r_fills)

    def _position_qty(self, state, symbol):
        holding = state.positions.get(symbol)
        return holding.qty if holding is not None else 0

    def on_batch(self, state, batch):
        if state.warming_up:
            return []
        self._fold_fills(batch.get("fills", []))

        # Roll the bars into per-symbol close history and EMAs.
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            if symbol not in self.closes:
                continue
            close = int(bar["c"])
            hist = self.closes[symbol]
            if hist:
                prev = hist[-1]
                move = abs(math.log(close / prev)) * 10000 if prev > 0 else 0.0
                window = self.abs_rets[symbol]
                window.append(move)
                if len(window) > VOL_WINDOW:
                    window.pop(0)
            self.closes[symbol].append(close)
            alpha_fast = 2.0 / (FAST_N + 1)
            alpha_slow = 2.0 / (SLOW_N + 1)
            prev_fast = self.ema_fast.get(symbol)
            prev_slow = self.ema_slow.get(symbol)
            if prev_fast is not None:
                self.prev_fast[symbol] = prev_fast
            if prev_slow is not None:
                self.prev_slow[symbol] = prev_slow
            self.ema_fast[symbol] = close if prev_fast is None else (
                alpha_fast * close + (1 - alpha_fast) * prev_fast)
            self.ema_slow[symbol] = close if prev_slow is None else (
                alpha_slow * close + (1 - alpha_slow) * prev_slow)

        seq = state.seq
        if seq < max(SLOW_N + 5, MOM_N + 1, ROT_MOM_N + 1):
            return []

        sells = []
        buys = []
        cash = state.cash
        equity = state.equity

        # --- rotation sleeve: rebalance every ROT_EVERY bars ---
        if seq >= self.rot_next and seq < LAST_ENTRY_SEQ:
            self.rot_next = seq + ROT_EVERY
            returns = {}
            for symbol in self.symbols:
                hist = self.closes[symbol]
                if len(hist) > ROT_MOM_N:
                    returns[symbol] = hist[-1] / hist[-1 - ROT_MOM_N] - 1.0
            ranked = sorted(returns, key=lambda s: -returns[s])
            want = []
            for s in ranked[:ROT_TOP_K]:
                if returns[s] <= 0:
                    continue
                window = self.abs_rets[s]
                vol = sum(window) / len(window) if window else 0.0
                if vol >= VOL_ROT_MIN_BPS:
                    want.append(s)
            for symbol in self.symbols:
                held_qty = self.rotation.qty.get(symbol, 0)
                if held_qty > 0 and symbol not in want:
                    sells.append({
                        "side": "sell", "symbol": symbol, "qty": held_qty,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        "client_id": self._cid("R"),
                    })
                elif symbol in want:
                    target = int(equity * ROT_SIZE)
                    current = self.rotation.value(state, symbol)
                    if target - current > 2 * MIN_NOTIONAL:
                        room = int(equity * MAX_POS_WEIGHT) - state.value(
                            symbol, self._position_qty(state, symbol))
                        notional = min(target - current, cash, room)
                        if notional >= MIN_NOTIONAL:
                            buys.append({
                                "side": "buy", "symbol": symbol,
                                "notional_quote_units": notional,
                                "max_slippage_bps": MAX_SLIPPAGE_BPS,
                                "client_id": self._cid("R"),
                            })

        # --- trend sleeve: EMA crossover + momentum filter, per symbol ---
        for symbol in self.symbols:
            hist = self.closes[symbol]
            if len(hist) <= MOM_N or symbol not in self.ema_fast:
                continue
            close = hist[-1]
            ema_fast = self.ema_fast[symbol]
            ema_slow = self.ema_slow[symbol]
            prev_fast = self.prev_fast.get(symbol, ema_fast)
            prev_slow = self.prev_slow.get(symbol, ema_slow)
            mom_bps = (close / hist[-1 - MOM_N] - 1.0) * 10000
            cross_up = prev_fast < prev_slow and ema_fast >= ema_slow
            cross_down = prev_fast >= prev_slow and ema_fast < ema_slow
            st = self.trend_state[symbol]
            held_qty = self.trend.qty.get(symbol, 0)
            if held_qty > 0:
                ret = self.trend.ret(state, symbol)
                if close > st["peak"]:
                    st["peak"] = close
                if cross_down or (ret is not None and ret <= -STOP_LOSS) \
                        or close < st["peak"] * (1 - TRAIL_STOP):
                    sells.append({
                        "side": "sell", "symbol": symbol, "qty": held_qty,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        "client_id": self._cid("T"),
                    })
                    st["cool"] = seq + COOLDOWN_BARS
                    st["tp_done"] = set()
                    st["adds"] = 0
                    continue
                if ret is not None:
                    for k, (thr, frac) in enumerate(TP_LADDER):
                        if k not in st["tp_done"] and ret >= thr:
                            sell_qty = int(self.trend.qty.get(symbol, 0) * frac)
                            if sell_qty > 0 and state.value(symbol, sell_qty) >= MIN_NOTIONAL:
                                sells.append({
                                    "side": "sell", "symbol": symbol,
                                    "qty": sell_qty,
                                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                                    "client_id": self._cid("T"),
                                })
                                st["tp_done"].add(k)
                if st["adds"] < MAX_ADDS and mom_bps > ADD_THR_BPS \
                        and seq < LAST_ENTRY_SEQ:
                    current = self.trend.value(state, symbol)
                    target = int(equity * TREND_SIZE)
                    if target - current > 2 * MIN_NOTIONAL:
                        room = int(equity * MAX_POS_WEIGHT) - state.value(
                            symbol, self._position_qty(state, symbol))
                        notional = min(int(equity * TREND_SIZE * ADD_FRAC),
                                       cash, room, target - current)
                        if notional >= MIN_NOTIONAL:
                            buys.append({
                                "side": "buy", "symbol": symbol,
                                "notional_quote_units": notional,
                                "max_slippage_bps": MAX_SLIPPAGE_BPS,
                                "client_id": self._cid("T"),
                            })
                            st["adds"] += 1
            else:
                if seq >= LAST_ENTRY_SEQ or seq < st["cool"]:
                    continue
                if cross_up and mom_bps > MOM_THR_BPS:
                    target = int(equity * TREND_SIZE)
                    room = int(equity * MAX_POS_WEIGHT) - state.value(
                        symbol, self._position_qty(state, symbol))
                    notional = min(target, cash, room)
                    if notional >= MIN_NOTIONAL:
                        buys.append({
                            "side": "buy", "symbol": symbol,
                            "notional_quote_units": notional,
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                            "client_id": self._cid("T"),
                        })
                        st["peak"] = close
                        st["tp_done"] = set()
                        st["adds"] = 0

        # The buys of one reply may together spend at most the cash held.
        total_buys = sum(b["notional_quote_units"] for b in buys)
        if total_buys > cash:
            scale = cash / total_buys
            for buy in buys:
                buy["notional_quote_units"] = int(
                    buy["notional_quote_units"] * scale)
            buys = [b for b in buys
                    if b["notional_quote_units"] >= MIN_NOTIONAL]

        # Sells first so a reply never carries more than 16 orders.
        return (sells + buys)[:16]


def main():
    bot = None

    def on_hello(state):
        nonlocal bot
        bot = Bot(state)

    def on_batch(state, batch):
        return bot.on_batch(state, batch)

    makefun_bars.run(on_batch, on_hello=on_hello)


if __name__ == "__main__":
    main()
