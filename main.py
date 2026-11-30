"""btc-scalp-race-bot: a two-mode scalp bot for make.fun's BTC race bounties.

The bot trades one symbol (cbBTC/USDC) on 1-minute bars through the
agent-fun/bars-replay/v1 protocol, using the vendored makefun_bars shim for
the wire. It runs on Python 3.13, standard library only, with no network,
no wall clock and no randomness: every decision is a pure function of the
bars seen so far, so two runs on the same window send byte-identical orders.

Strategy (designed and tuned on both published dev windows, 1,440 1-minute
bars each, with the exact fill model: 4 bps fee, 2 bps slippage and
constant-product impact against each bar's open depth):

The market is mostly flat, tiny 1-minute noise (median |return| under
1 bp, ~30% of bars flat) with occasional multi-hour rallies, and a
full-size round trip costs about 44 bps. Short-horizon scalps cannot pay
for themselves, so the bot has two modes that share the single position
slot:

1. CORE (trend): when the trailing 30-minute return reaches +0.60% the
   bot buys with all of its cash and rides the move, exiting at +3.00%
   take-profit, at -0.80% stop-loss, or on a -1.00% trailing stop from the
   peak close since entry. This is where the money comes from: it catches
   the rare 2-4% rallies and otherwise stays out.

2. FILLER (trade count): while flat and with no core signal, the bot buys
   the $100 minimum on a short-horizon trigger -- a 3-minute dip of
   -0.20% or more, a 5-minute burst of +0.20% or more, or an EMA(3) cross
   above EMA(8) -- and exits at +0.20% take-profit, -0.30% stop-loss,
   after 10 bars, or on an EMA(3) cross back below EMA(8). These trades
   are roughly break-even after costs; their job is to keep the bot above
   the race guardrail of 20 trades per 240-bar window. If a core signal
   fires while a filler trade is open, the filler is sold at once so the
   core can enter on the next bar. After a filler stop-loss the bot waits
   5 bars before the next filler entry: the signal just failed, so an
   immediate re-entry on the same trigger would pay another round trip
   into the same adverse micro-move. Core entries are never cooled down.

A core signal always has priority over a filler entry. Orders carry
max_slippage_bps 100 (1% past the latest close), so a fill far past the
close is refused and retried on the next bar instead of chased.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy parameters (fractions, not bps) -------------------------------
CORE_LOOKBACK = 30          # bars of the core momentum lookback
CORE_THRESHOLD = 0.006      # trailing 30-minute return that arms the core
CORE_TP = 0.03              # core take-profit from the fill price
CORE_SL = 0.008             # core stop-loss from the fill price
CORE_TRAIL = 0.01           # core trailing stop from the peak close since entry

FILLER_NOTIONAL = 100_000_000   # $100 in quote units: the minimum buy
FILLER_DIP_N = 3                # bars of the dip lookback
FILLER_DIP = 0.002              # 3-minute dip that triggers a filler buy
FILLER_BURST_N = 5              # bars of the burst lookback
FILLER_BURST = 0.002            # 5-minute rise that triggers a filler buy
FILLER_TP = 0.002               # filler take-profit from the fill price
FILLER_SL = 0.003               # filler stop-loss from the fill price
FILLER_MAXHOLD = 10             # filler bars held at most
FILLER_COOLDOWN = 5             # bars to skip filler entries after a filler stop-loss

EMA_FAST = 3
EMA_SLOW = 8

MAX_SLIPPAGE_BPS = 100


class ScalpBot:
    """One symbol, one position, two modes. All state is bar-derived."""

    def __init__(self, hello):
        self.symbol = hello["symbols"][0]["symbol"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = []            # closes in price-scale units, oldest first
        self.ema_fast = None
        self.ema_slow = None
        self.prev_fast = None       # EMA values before the latest bar
        self.prev_slow = None
        # Open-position bookkeeping, set from fills (never from decisions):
        self.mode = None            # "core" | "filler" | None
        self.entry_price = 0        # fill price of the open position
        self.entry_bar = -1         # seq of the batch that carried the fill
        self.peak = 0               # highest close since entry
        self.filler_cooldown_until = -1  # seq before which no filler entry
        self._next_id = 1
        self._orders = {}           # client_id -> ("buy", mode)

    # -- indicators ---------------------------------------------------------
    def _update_indicators(self, close):
        k_fast = 2.0 / (EMA_FAST + 1)
        k_slow = 2.0 / (EMA_SLOW + 1)
        self.prev_fast = self.ema_fast
        self.prev_slow = self.ema_slow
        if self.ema_fast is None:
            self.ema_fast = float(close)
            self.ema_slow = float(close)
            self.prev_fast = self.ema_fast
            self.prev_slow = self.ema_slow
        else:
            self.ema_fast = close * k_fast + self.ema_fast * (1.0 - k_fast)
            self.ema_slow = close * k_slow + self.ema_slow * (1.0 - k_slow)
        self.closes.append(close)

    def _ema_cross_up(self):
        if self.prev_fast is None:
            return False
        return self.prev_fast <= self.prev_slow and self.ema_fast > self.ema_slow

    def _ema_cross_down(self):
        if self.prev_fast is None:
            return False
        return self.prev_fast >= self.prev_slow and self.ema_fast < self.ema_slow

    def _ret(self, n):
        """Return over the last n bars, or None before n bars exist."""
        if len(self.closes) <= n:
            return None
        return self.closes[-1] / self.closes[-1 - n] - 1.0

    def _core_signal(self):
        ret = self._ret(CORE_LOOKBACK)
        return ret is not None and ret >= CORE_THRESHOLD

    def _filler_signal(self):
        dip = self._ret(FILLER_DIP_N)
        if dip is not None and dip <= -FILLER_DIP:
            return True
        burst = self._ret(FILLER_BURST_N)
        if burst is not None and burst >= FILLER_BURST:
            return True
        return self._ema_cross_up()

    # -- orders --------------------------------------------------------------
    def _client_id(self, prefix):
        cid = "%s%d" % (prefix, self._next_id)
        self._next_id += 1
        return cid

    def _buy(self, state, notional, mode):
        room = state.weight_room(self.symbol)
        size = min(notional, state.cash, room)
        if size < self.min_notional:
            return None
        cid = self._client_id("c" if mode == "core" else "f")
        self._orders[cid] = ("buy", mode)
        return {"side": "buy", "client_id": cid, "symbol": self.symbol,
                "notional_quote_units": size, "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _sell_all(self, state):
        held = state.positions.get(self.symbol)
        if held is None or held.qty <= 0:
            return None
        cid = self._client_id("s")
        return {"side": "sell", "client_id": cid, "symbol": self.symbol,
                "qty": held.qty, "max_slippage_bps": MAX_SLIPPAGE_BPS}

    # -- protocol callbacks ---------------------------------------------------
    def on_batch(self, state, batch):
        # First, fold in this batch's fills: they set the position's bookkeeping.
        for fill in batch["fills"]:
            if fill["symbol"] != self.symbol or fill["status"] != "filled":
                continue
            if fill["side"] == "buy":
                kind = self._orders.pop(fill["client_id"], ("buy", "filler"))
                self.mode = kind[1]
                self.entry_price = int(fill["price"])
                self.entry_bar = state.seq
                self.peak = self.entry_price
            else:  # sell
                if self.symbol not in state.positions:
                    self.mode = None
                    self.entry_price = 0
                    self.entry_bar = -1
                    self.peak = 0

        bar = None
        for candidate in batch["bars"]:
            if candidate["symbol"] == self.symbol:
                bar = candidate
                break
        if bar is not None:
            self._update_indicators(int(bar["c"]))

        # Warm-up bars build history only; a batch without our bar decides nothing.
        if state.warming_up or bar is None:
            return []

        held = state.positions.get(self.symbol)
        close = int(bar["c"])
        core_signal = self._core_signal()

        if held is not None and held.qty > 0:
            if close > self.peak:
                self.peak = close
            ret = (close - self.entry_price) / self.entry_price
            if self.mode == "core":
                trail = (close - self.peak) / self.peak
                if ret >= CORE_TP or ret <= -CORE_SL or trail <= -CORE_TRAIL:
                    order = self._sell_all(state)
                    return [order] if order else []
                return []
            # filler position: a core signal evicts it so the core can enter.
            if core_signal:
                order = self._sell_all(state)
                return [order] if order else []
            cross_down = self._ema_cross_down()
            held_bars = state.seq - self.entry_bar
            if (ret >= FILLER_TP or ret <= -FILLER_SL
                    or held_bars >= FILLER_MAXHOLD or cross_down):
                if ret <= -FILLER_SL:
                    self.filler_cooldown_until = state.seq + FILLER_COOLDOWN
                order = self._sell_all(state)
                return [order] if order else []
            return []

        # Flat: the core always has priority over a filler entry.
        if core_signal:
            order = self._buy(state, state.cash, "core")
            return [order] if order else []
        if state.seq < self.filler_cooldown_until:
            return []
        if self._filler_signal():
            order = self._buy(state, FILLER_NOTIONAL, "filler")
            return [order] if order else []
        return []


def main():
    bot = None

    def on_hello(state):
        nonlocal bot
        bot = ScalpBot(state.hello)

    def on_batch(state, batch):
        return bot.on_batch(state, batch)

    makefun_bars.run(on_batch, on_hello=on_hello)


if __name__ == "__main__":
    main()
