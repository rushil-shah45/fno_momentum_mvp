"""Pure strategy logic. No network, no files, so it is easy to test.

Pipeline:  classify()  ->  rank_movers()  ->  pick_atm()  ->  open_position()
           -> Position.on_bar() driven by run_session()
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
MARKET_OPEN = time(9, 15)
ENTRY_TIME = time(9, 20)       # 5-min candle at 09:15 closes at 09:20 (default)
TRADE_CUTOFF = time(11, 25)    # last 5-min confirmation candle allowed (closes at 11:30)
ENTRY_CUTOFF_TIME = time(11, 30)  # No new trades allowed at or after 11:30 AM IST


def entry_time_for(timeframe_minutes: int) -> time:
    """Return the first confirmation candle timestamp (MARKET_OPEN + timeframe)."""
    return (datetime.combine(date.today(), MARKET_OPEN) + timedelta(minutes=timeframe_minutes)).time()


def trade_cutoff_for(timeframe_minutes: int) -> time:
    """Return the last confirmation candle start time whose close is <= 11:30 IST."""
    return (datetime.combine(date.today(), ENTRY_CUTOFF_TIME) - timedelta(minutes=timeframe_minutes)).time()


# --------------------------------------------------------------------------- data
@dataclass(frozen=True)
class Bar:
    ts: int            # epoch seconds
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True)
class OpeningRange:
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True)
class Contract:
    security_id: str
    option_type: str   # "CE" or "PE"
    expiry: date
    strike: float
    lot_size: int


def clock(ts: int) -> time:
    return datetime.fromtimestamp(ts, IST).time()


def fmt_time(ts: int | None) -> str:
    return "" if ts is None else datetime.fromtimestamp(ts, IST).strftime("%H:%M:%S")


# ------------------------------------------------------------ 1. the setup signal
def classify(r: OpeningRange, tolerance: float, close_zone: float,
             max_range_pct: float, timeframe_minutes: int = 5) -> tuple[str, str, float]:
    """Return (direction, reason, range_pct) for the 09:15 opening candle.

    CALL: Open = Low  and the close in the top 20% of the range (bullish candle).
    PUT : Open = High and the close in the bottom 20% of the range (bearish candle).
    direction is "" when the stock does not qualify.
    """
    rng = r.high - r.low
    if rng <= 0 or r.low <= 0:
        return "", "flat opening range", 0.0
    range_pct = rng / r.low * 100
    if range_pct > max_range_pct:
        return "", "opening range too large", range_pct

    close_near_high = (r.high - r.close) <= rng * close_zone
    close_near_low = (r.close - r.low) <= rng * close_zone
    if abs(r.open - r.low) <= tolerance and close_near_high:
        return "CALL", f"Open = Low, {timeframe_minutes}-min close near High (bullish)", range_pct
    if abs(r.high - r.open) <= tolerance and close_near_low:
        return "PUT", f"Open = High, {timeframe_minutes}-min close near Low (bearish)", range_pct
    return "", "pattern not qualified", range_pct


# ------------------------------------------------------- 2. keep only top movers
def rank_movers(setups: list[dict], top_n: int) -> list[dict]:
    """Calls must be gainers, Puts must be losers. Keep the strongest top_n of each.

    Each setup dict needs: direction ("CALL"/"PUT") and change_pct (vs prev close).
    """
    gainers = sorted((s for s in setups if s["direction"] == "CALL" and s["change_pct"] > 0),
                     key=lambda s: s["change_pct"], reverse=True)[:top_n]
    losers = sorted((s for s in setups if s["direction"] == "PUT" and s["change_pct"] < 0),
                    key=lambda s: s["change_pct"])[:top_n]
    return gainers + losers


# --------------------------------------------------------- 3. choose the ATM option
def pick_atm(contracts: list[Contract], spot: float, today: date,
             min_days: int) -> Contract:
    """Nearest expiry that is >= min_days away, then the strike closest to spot."""
    eligible = [c for c in contracts if c.expiry >= today + timedelta(days=min_days)]
    if not eligible:
        raise ValueError(f"no expiry at least {min_days} days away")
    expiry = min(c.expiry for c in eligible)
    return min((c for c in eligible if c.expiry == expiry),
               key=lambda c: abs(c.strike - spot))


# ------------------------------------------------------------ 4. paper position
@dataclass
class Position:
    symbol: str
    direction: str
    contract: Contract
    lots: int
    entry_ts: int
    entry: float
    initial_stop: float
    stop: float
    risk: float                  # rupees of premium per unit (entry - initial_stop)
    trailing: bool = False
    status: str = "OPEN"
    last_price: float = 0.0
    exit_price: float | None = None
    exit_ts: int | None = None
    mode: str = "paper"          # "paper" or "live"
    order_id: str = ""           # Live broker buy order ID
    exit_order_id: str = ""      # Live broker sell order ID
    executed_entry: float | None = None
    executed_exit: float | None = None

    @property
    def qty(self) -> int:
        return self.lots * self.contract.lot_size

    @property
    def price_now(self) -> float:
        return self.exit_price if self.exit_price is not None else self.last_price

    @property
    def pnl(self) -> float:
        return (self.price_now - self.entry) * self.qty

    @property
    def r_multiple(self) -> float:
        return (self.price_now - self.entry) / self.risk

    def close(self, price: float, ts: int, status: str) -> None:
        self.exit_price, self.exit_ts, self.status = price, ts, status

    def on_tick(self, price: float, ts: int) -> bool:
        """Advance one tick. We always BUY options, so if a tick falls to or below
        the current stop, trigger an immediate exit.
        Also activates trailing stop loss in real time when price moves >= 1 point above entry.
        Returns True if the position was closed on this tick.
        """
        if self.status != "OPEN":
            return False
        self.last_price = price
        if price <= self.stop:
            self.close(self.stop, ts, "EXIT_STOP")
            return True

        # Activate 1-point trailing stop loss when price advances >= 1 point above entry
        if not self.trailing and price >= self.entry + 1.0:
            self.trailing = True
            self.stop = max(self.stop, self.entry + 1.0)
        return False

    def on_bar(self, bar: Bar) -> None:
        """Advance one 5-minute option candle. We always BUY options, so a stop
        sits below price and triggers when the bar's low touches it.

        v1.1 trailing rule: once price closes 1 point above entry, trailing
        becomes active and the stop is ratcheted up by 1 point whenever the
        candle low exceeds the previous stop + 1 point.
        """
        if self.status != "OPEN":
            return
        self.last_price = bar.close
        if bar.low <= self.stop:
            self.close(self.stop, bar.ts, "EXIT_STOP")
        elif not self.trailing and bar.close >= self.entry + 1.0:
            # Price moved 1 point above entry on close: activate 1-point TSL.
            self.trailing = True
            self.stop = max(self.stop, self.entry + 1.0)
        elif self.trailing:
            # Ratchet stop up in 1-point increments as price advances.
            new_stop = bar.low - 1.0
            if new_stop > self.stop:
                self.stop = new_stop


class CandleAggregator:
    """Aggregates incoming ticks into interval-aligned Bars (default 5-minute = 300s)."""

    def __init__(self, interval_seconds: int = 300):
        self.interval = interval_seconds
        self.current_bars: dict[str, Bar] = {}

    def add_tick(self, symbol: str, price: float, ts: int, volume: float = 0.0) -> Bar | None:
        """Add a tick for a symbol. If a new candle bucket has started, returns the completed Bar."""
        bucket_ts = (ts // self.interval) * self.interval
        curr = self.current_bars.get(symbol)
        completed = None

        if curr is None:
            self.current_bars[symbol] = Bar(
                ts=bucket_ts, open=price, high=price, low=price, close=price, volume=volume
            )
        elif curr.ts == bucket_ts:
            self.current_bars[symbol] = Bar(
                ts=curr.ts,
                open=curr.open,
                high=max(curr.high, price),
                low=min(curr.low, price),
                close=price,
                volume=curr.volume + volume,
            )
        else:
            completed = curr
            self.current_bars[symbol] = Bar(
                ts=bucket_ts, open=price, high=price, low=price, close=price, volume=volume
            )
        return completed

    def get_bar(self, symbol: str) -> Bar | None:
        """Return the current in-progress Bar for the symbol."""
        return self.current_bars.get(symbol)


def open_position(symbol: str, direction: str, contract: Contract, bars: list[Bar],
                  max_risk: float, enforce_risk: bool,
                  spot_bars: list[Bar] | None = None,
                  timeframe_minutes: int = 5
                  ) -> tuple[Position | None, list[Bar], str]:
    """Build the paper position from option candles and optional spot candles.

    Breakout/breakdown confirmation until 11:30 on the configured timeframe:
      - When spot_bars are provided, confirmation check evaluates on the SPOT chart:
          * Opening bar  = the 09:15 spot candle.
          * Confirmation = first spot candle at or after entry_time whose CLOSE breaks
                           above the 09:15 spot high (CALL) or below the 09:15 spot low (PUT),
                           and whose start time is <= trade_cutoff (closes <= 11:30 IST).
          * Entry        = close price of the option candle matching the spot confirmation candle.
          * Stop         = low of the 09:15 option candle.
      - When spot_bars are omitted (fallback/legacy):
          * Breakout/breakdown is evaluated directly on option candles.
      - Lots         = always 1 (fixed).

    Returns (position or None, remaining bars after entry, skip_reason).
    """
    entry_t = entry_time_for(timeframe_minutes)
    cutoff_t = trade_cutoff_for(timeframe_minutes)
    win_label = f"{entry_t.strftime('%H:%M')}-11:30"

    if spot_bars:
        spot_opening = [b for b in spot_bars if clock(b.ts) == MARKET_OPEN]
        spot_window = [b for b in spot_bars if entry_t <= clock(b.ts) <= cutoff_t]
        if not spot_opening:
            return None, [], "no 09:15 candle available on spot"
        if not spot_window:
            return None, [], f"no {timeframe_minutes}-min candles in confirmation window ({win_label})"

        spot_setup = spot_opening[0]
        spot_setup_high = spot_setup.high
        spot_setup_low = spot_setup.low

        confirm_spot_bar: Bar | None = None
        for b in spot_window:
            if direction == "CALL" and b.close > spot_setup_high:
                confirm_spot_bar = b
                break
            if direction == "PUT" and b.close < spot_setup_low:
                confirm_spot_bar = b
                break

        if confirm_spot_bar is None:
            return None, [], "no breakout/breakdown confirmation by 11:30"

        # Match the option candle at the spot confirmation timestamp
        matching_opt = [b for b in bars if b.ts == confirm_spot_bar.ts]
        if not matching_opt:
            candidates = [b for b in bars if b.ts >= confirm_spot_bar.ts]
            if not candidates:
                return None, [], "no matching option candle for spot confirmation"
            confirm_opt_bar = candidates[0]
        else:
            confirm_opt_bar = matching_opt[0]

        entry = confirm_opt_bar.close
        opt_opening = [b for b in bars if clock(b.ts) == MARKET_OPEN]
        opt_setup = opt_opening[0] if opt_opening else confirm_opt_bar
        stop = opt_setup.low
        if stop >= entry:
            stop = round(min(opt_setup.low, confirm_opt_bar.low - 1.0, entry - 1.0), 2)
        risk = abs(entry - stop)
        if entry <= 0 or risk <= 0:
            return None, [], "invalid entry or zero risk"

        all_later = [b for b in bars if clock(b.ts) >= entry_t]
        rest = [b for b in all_later if b.ts > confirm_opt_bar.ts]
        lots = 1
        pos = Position(symbol, direction, contract, lots, confirm_spot_bar.ts, entry, stop, stop,
                       risk, last_price=confirm_opt_bar.close)
        return pos, rest, ""

    opening = [b for b in bars if clock(b.ts) == MARKET_OPEN]
    # Confirmation window: entry_t up to and including cutoff_t (closes <= 11:30)
    window = [b for b in bars if entry_t <= clock(b.ts) <= cutoff_t]
    all_later = [b for b in bars if clock(b.ts) >= entry_t]

    if not opening:
        return None, [], "no 09:15 candle available"
    if not window:
        return None, [], f"no {timeframe_minutes}-min candles in confirmation window ({win_label})"

    setup = opening[0]                   # the 09:15 opening candle
    setup_high = setup.high
    setup_low = setup.low

    # Scan for the confirmation candle within the 09:20-11:30 window.
    confirm_bar: Bar | None = None
    for b in window:
        if direction == "CALL" and b.close > setup_high:
            confirm_bar = b
            break
        if direction == "PUT" and b.close < setup_low:
            confirm_bar = b
            break

    if confirm_bar is None:
        return None, [], "no breakout/breakdown confirmation by 11:30"

    # Remaining bars for position management = everything after the confirmation candle.
    rest = [b for b in all_later if b.ts > confirm_bar.ts]
    entry = confirm_bar.close            # enter on the confirmation candle close

    # Stop: below the 09:15 low for CALL; above the 09:15 high for PUT.
    stop = setup_low if direction == "CALL" else setup_high
    risk = abs(entry - stop)
    if entry <= 0 or risk <= 0:
        return None, [], "invalid entry or zero risk"

    lots = 1                             # v1.1: always 1 lot

    pos = Position(symbol, direction, contract, lots, confirm_bar.ts, entry, stop, stop,
                   risk, last_price=confirm_bar.close)
    return pos, rest, ""


def run_session(positions: list[Position], later: dict[str, list[Bar]],
                max_daily_loss: float, force_exit: time) -> str:
    """Replay every position minute by minute, sharing one daily-loss limit.

    Returns a note: "" normally, or why the session was cut short.
    """
    by_symbol = {s: {b.ts: b for b in bars} for s, bars in later.items()}
    for ts in sorted({b.ts for bars in later.values() for b in bars}):
        if clock(ts) >= force_exit:
            for p in positions:
                if p.status == "OPEN":
                    p.close(p.last_price, ts, "EXIT_FORCED")
            return "force-exit time reached"

        for p in positions:
            bars_for_p = by_symbol.get(p.symbol)
            if bars_for_p:
                bar = bars_for_p.get(ts)
                if bar:
                    p.on_bar(bar)

        if sum(p.pnl for p in positions) <= -max_daily_loss:   # realised + open
            for p in positions:
                if p.status == "OPEN":
                    p.close(p.last_price, ts, "EXIT_DAILY_LOSS")
            return "daily loss limit hit"
    return ""
