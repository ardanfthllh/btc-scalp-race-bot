"""btc-scalp-race-bot v3: a staged trend-rider with a disciplined scalp filler.

Trades one symbol (cbBTC/USDC) on 1-minute bars through the
agent-fun/bars-replay/v1 protocol, using the vendored makefun_bars shim.
Python 3.13, standard library only, no network, no wall clock, no
randomness: every decision is a pure function of the bars seen so far, so
two runs on the same window send byte-identical orders.

Why v3 exists: v2 (30-minute momentum, full-size entry, +3% take-profit,
-0.8% stop) LOST $11.20 on this race's dev window (30 Nov 10:00 UTC to
1 Dec 10:00 UTC) even though the window itself rose +2.9%. The window is
choppy -- the biggest 60-minute rise is only +1.9% -- so a +3% target
almost never lands while the -0.8% stop gets hit again and again, and
dip-buying into down-moves bleeds on the filler side too. v3 is built
around that lesson:

1. RIDE (trend): enter only when the move is broad and still going --
   trailing 60-minute return >= +0.70%, trailing 15-minute return still
   >= +0.10% (not an exhausted spike), and the close above EMA(60) (the
   regime filter). Enter in two stages: half the cash first, the rest
   only if the trade is already +0.35% within 12 bars (pyramid winners,
   never average losers). Exit at +2.00% take-profit, at -0.60%
   stop-loss, on a -0.70% trailing stop from the peak close, after 120
   bars, or as soon as the close falls back below EMA(60) (the trend
   broke). The blended entry price comes from the fills, so the
   scale-in leg is priced in.

2. SCALP (trade count): while flat and with no ride signal, buy the
   $100 minimum only in an uptrend (close above EMA(60)) -- never catch
   a falling knife -- on a 3-minute dip of -0.20% or more that has
   already started to bounce (last 1-minute return positive), or on an
   EMA(3) cross above EMA(8). Exit at +0.30% take-profit, -0.20%
   stop-loss, after 12 bars, or on an EMA(3) cross back below EMA(8).
   The old burst-chase trigger is gone: buying a 5-minute spike is
   buying the top. After a scalp stop-loss the bot waits 3 bars before
   the next scalp entry. If a ride signal fires while a scalp is open,
   the scalp is sold at once so the ride can enter on the next bar.

A full-size round trip costs about 26 bps in fees, slippage and pool
impact, so a scalp has to clear that to pay; the scalps exist to keep
the bot above the race guardrail of 20 trades per 240-bar window, and
the rides are where the money comes from. Orders carry
max_slippage_bps 100 (1% past the latest close), so a fill far past the
close is refused and retried on the next bar instead of chased.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- ride (trend) parameters: fractions of price, bars ----------------------
TREND_EMA = 60            # regime filter: rides and scalps need close above this
RIDE_LONG_N = 60          # bars of the long momentum lookback
RIDE_LONG_MIN = 0.007     # trailing 60-minute return that arms a ride
RIDE_SHORT_N = 15         # bars of the confirmation lookback
RIDE_SHORT_MIN = 0.001    # trailing 15-minute return still positive
RIDE_FIRST_FRAC = 0.5     # share of cash in the first (probe) leg
RIDE_ADD_GAIN = 0.0035    # gain from the probe fill that triggers the add leg
RIDE_ADD_WITHIN = 12      # bars after entry in which the add leg may fire
RIDE_TP = 0.02            # ride take-profit from the blended entry price
RIDE_SL = 0.006           # ride stop-loss from the blended entry price
RIDE_TRAIL = 0.007        # ride trailing stop from the peak close since entry
RIDE_MAXHOLD = 120        # ride bars held at most

# --- scalp (filler) parameters ----------------------------------------------
SCALP_NOTIONAL = 100_000_000   # $100 in quote units: the minimum buy
SCALP_DIP_N = 3                 # bars of the dip lookback
SCALP_DIP = 0.002               # 3-minute dip that triggers a scalp buy
SCALP_TP = 0.003                # scalp take-profit from the fill price
SCALP_SL = 0.002                # scalp stop-loss from the fill price
SCALP_MAXHOLD = 12              # scalp bars held at most
SCALP_COOLDOWN = 3              # bars to skip scalp entries after a scalp stop-loss

EMA_FAST = 3
EMA_SLOW = 8

MAX_SLIPPAGE_BPS = 100


class TrendState:
    """Closes plus the three EMAs the strategy reads. Bar-derived only."""

    def __init__(self):
        self.closes = []            # closes in price-scale units, oldest first
        self.fast = None            # EMA(3)
        self.slow = None            # EMA(8)
        self.trend = None           # EMA(60): the regime filter
        self.prev_fast = None
        self.prev_slow = None

    def _step(self, value, span):
        if value is None:
            return float(self.closes[-1])
        k = 2.0 / (span + 1)
        return self.closes[-1] * k + value * (1.0 - k)

    def add_bar(self, close):
        self.prev_fast = self.fast
        self.prev_slow = self.slow
        self.closes.append(close)
        if self.fast is None:
            self.fast = float(close)
            self.slow = float(close)
            self.trend = float(close)
            self.prev_fast = self.fast
            self.prev_slow = self.slow
        else:
            self.fast = self._step(self.fast, EMA_FAST)
            self.slow = self._step(self.slow, EMA_SLOW)
            self.trend = self._step(self.trend, TREND_EMA)

    def ret(self, n):
        """Return over the last n bars, or None before n bars exist."""
        if len(self.closes) <= n:
            return None
        return self.closes[-1] / self.closes[-1 - n] - 1.0

    def last_bar_ret(self):
        if len(self.closes) < 2:
            return None
        return self.closes[-1] / self.closes[-2] - 1.0

    def cross_up(self):
        if self.prev_fast is None:
            return False
        return self.prev_fast <= self.prev_slow and self.fast > self.slow

    def cross_down(self):
        if self.prev_fast is None:
            return False
        return self.prev_fast >= self.prev_slow and self.fast < self.slow

    def above_trend(self):
        if self.trend is None:
            return False
        return self.closes[-1] > self.trend

    def ride_signal(self):
        """Broad move, still going, in an uptrend regime."""
        long_ret = self.ret(RIDE_LONG_N)
        if long_ret is None or long_ret < RIDE_LONG_MIN:
            return False
        short_ret = self.ret(RIDE_SHORT_N)
        if short_ret is None or short_ret < RIDE_SHORT_MIN:
            return False
        return self.above_trend()

    def scalp_signal(self):
        """Dip that has started to bounce, or a fast EMA cross, in an uptrend."""
        if not self.above_trend():
            return False
        dip = self.ret(SCALP_DIP_N)
        bounce = self.last_bar_ret()
        if dip is not None and dip <= -SCALP_DIP and bounce is not None and bounce > 0:
            return True
        return self.cross_up()


class ScalpBot:
    """One symbol, one position, two modes. All state is bar-derived."""

    def __init__(self, hello):
        self.symbol = hello["symbols"][0]["symbol"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.trend = TrendState()
        # Open-position bookkeeping, set from fills (never from decisions):
        self.mode = None            # "ride" | "scalp" | None
        self.entry_price = 0        # blended fill price of the open position
        self.entry_qty = 0          # base units held at the blended entry
        self.entry_bar = -1         # seq of the batch that carried the first fill
        self.peak = 0               # highest close since entry
        self.added = False          # the ride's second leg already filled
        self.scalp_cooldown_until = -1  # seq before which no scalp entry
        self._next_id = 1
        self._orders = {}           # client_id -> ("buy", mode)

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
        cid = self._client_id("r" if mode == "ride" else "s")
        self._orders[cid] = ("buy", mode)
        return {"side": "buy", "client_id": cid, "symbol": self.symbol,
                "notional_quote_units": size, "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _sell_all(self, state):
        held = state.positions.get(self.symbol)
        if held is None or held.qty <= 0:
            return None
        cid = self._client_id("x")
        return {"side": "sell", "client_id": cid, "symbol": self.symbol,
                "qty": held.qty, "max_slippage_bps": MAX_SLIPPAGE_BPS}

    # -- fills ----------------------------------------------------------------
    def _fold_fills(self, state, batch):
        for fill in batch["fills"]:
            if fill["symbol"] != self.symbol or fill["status"] != "filled":
                continue
            if fill["side"] == "buy":
                kind = self._orders.pop(fill["client_id"], ("buy", "scalp"))
                price = int(fill["price"])
                qty = int(fill["qty"])
                if self.mode is None or self.entry_qty == 0:
                    self.mode = kind[1]
                    self.entry_price = price
                    self.entry_qty = qty
                    self.entry_bar = state.seq
                    self.peak = price
                    self.added = False
                else:
                    # Second leg of a ride: blend the entry price by quantity.
                    total = self.entry_qty + qty
                    self.entry_price = (self.entry_price * self.entry_qty
                                        + price * qty) // total
                    self.entry_qty = total
                    self.added = True
            else:  # sell
                if self.symbol not in state.positions:
                    self.mode = None
                    self.entry_price = 0
                    self.entry_qty = 0
                    self.entry_bar = -1
                    self.peak = 0
                    self.added = False

    # -- decisions ------------------------------------------------------------
    def _ride_exit(self, state, close):
        """Why a ride position should close now, or None to hold."""
        ret = (close - self.entry_price) / self.entry_price
        if ret >= RIDE_TP:
            return "take-profit"
        if ret <= -RIDE_SL:
            return "stop-loss"
        if (close - self.peak) / self.peak <= -RIDE_TRAIL:
            return "trailing-stop"
        if state.seq - self.entry_bar >= RIDE_MAXHOLD:
            return "time-exit"
        if not self.trend.above_trend():
            return "trend-broken"
        return None

    def _scalp_exit(self, state, close, ride_signal):
        """Why a scalp position should close now, or None to hold."""
        if ride_signal:
            return "ride-evicts"
        ret = (close - self.entry_price) / self.entry_price
        if ret >= SCALP_TP:
            return "take-profit"
        if ret <= -SCALP_SL:
            return "stop-loss"
        if state.seq - self.entry_bar >= SCALP_MAXHOLD:
            return "time-exit"
        if self.trend.cross_down():
            return "ema-cross-down"
        if not self.trend.above_trend():
            return "trend-broken"
        return None

    def _decide_holding(self, state, close, ride_signal):
        if close > self.peak:
            self.peak = close
        if self.mode == "ride":
            if self._ride_exit(state, close) is not None:
                order = self._sell_all(state)
                return [order] if order else []
            # Pyramid a winner: add the rest of the cash once the probe
            # leg is in profit and the fast EMA still leads the slow one.
            if not self.added:
                gain = (close - self.entry_price) / self.entry_price
                fresh = state.seq - self.entry_bar <= RIDE_ADD_WITHIN
                if gain >= RIDE_ADD_GAIN and fresh and self.trend.fast > self.trend.slow:
                    order = self._buy(state, state.cash, "ride")
                    return [order] if order else []
            return []
        # scalp position
        reason = self._scalp_exit(state, close, ride_signal)
        if reason is not None:
            if reason == "stop-loss":
                self.scalp_cooldown_until = state.seq + SCALP_COOLDOWN
            order = self._sell_all(state)
            return [order] if order else []
        return []

    def _decide_flat(self, state, ride_signal):
        # Flat: the ride always has priority over a scalp entry.
        if ride_signal:
            order = self._buy(state, int(state.cash * RIDE_FIRST_FRAC), "ride")
            return [order] if order else []
        if state.seq < self.scalp_cooldown_until:
            return []
        if self.trend.scalp_signal():
            order = self._buy(state, SCALP_NOTIONAL, "scalp")
            return [order] if order else []
        return []

    # -- protocol callbacks ---------------------------------------------------
    def on_batch(self, state, batch):
        # First, fold in this batch's fills: they set the position's bookkeeping.
        self._fold_fills(state, batch)

        bar = None
        for candidate in batch["bars"]:
            if candidate["symbol"] == self.symbol:
                bar = candidate
                break
        if bar is not None:
            self.trend.add_bar(int(bar["c"]))

        # Warm-up bars build history only; a batch without our bar decides nothing.
        if state.warming_up or bar is None:
            return []

        close = int(bar["c"])
        ride_signal = self.trend.ride_signal()
        held = state.positions.get(self.symbol)
        if held is not None and held.qty > 0:
            return self._decide_holding(state, close, ride_signal)
        return self._decide_flat(state, ride_signal)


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
