"""
Corporate actions (splits, distributions, cash dividends) for the backtester.

The bars archive stores raw traded prices (Alpaca adjustment=raw, yfinance
auto_adjust=False), and the backtester follows trades across sessions. Raw prices
jump on an ex-date: XLE's 2-for-1 split on 2025-12-05 takes it from 92.24 to 46.03
overnight, and XLF's XLRE spin-off on 2016-09-19 from 23.64 to 19.35. Read as price
moves, those jumps are fake gap stops.

An action is a price FACTOR on its ex-date: the multiplier the market applies to
the price at that open (0.5 for a 2-for-1 split, 1 - dividend / previous close for a
cash dividend). The LEVEL of a date is the product of the factors of every action
with ex-date <= that date, so a raw price p on date d reads, in date e's prices, as

    p * level(e) / level(d)

which is how the exit walk, the open-trade marks and the equity curve put bars
after an ex-date back into the entry session's prices (marketscanner/backtest).
Dividends are handled the same way, so a long held over an ex-date keeps the
dividend (total-return basis) and a short pays it.

Source: Yahoo's split and dividend history through yfinance (no keys, back to the
1990s). Yahoo records XLF's 2016 XLRE spin-off as a 1.231 split; Alpaca's
corporate-actions feed does not have it at all (only a $0.14 dividend that day),
and Alpaca's adjustment=all/spin-off bars leave the drop in, so Alpaca is not used
here. Yahoo's dividends and closes are both split-adjusted, so their ratio is the
raw ratio and no conversion is needed for the factor.

Nothing here is used by the live scanner.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Callable, Optional

import numpy as np
import pandas as pd
import pytz

from marketscanner import config

log = logging.getLogger(__name__)
_ET = pytz.timezone(config.TIMEZONE)

MODES = ("all", "splits", "none")
DEFAULT_MODE = "all"
SOURCE = "Yahoo split and dividend history (yfinance)"
# Days of history fetched before the period, so a dividend on its first sessions has a previous close.
LEAD_DAYS = 10


@dataclass(frozen=True)
class Action:
    symbol: str
    ex_date: date
    kind: str        # "split" | "dividend"
    factor: float    # price multiplier at the ex-date open (0.5 for a 2-for-1 split)
    detail: str      # human text, e.g. "split 2:1" or "dividend 0.3730"

    def describe(self) -> str:
        return f"{self.symbol} {self.ex_date} {self.detail} (price x {self.factor:.6g})"


@dataclass
class Adjustments:
    """Per-symbol actions with their cumulative levels. An empty one changes nothing."""
    mode: str = "none"
    source: str = ""
    actions: dict[str, list[Action]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)   # symbol -> why it could not be loaded (left raw)
    _dates: dict[str, np.ndarray] = field(default_factory=dict, init=False, repr=False)
    _levels: dict[str, np.ndarray] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        for sym, acts in list(self.actions.items()):
            acts = sorted((a for a in acts if a.factor != 1.0), key=lambda a: a.ex_date)
            self.actions[sym] = acts
            self._index(sym, acts)

    def _index(self, symbol: str, acts: list[Action]) -> None:
        self._dates[symbol] = np.array([np.datetime64(a.ex_date, "D") for a in acts], dtype="datetime64[D]")
        # levels[k] = level after the k-th action; index 0 (before any action) is 1.0.
        self._levels[symbol] = np.concatenate([[1.0], np.cumprod([a.factor for a in acts])]) if acts \
            else np.array([1.0])

    def has(self, symbol: str) -> bool:
        return bool(self.actions.get(symbol))

    def level(self, symbol: str, d: date) -> float:
        """Product of the factors of every action with ex-date <= d (1.0 with none)."""
        if not self.has(symbol):
            return 1.0
        k = int(np.searchsorted(self._dates[symbol], np.datetime64(d, "D"), side="right"))
        return float(self._levels[symbol][k])

    def levels(self, symbol: str, days: np.ndarray) -> np.ndarray:
        """level() for an array of datetime64[D] New York dates (one per bar), as float64."""
        if not self.has(symbol):
            return np.ones(len(days))
        k = np.searchsorted(self._dates[symbol], np.asarray(days, dtype="datetime64[D]"), side="right")
        return self._levels[symbol][k]

    def between(self, symbol: str, after: date, upto: date) -> list[Action]:
        """Actions with after < ex_date <= upto: the ones a position held from `after` to `upto` lives through."""
        return [a for a in self.actions.get(symbol, []) if after < a.ex_date <= upto]

    def adjust_closes(self, symbol: str, closes: pd.Series, basis: date) -> pd.Series:
        """
        Daily closes indexed by New York session date, expressed in `basis`'s prices
        (close * level(basis) / level(date)). For indicators over past sessions, such
        as a moving average of closes, so a split inside the window is not a crash.
        """
        if not self.has(symbol) or closes.empty:
            return closes
        days = np.array([np.datetime64(d, "D") for d in closes.index], dtype="datetime64[D]")
        return closes * (self.level(symbol, basis) / self.levels(symbol, days))

    def describe(self) -> list[str]:
        """Report lines: the method, the source, and every action in the period."""
        if self.mode == "none":
            return ["Not adjusted (--corporate-actions none): splits, distributions and dividends show as "
                    "raw price jumps in trades held over them."]
        what = "splits and distributions" if self.mode == "splits" else "splits, distributions and cash dividends"
        lines = [f"Adjusted for {what}; source: {SOURCE}.",
                 "Bars after an ex-date are read in the entry session's prices (raw x level(entry) / level(bar)),",
                 "so the action is not a price move; exit prices of trades held over one are in entry prices."]
        if self.mode == "all":
            lines.append("Cash dividends count too: a long held over an ex-date keeps the dividend, a short pays it")
            lines.append("(--corporate-actions splits leaves dividends as raw price drops).")
        acts = [a for sym in sorted(self.actions) for a in self.actions[sym]]
        splits = [a for a in acts if a.kind == "split"]
        divs = [a for a in acts if a.kind == "dividend"]
        if splits:
            lines.append("Splits and distributions in the period:")
            lines += [f"  {a.describe()}" for a in splits]
        else:
            lines.append("No splits or distributions in the period.")
        if divs:
            per = {}
            for a in divs:
                per[a.symbol] = per.get(a.symbol, 0) + 1
            lines.append("Cash dividends in the period: " + ", ".join(f"{s} {n}" for s, n in sorted(per.items())))
        for sym, why in sorted(self.errors.items()):
            lines.append(f"  ! {sym}: not adjusted, corporate actions unavailable ({why})")
        return lines


NO_ADJUSTMENTS = Adjustments(mode="none")


def _ratio_text(r: float) -> str:
    if abs(r - round(r)) < 1e-9:
        return f"{int(round(r))}:1"
    if r < 1 and abs(1 / r - round(1 / r)) < 1e-9:
        return f"1:{int(round(1 / r))}"
    return f"{r:g}:1"


def actions_from_history(symbol: str, history: pd.DataFrame, mode: str = DEFAULT_MODE,
                         start: Optional[date] = None, end: Optional[date] = None) -> list[Action]:
    """
    Actions from a yfinance daily history (Ticker.history(auto_adjust=False, actions=True):
    columns Close, Dividends, Stock Splits; Close and Dividends both split-adjusted).
    Only ex-dates in (start, end] are kept: an action on the first session or earlier
    applies to every bar of the period alike.
    """
    if mode == "none" or history is None or history.empty:
        return []
    h = history.sort_index()
    idx = h.index
    days = [ts.tz_convert(_ET).date() if getattr(ts, "tzinfo", None) else pd.Timestamp(ts).date() for ts in idx]
    closes = h["Close"].astype(float).to_numpy() if "Close" in h else None
    splits = h["Stock Splits"].fillna(0).astype(float).to_numpy() if "Stock Splits" in h else np.zeros(len(h))
    divs = h["Dividends"].fillna(0).astype(float).to_numpy() if "Dividends" in h else np.zeros(len(h))
    out: list[Action] = []
    for i, d in enumerate(days):
        if (start is not None and d <= start) or (end is not None and d > end):
            continue
        if splits[i] > 0 and splits[i] != 1.0:
            out.append(Action(symbol, d, "split", 1.0 / splits[i], f"split {_ratio_text(splits[i])}"))
        if mode == "all" and divs[i] > 0:
            if closes is None or i == 0 or not np.isfinite(closes[i - 1]) or closes[i - 1] <= divs[i]:
                log.warning("%s %s: dividend %.4f without a usable previous close; ignored", symbol, d, divs[i])
                continue
            # A split on the same day already moved the close basis: Yahoo splits come first.
            prev = closes[i - 1]
            out.append(Action(symbol, d, "dividend", 1.0 - divs[i] / prev, f"dividend {divs[i]:.4f}"))
    return out


def fetch_yahoo(symbol: str, start: date, end: date) -> pd.DataFrame:
    """Daily history with actions from `start` to today (network)."""
    import yfinance as yf
    return yf.Ticker(symbol).history(start=start.isoformat(), auto_adjust=False, actions=True)


def load_adjustments(
    symbols: list[str],
    start: date,
    end: date,
    mode: str = DEFAULT_MODE,
    fetch: Optional[Callable[[str, date, date], pd.DataFrame]] = None,
) -> Adjustments:
    """
    One history request per symbol. A symbol whose history cannot be fetched stays
    raw and is listed in `errors` (the report says so); the run goes on.
    """
    if mode not in MODES:
        raise ValueError(f"corporate actions mode must be one of {', '.join(MODES)}, got {mode!r}")
    if mode == "none":
        return Adjustments(mode="none")
    fetch = fetch or fetch_yahoo
    actions: dict[str, list[Action]] = {}
    errors: dict[str, str] = {}
    for sym in symbols:
        try:
            hist = fetch(sym, start - timedelta(days=LEAD_DAYS), end)
            actions[sym] = actions_from_history(sym, hist, mode, start, end)
        except Exception as exc:  # noqa: BLE001 - one symbol's failure must not stop the run
            log.warning("corporate actions for %s unavailable: %r", sym, exc)
            errors[sym] = f"{type(exc).__name__}: {exc}"[:160]
    return Adjustments(mode=mode, source=SOURCE, actions=actions, errors=errors)
