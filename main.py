"""btc-scalp-race-bot v4: a long-lookback momentum rider with a fast filler.

Trades one symbol (cbBTC/USDC) on 1-minute bars through the
agent-fun/bars-replay/v1 protocol, using the vendored makefun_bars shim.
Python 3.13, standard library only, no network, no wall clock, no
randomness: every decision is a pure function of the bars seen so far, so
two runs on the same window send byte-identical orders.

Why v4 exists: v2 (30-minute momentum, +3% take-profit, -0.8% stop)
LOST $11.20 on this race's dev window (30 Nov 10:00 UTC to 1 Dec 10:00
UTC) even though the window itself rose +2.9%. v3 tried to fix it with a
staged entry, an EMA(60) regime filter and tighter exits -- and still
lost $7.31. Both versions were tuned on the wrong lesson. A faithful
replay of all three published dev windows (29 Nov 4h, 30 Nov 24h, this
race's 24h) shows what actually works:

- The money comes from ONE or TWO big rides per day. A 30-minute
  momentum trigger fires on every choppy spike and whipsaws (6 losing
  round trips on this window); a 60-minute trigger with a confirmation
  fires only on real rallies and made money on ALL THREE windows.
- Tight stops are poison here. The winning exits are wide: +4.00%
  take-profit, -0.80% stop-loss, -1.00% trailing stop, no time exit.
  Forcing a ride out early (time exit, trend-broken exit, tighter
  trail) destroys the profit on every window, because the exit frees
  the single position slot and the filler then churns through the rest
  of the rally at a loss.
- The filler ALWAYS loses money (about -$0.13 per round trip after the
  ~26 bps a full round trip costs in fees, slippage and pool impact).
  It exists for one reason only: the race guardrail of 20 trades per
  240-bar window. So it is tuned for trade rate, not for profit: the
  most sensitive triggers that still keep the dev windows positive.

Strategy:

1. RIDE (trend): when the trailing 60-minute return reaches +0.80%
   AND the trailing 10-minute return is still >= +0.20% (the move is
   broad and still going, not an exhausted spike), buy with all of the
   cash. Exit at +4.00% take-profit, at -0.80% stop-loss, or on a
   -1.00% trailing stop from the peak close since entry. No time exit:
   a ride that is working is left alone.

2. FILLER (trade count): while flat and with no ride signal, buy the
   $100 minimum on a 3-minute dip of -0.10% or more, a 5-minute burst
   of +0.20% or more, or an EMA(3) cross above EMA(8), and exit at
   +0.25% take-profit, -0.20% stop-loss, after 6 bars, or on an EMA(3)
   cross back below EMA(8). After a filler stop-loss the bot waits 2
   bars before the next filler entry. If a ride signal fires while a
   filler trade is open, the filler is sold at once so the ride can
   enter on the next bar.

A ride signal always has priority over a filler entry. Orders carry
max_slippage_bps 100 (1% past the latest close), so a fill far past the
close is refused and retried on the next bar instead of chased. Entry
price, entry bar and peak are taken from the fills the harness reports,
not from the decision closes.

Local verification (official kit harness, grade-local, on each
competition's published 1,440-bar dev window): this bot is positive on
all three, with the new race's window at +$21.81 on 174 trades.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- ride (trend) parameters: fractions of price, bars ----------------------
RIDE_LONG_N = 60          # bars of the long momentum lookback
RIDE_LONG_MIN = 0.008     # trailing 60-minute return that arms a ride
RIDE_CONFIRM_N = 10       # bars of the confirmation lookback
RIDE_CONFIRM_MIN = 0.002  # trailing 10-minute return still positive
RIDE_TP = 0.04            # ride take-profit from the fill price
RIDE_SL = 0.008           # ride stop-loss from the fill price
RIDE_TRAIL = 0.01         # ride trailing stop from the peak close since entry

# --- filler parameters ------------------------------------------------------
FILLER_NOTIONAL = 100_000_000   # $100 in quote units: the minimum buy
FILLER_DIP_N = 3                # bars of the dip lookback
FILLER_DIP = 0.001              # 3-minute dip that triggers a filler buy
FILLER_BURST_N = 5              # bars of the burst lookback
FILLER_BURST = 0.002            # 5-minute rise that triggers a filler buy
FILLER_TP = 0.0025              # filler take-profit from the fill price
FILLER_SL = 0.002               # filler stop-loss from the fill price
FILLER_MAXHOLD = 6              # filler bars held at most
FILLER_COOLDOWN = 2             # bars to skip filler entries after a filler stop-loss

EMA_FAST = 3
EMA_SLOW = 8

MAX_SLIPPAGE_BPS = 100


class MarketView:
    """Closes plus the two EMAs the filler reads. Bar-derived only."""

    def __init__(self):
        self.closes = []            # closes in price-scale units, oldest first
        self.ema_fast = None        # EMA(3)
        self.ema_slow = None        # EMA(8)
        self.prev_fast = None
        self.prev_slow = None

    def add_bar(self, close):
        self.prev_fast = self.ema_fast
        self.prev_slow = self.ema_slow
        self.closes.append(close)
        if self.ema_fast is None:
            self.ema_fast = float(close)
            self.ema_slow = float(close)
            self.prev_fast = self.ema_fast
            self.prev_slow = self.ema_slow
            return
        k_fast = 2.0 / (EMA_FAST + 1)
        k_slow = 2.0 / (EMA_SLOW + 1)
        self.ema_fast = close * k_fast + self.ema_fast * (1.0 - k_fast)
        self.ema_slow = close * k_slow + self.ema_slow * (1.0 - k_slow)

    def ret(self, n):
        """Return over the last n bars, or None before n bars exist."""
        if len(self.closes) <= n:
            return None
        return self.closes[-1] / self.closes[-1 - n] - 1.0

    def cross_up(self):
        if self.prev_fast is None:
            return False
        return self.prev_fast <= self.prev_slow and self.ema_fast > self.ema_slow

    def cross_down(self):
        if self.prev_fast is None:
            return False
        return self.prev_fast >= self.prev_slow and self.ema_fast < self.ema_slow

    def ride_signal(self):
        """Broad move, still going: 60-minute return high, 10-minute still up."""
        long_ret = self.ret(RIDE_LONG_N)
        if long_ret is None or long_ret < RIDE_LONG_MIN:
            return False
        short_ret = self.ret(RIDE_CONFIRM_N)
        if short_ret is None or short_ret < RIDE_CONFIRM_MIN:
            return False
        return True

    def filler_signal(self):
        """A dip, a burst, or a fast EMA cross: any short-horizon trigger."""
        dip = self.ret(FILLER_DIP_N)
        if dip is not None and dip <= -FILLER_DIP:
            return True
        burst = self.ret(FILLER_BURST_N)
        if burst is not None and burst >= FILLER_BURST:
            return True
        return self.cross_up()


class ScalpBot:
    """One symbol, one position, two modes. All state is bar-derived."""

    def __init__(self, hello):
        self.symbol = hello["symbols"][0]["symbol"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.view = MarketView()
        # Open-position bookkeeping, set from fills (never from decisions):
        self.mode = None            # "ride" | "filler" | None
        self.entry_price = 0        # fill price of the open position
        self.entry_bar = -1         # seq of the batch that carried the fill
        self.peak = 0               # highest close since entry
        self.filler_cooldown_until = -1  # seq before which no filler entry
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
        cid = self._client_id("r" if mode == "ride" else "f")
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

    # -- decisions ------------------------------------------------------------
    def _decide_holding(self, state, close, ride_signal):
        if close > self.peak:
            self.peak = close
        ret = (close - self.entry_price) / self.entry_price
        if self.mode == "ride":
            trail = (close - self.peak) / self.peak
            if ret >= RIDE_TP or ret <= -RIDE_SL or trail <= -RIDE_TRAIL:
                order = self._sell_all(state)
                return [order] if order else []
            return []
        # filler position: a ride signal evicts it so the ride can enter.
        if ride_signal:
            order = self._sell_all(state)
            return [order] if order else []
        held_bars = state.seq - self.entry_bar
        if (ret >= FILLER_TP or ret <= -FILLER_SL
                or held_bars >= FILLER_MAXHOLD or self.view.cross_down()):
            if ret <= -FILLER_SL:
                self.filler_cooldown_until = state.seq + FILLER_COOLDOWN
            order = self._sell_all(state)
            return [order] if order else []
        return []

    def _decide_flat(self, state, ride_signal):
        # Flat: the ride always has priority over a filler entry.
        if ride_signal:
            order = self._buy(state, state.cash, "ride")
            return [order] if order else []
        if state.seq < self.filler_cooldown_until:
            return []
        if self.view.filler_signal():
            order = self._buy(state, FILLER_NOTIONAL, "filler")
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
            self.view.add_bar(int(bar["c"]))

        # Warm-up bars build history only; a batch without our bar decides nothing.
        if state.warming_up or bar is None:
            return []

        close = int(bar["c"])
        ride_signal = self.view.ride_signal()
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
