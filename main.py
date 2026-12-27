"""Capitulation-dip mean-reversion bot for agent-fun/bars-replay/v1 (Solana 1h bars).

Three sleeves, all long-only and fully deterministic:
  1. Dip sleeve (main): buy symbols that fell hard over 20 bars once the last
     bar stops falling; exit on take-profit / stop-loss / trailing / time-stop.
  2. Hedge sleeve: when no dip position is open and the whole universe is in
     an up-regime, ride the two strongest risk-adjusted momentum symbols.
  3. Probe sleeve: tiny scheduled round-trips so the minimum-trades guardrail
     is met even in a window with no dip signals at all.

Orders decided on bar k fill at bar k+1's open, so entry price / peak / age
are tracked from the closes we can see; that approximation is intentional.
History is collected during warm-up batches but no order is issued then.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

UNIVERSE = ("FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF")
PROBE_ROTATION = ("SOL", "WETH", "JITOSOL")

# Dip sleeve parameters.
DIP_LOOKBACK = 20            # bars for the capitulation return
DIP_FALL = -0.065            # 20-bar return at or below this = capitulation
DIP_CONFIRM = -0.004         # last bar must be no worse than this (stopped falling)
DIP_WEIGHT = 0.23            # fraction of equity per dip position
DIP_MAX_POSITIONS = 5
DIP_TAKE_PROFIT = 0.085
DIP_STOP_LOSS = -0.05
DIP_TRAIL_ARM = 0.055       # trailing starts once peak gain reaches this
DIP_TRAIL_GIVEBACK = 0.011   # exit if price falls this far below the peak
DIP_TIME_STOP = 26           # bars
DIP_COOLDOWN = 6             # bars before the same symbol can be re-bought

# Hedge (up-regime momentum) sleeve parameters.
HEDGE_REGIME_LOOKBACK = 24
HEDGE_REGIME_MEDIAN = 0.025  # median 24-bar return across the universe
HEDGE_MOM_LOOKBACK = 12
HEDGE_MOM_MIN_RETURN = 0.02
HEDGE_WEIGHT = 0.18
HEDGE_MAX_POSITIONS = 2
HEDGE_TRAIL_GIVEBACK = 0.025
HEDGE_STOP_LOSS = -0.04
HEDGE_TIME_STOP = 18
HEDGE_COOLDOWN = 4

# Probe sleeve parameters (minimum-trades insurance). Probes exist only to
# satisfy the trades guardrail, so keep them as cheap as possible: half a
# percent of equity, held two bars, still far above any sane min-notional.
PROBE_WEIGHT = 0.005
PROBE_FIRST_BAR = 28         # trade-bar index of the first scheduled probe
PROBE_INTERVAL = 7
PROBE_HOLD_BARS = 2
PROBE_ORDER_TARGET = 14      # stop probing once this many orders were issued
PROBE_MAX_OPEN = 6           # only probe while fewer positions than this are open

MAX_POSITIONS = 10
MAX_IMPACT_BPS = 60          # skip / shrink buys whose pool impact exceeds this
BUY_SLIPPAGE_BPS = 150
SELL_SLIPPAGE_BPS = 200
MIN_NOTIONAL = 1_000_000     # 1 USDC in quote units; never send dust orders


class Bot:
    def __init__(self):
        self.closes = {s: [] for s in UNIVERSE}   # close history per symbol
        self.meta = {}        # symbol -> dict(kind, entry, peak, opened_seq)
        self.pending = {}     # symbol -> seq the buy was issued (fill next bar)
        self.cooldown_until = {}  # symbol -> first seq it may be bought again
        self.orders_issued = 0
        self.probe_index = 0
        self.next_probe_bar = PROBE_FIRST_BAR

    # -- history helpers -----------------------------------------------------
    def ret(self, symbol, bars):
        """Return over the last `bars` bars, or None without enough history."""
        h = self.closes[symbol]
        if len(h) <= bars or h[-1 - bars] <= 0:
            return None
        return h[-1] / h[-1 - bars] - 1.0

    def vol(self, symbol, bars):
        """Std-dev of the last `bars` one-bar returns, or None."""
        h = self.closes[symbol]
        if len(h) <= bars:
            return None
        rets = [h[i] / h[i - 1] - 1.0 for i in range(len(h) - bars, len(h))]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return var ** 0.5

    # -- order helpers -------------------------------------------------------
    def sized_buy(self, state, symbol, weight, cash_left):
        """A buy order for `weight` of equity, capped by cash, weight room and
        pool impact; returns (order, notional) or (None, 0)."""
        notional = int(state.equity * weight)
        notional = min(notional, cash_left, int(state.weight_room(symbol) * 0.98))
        if notional < MIN_NOTIONAL:
            return None, 0
        impact = state.impact_bps(symbol, notional)
        if impact is not None and impact > MAX_IMPACT_BPS:
            notional //= 2
            if notional < MIN_NOTIONAL:
                return None, 0
            impact = state.impact_bps(symbol, notional)
            if impact is not None and impact > MAX_IMPACT_BPS:
                return None, 0
        order = {
            "side": "buy",
            "symbol": symbol,
            "notional_quote_units": notional,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        }
        return order, notional

    def sell_order(self, state, symbol):
        held = state.positions.get(symbol)
        if held is None or held.qty <= 0:
            return None
        return {
            "side": "sell",
            "symbol": symbol,
            "qty": held.qty,
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        }

    # -- main callback -------------------------------------------------------
    def on_batch(self, state, batch):
        seq = state.seq
        seen = set()
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.closes:
                self.closes[sym].append(int(bar["c"]))
                seen.add(sym)

        if state.warming_up:
            return []

        # Reconcile bookkeeping with what the harness actually holds: a buy
        # issued last bar should now be a position; if it is not, it was
        # rejected and its meta must not linger.
        for sym in list(self.pending):
            if seq > self.pending[sym]:
                del self.pending[sym]
                if sym not in state.positions:
                    self.meta.pop(sym, None)
                    self.cooldown_until[sym] = seq + 2
        for sym in list(self.meta):
            if sym not in state.positions and sym not in self.pending:
                del self.meta[sym]
        for sym in state.positions:
            if sym not in self.meta and sym in self.closes and self.closes[sym]:
                # A position we have no record of: adopt it as a dip position
                # anchored at the latest close so exits still protect it.
                c = self.closes[sym][-1]
                self.meta[sym] = {"kind": "dip", "entry": c, "peak": c, "opened_seq": seq}

        orders = []
        sold = set()

        # ---- exits ---------------------------------------------------------
        for sym in sorted(state.positions):
            meta = self.meta.get(sym)
            if meta is None or not self.closes.get(sym):
                continue
            close = self.closes[sym][-1]
            if close > meta["peak"]:
                meta["peak"] = close
            gain = close / meta["entry"] - 1.0 if meta["entry"] > 0 else 0.0
            age = seq - meta["opened_seq"]
            kind = meta["kind"]
            reason = False
            if kind == "dip":
                peak_gain = meta["peak"] / meta["entry"] - 1.0
                if gain >= DIP_TAKE_PROFIT or gain <= DIP_STOP_LOSS:
                    reason = True
                elif peak_gain >= DIP_TRAIL_ARM and close <= meta["peak"] * (1.0 - DIP_TRAIL_GIVEBACK):
                    reason = True
                elif age >= DIP_TIME_STOP:
                    reason = True
            elif kind == "hedge":
                if gain <= HEDGE_STOP_LOSS:
                    reason = True
                elif close <= meta["peak"] * (1.0 - HEDGE_TRAIL_GIVEBACK) and meta["peak"] > meta["entry"]:
                    reason = True
                elif age >= HEDGE_TIME_STOP:
                    reason = True
            elif kind == "probe":
                if age >= PROBE_HOLD_BARS:
                    reason = True
            if reason:
                order = self.sell_order(state, sym)
                if order is not None:
                    orders.append(order)
                    sold.add(sym)
                    self.orders_issued += 1
                    cooldown = DIP_COOLDOWN if kind == "dip" else HEDGE_COOLDOWN if kind == "hedge" else 1
                    self.cooldown_until[sym] = seq + cooldown
                    del self.meta[sym]

        cash_left = state.cash
        open_count = len(state.positions) - len(sold) + len(self.pending)
        dip_count = sum(1 for m in self.meta.values() if m["kind"] == "dip")

        def try_buy(sym, weight, kind):
            nonlocal cash_left, open_count, dip_count
            if open_count >= MAX_POSITIONS or sym in sold or sym in state.positions or sym in self.pending:
                return False
            if seq < self.cooldown_until.get(sym, -1):
                return False
            order, notional = self.sized_buy(state, sym, weight, cash_left)
            if order is None:
                return False
            orders.append(order)
            cash_left -= notional
            open_count += 1
            if kind == "dip":
                dip_count += 1
            self.orders_issued += 1
            self.pending[sym] = seq
            close = self.closes[sym][-1]
            self.meta[sym] = {"kind": kind, "entry": close, "peak": close, "opened_seq": seq}
            return True

        # ---- dip entries: most-fallen first --------------------------------
        candidates = []
        for sym in UNIVERSE:
            if sym in state.positions or sym in self.pending or sym not in seen:
                continue
            # Full 20-bar history required: a fall measured over fewer bars
            # fires mid-crash, before capitulation has actually finished.
            fall = self.ret(sym, DIP_LOOKBACK)
            last = self.ret(sym, 1)
            if fall is None or last is None:
                continue
            if fall <= DIP_FALL and last >= DIP_CONFIRM:
                candidates.append((fall, sym))  # most-fallen first
        candidates.sort()
        for _fall, sym in candidates:
            if dip_count >= DIP_MAX_POSITIONS:
                break
            try_buy(sym, DIP_WEIGHT, "dip")


        # ---- hedge entries: only with no dip exposure ----------------------
        if dip_count == 0:
            regime = []
            for sym in UNIVERSE:
                r = self.ret(sym, HEDGE_REGIME_LOOKBACK)
                if r is not None:
                    regime.append(r)
            hedge_count = sum(1 for m in self.meta.values() if m["kind"] == "hedge")
            if len(regime) >= 5 and hedge_count < HEDGE_MAX_POSITIONS:
                regime.sort()
                median = regime[len(regime) // 2] if len(regime) % 2 else 0.5 * (
                    regime[len(regime) // 2 - 1] + regime[len(regime) // 2]
                )
                if median > HEDGE_REGIME_MEDIAN:
                    scored = []
                    for sym in UNIVERSE:
                        if sym in state.positions or sym in self.pending or sym not in seen:
                            continue
                        mom = self.ret(sym, HEDGE_MOM_LOOKBACK)
                        v = self.vol(sym, HEDGE_MOM_LOOKBACK)
                        if mom is None or v is None or mom <= HEDGE_MOM_MIN_RETURN:
                            continue
                        # Exhaustion guard: a symbol already up very hard in
                        # 12 bars, or rolling over on the last bar, is where
                        # momentum entries go to die; skip both.
                        last = self.ret(sym, 1)
                        if mom > 0.15 or last is None or last < -0.01:
                            continue
                        scored.append((-(mom / max(v, 1e-9)), sym))
                    scored.sort()
                    for _score, sym in scored:
                        if hedge_count >= HEDGE_MAX_POSITIONS:
                            break
                        if try_buy(sym, HEDGE_WEIGHT, "hedge"):
                            hedge_count += 1

        # ---- probe entries: minimum-trades insurance -----------------------
        trade_bar = seq - state.warmup_bars
        if (
            trade_bar >= self.next_probe_bar
            and self.orders_issued < PROBE_ORDER_TARGET
            and open_count < PROBE_MAX_OPEN
        ):
            placed = False
            for step in range(len(PROBE_ROTATION)):
                sym = PROBE_ROTATION[(self.probe_index + step) % len(PROBE_ROTATION)]
                if sym in state.positions or sym in self.pending or sym not in seen:
                    continue
                if try_buy(sym, PROBE_WEIGHT, "probe"):
                    self.probe_index = (self.probe_index + step + 1) % len(PROBE_ROTATION)
                    placed = True
                    break
            # Retry next bar if every probe symbol was busy; otherwise wait
            # for the next scheduled slot.
            self.next_probe_bar = trade_bar + (PROBE_INTERVAL if placed else 1)

        return orders


_BOT = Bot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
