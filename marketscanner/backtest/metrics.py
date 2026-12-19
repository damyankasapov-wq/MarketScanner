"""
Summary numbers for a backtest run, and the text that prints them.

Win rate and the averages use CLOSED trades only; trades still open at the end of
the period are counted separately and never as wins or losses. Every report
prints its trade count and warns below MIN_TRUSTWORTHY_TRADES closed trades.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from itertools import groupby
from typing import Optional

import numpy as np
import pandas as pd

from marketscanner.backtest.engine import AccountConfig, LOSS, OPEN, SKIPPED, Trade, WIN
from marketscanner.backtest.equity import max_drawdown
from marketscanner.backtest.ideas import SessionInfo
from marketscanner.data import market_calendar
from marketscanner.data.backfill import BackfillReport
from marketscanner.data.corporate_actions import Adjustments
from marketscanner.data.sessions import et_day_codes, session_start_mask

MIN_TRUSTWORTHY_TRADES = 100


@dataclass
class Coverage:
    sessions: list[SessionInfo] = field(default_factory=list)
    backfill: Optional[BackfillReport] = None
    corporate_actions: list[str] = field(default_factory=list)   # how splits/dividends were handled


@dataclass
class Summary:
    strategy: str
    start: date
    end: date
    symbols: list[str]
    initial_cash: float
    per_deal: float
    min_cash: float
    final_equity: float
    net_pnl: float
    return_pct: float
    realised_pnl: float
    unrealised_pnl: float
    signals: int
    opened: int
    skipped: int
    closed: int
    open: int
    wins: int
    losses: int
    win_rate: Optional[float]
    avg_win: Optional[float]
    avg_loss: Optional[float]
    profit_factor: Optional[float]
    avg_r: Optional[float]
    avg_trading_minutes: Optional[float]
    avg_sessions_held: Optional[float]
    best_trade: Optional[float]
    worst_trade: Optional[float]
    max_drawdown: float
    max_drawdown_pct: float
    avg_invested_pct: float
    by_symbol: dict
    warnings: list[str] = field(default_factory=list)


def _mean(xs: list[float]) -> Optional[float]:
    return float(sum(xs) / len(xs)) if xs else None


def summarize(
    trades: list[Trade],
    equity: pd.DataFrame,
    cfg: AccountConfig,
    strategy: str,
    start: date,
    end: date,
    symbols: list[str],
    coverage: Optional[Coverage] = None,
) -> Summary:
    opened = [t for t in trades if t.status != SKIPPED]
    closed = [t for t in opened if t.status in (WIN, LOSS)]
    still_open = [t for t in opened if t.status == OPEN]
    wins = [t for t in closed if t.status == WIN]
    losses = [t for t in closed if t.status == LOSS]
    realised = sum(t.pnl for t in closed)
    unrealised = sum(t.unrealised for t in still_open)
    gross_win = sum(t.pnl for t in wins)
    gross_loss = -sum(t.pnl for t in losses)
    final_equity = cfg.initial_cash + realised + unrealised
    dd, dd_pct = max_drawdown(equity["equity"]) if len(equity) else (0.0, 0.0)
    avg_invested_pct = float((equity["invested"] / equity["equity"]).mean() * 100) if len(equity) else 0.0

    by_symbol: dict = {}
    for sym in symbols:
        ts = [t for t in trades if t.symbol == sym]
        by_symbol[sym] = {
            "signals": len(ts),
            "wins": sum(t.status == WIN for t in ts),
            "losses": sum(t.status == LOSS for t in ts),
            "open": sum(t.status == OPEN for t in ts),
            "skipped": sum(t.status == SKIPPED for t in ts),
            "pnl": float(sum(t.pnl for t in ts if t.pnl is not None) + sum(t.unrealised for t in ts if t.unrealised is not None)),
        }

    warnings: list[str] = []
    if len(closed) < MIN_TRUSTWORTHY_TRADES:
        warnings.append(
            f"Only {len(closed)} closed trades: below ~{MIN_TRUSTWORTHY_TRADES}, win rate and profit are "
            "not statistically meaningful."
        )
    n_skipped = len(trades) - len(opened)
    if n_skipped:
        warnings.append(f"{n_skipped} signal(s) skipped because cash minus the deal amount would fall below the minimum cash.")
    if still_open:
        warnings.append(f"{len(still_open)} trade(s) still open at the end of the period (marked at the last close, not counted as wins or losses).")
    if coverage is not None:
        bad = [s for s in coverage.sessions if s.status == "skipped_opening_hole"]
        if bad:
            warnings.append(f"{len(bad)} session(s) skipped: opening hour had too few minute bars (see data coverage).")

    return Summary(
        strategy=strategy, start=start, end=end, symbols=symbols,
        initial_cash=cfg.initial_cash, per_deal=cfg.per_deal, min_cash=cfg.min_cash,
        final_equity=final_equity, net_pnl=final_equity - cfg.initial_cash,
        return_pct=(final_equity - cfg.initial_cash) / cfg.initial_cash * 100.0,
        realised_pnl=realised, unrealised_pnl=unrealised,
        signals=len(trades), opened=len(opened), skipped=n_skipped,
        closed=len(closed), open=len(still_open), wins=len(wins), losses=len(losses),
        win_rate=(len(wins) / len(closed) * 100.0) if closed else None,
        avg_win=_mean([t.pnl for t in wins]), avg_loss=_mean([t.pnl for t in losses]),
        profit_factor=(gross_win / gross_loss) if gross_loss > 0 else None,
        avg_r=_mean([t.r_multiple for t in closed if t.r_multiple is not None]),
        avg_trading_minutes=_mean([t.trading_minutes for t in closed]),
        avg_sessions_held=_mean([t.sessions_held for t in closed]),
        best_trade=max((t.pnl for t in closed), default=None),
        worst_trade=min((t.pnl for t in closed), default=None),
        max_drawdown=dd, max_drawdown_pct=dd_pct, avg_invested_pct=avg_invested_pct,
        by_symbol=by_symbol, warnings=warnings,
    )


def _money(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x:,.2f}"


def _pct(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x:.1f}%"


def _hold(minutes: Optional[float], sessions: Optional[float]) -> str:
    if minutes is None:
        return "n/a"
    h, m = divmod(int(round(minutes)), 60)
    return f"{h}h {m:02d}m of trading time, {sessions:.1f} sessions"


def _span(days: list[date], unit: str = "sessions") -> str:
    """One date as is; a consecutive run as "first to last (N <unit>)"."""
    if len(days) == 1:
        return str(days[0])
    return f"{days[0]} to {days[-1]} ({len(days)} {unit})"


def _session_runs(days: list[date]) -> list[list[date]]:
    """Split sorted dates into runs of back-to-back NYSE sessions (a weekend or holiday in between is fine)."""
    if not days:
        return []
    order = {d: i for i, d in enumerate(sorted(market_calendar.sessions(days[0], days[-1])))}
    runs: list[list[date]] = []
    for d in days:
        prev = runs[-1][-1] if runs else None
        if prev is not None and prev in order and d in order and order[d] == order[prev] + 1:
            runs[-1].append(d)
        else:
            runs.append([d])
    return runs


# An overnight move this large inside a held trade, after adjustment, is reported: on an
# ETF it is almost always a corporate action the source did not record.
GAP_WARN = 0.15


def unexplained_gaps(trades: list[Trade], frames: dict[str, pd.DataFrame],
                     adjustments: Optional[Adjustments] = None,
                     threshold: float = GAP_WARN) -> list[tuple[str, date, float, list[int]]]:
    """
    (symbol, session date, move, ids of trades held over it) for each session open
    that moved more than `threshold` from the previous close, in adjusted prices,
    while a trade was held over it. Sorted by symbol and date.
    """
    held: dict[str, list[Trade]] = {}
    for t in trades:
        if t.status != SKIPPED and t.opened_at is not None:
            held.setdefault(t.symbol, []).append(t)
    out = []
    for sym, ts in sorted(held.items()):
        f = frames.get(sym)
        if f is None or len(f) < 2:
            continue
        days = et_day_codes(f.index)
        starts = np.flatnonzero(session_start_mask(f.index))
        starts = starts[starts > 0]
        lv = adjustments.levels(sym, days) if adjustments is not None else np.ones(len(f))
        opens, closes = f["open"].to_numpy(), f["close"].to_numpy()
        moves = (opens[starts] / lv[starts]) / (closes[starts - 1] / lv[starts - 1]) - 1.0
        last_day = days[-1]
        for i, mv in zip(starts[np.abs(moves) > threshold], moves[np.abs(moves) > threshold]):
            d = days[i]
            ids = [t.id for t in ts
                   if np.datetime64(t.session_date, "D") < d <=
                   (et_day_codes(pd.DatetimeIndex([t.closed_at]))[0] if t.closed_at is not None else last_day)]
            if ids:
                out.append((sym, pd.Timestamp(d).date(), float(mv), ids))
    return out


def corporate_action_lines(adjustments: Optional[Adjustments], trades: list[Trade],
                           frames: dict[str, pd.DataFrame]) -> list[str]:
    """The report's CORPORATE ACTIONS block: method, actions, trades held over one, suspicious gaps."""
    adj = adjustments if adjustments is not None else Adjustments(mode="none")
    lines = adj.describe()
    crossed = [t for t in trades if t.corporate_actions]
    if crossed:
        lines.append(f"Trades held over an action: {len(crossed)} (ids {', '.join(str(t.id) for t in crossed[:20])}"
                     f"{', ...' if len(crossed) > 20 else ''}; ledger column corporate_actions)")
    for sym, d, mv, ids in unexplained_gaps(trades, frames, adj):
        lines.append(f"! {sym} {d}: overnight move {mv * 100:+.1f}% inside trade(s) {', '.join(map(str, ids))} "
                     "that no adjusted action explains: a real move, or a split or distribution not adjusted for?")
    return lines


def format_coverage(cov: Coverage) -> str:
    lines = ["DATA COVERAGE"]
    by: dict[str, list[SessionInfo]] = {}
    for s in cov.sessions:
        by.setdefault(s.symbol, []).append(s)
    for sym, ss in by.items():
        ok = [s for s in ss if s.status == "ok"]
        lines.append(f"  {sym}: {len(ok)} of {len(ss)} weekdays used")
        for is_gap, run in groupby(ss, key=lambda s: s.status == "no_data"):
            run = list(run)
            if is_gap:
                lines.append(f"    no data {_span([s.date for s in run], 'weekdays')} (holiday or not stored)")
                continue
            for s in run:
                if s.status == "skipped_opening_hole":
                    lines.append(f"    skipped {s.date}: only {s.opening_bars} of 60 opening-hour bars")
                elif s.later_holes:
                    lines.append(f"    {s.date}: {s.bars} bars, {s.later_holes} gap(s) after 10:30 (exits may fill late)")
    if cov.backfill is not None:
        bf = cov.backfill
        lines.append(f"  fetched from yfinance this run: {len(bf.fetched) - bf.deep_fetched} session(s)")
        if bf.deep_fetched:
            lines.append(f"  fetched from Alpaca this run: {bf.deep_fetched} session(s)")
        if bf.deep_stopped:
            lines.append(f"  ! Alpaca stopped for the rest of this run: {bf.deep_stopped}")
        ordered = sorted(bf.unavailable, key=lambda u: (u[0], u[2], u[1]))
        runs = [(sym, days, why)
                for (sym, why), group in groupby(ordered, key=lambda u: (u[0], u[2]))
                for days in _session_runs([d for _, d, _ in group])]
        for sym, days, why in sorted(runs, key=lambda r: (r[0], r[1][0])):
            lines.append(f"    unavailable {sym} {_span(days)}: {why}")
        for sym, d, n in sorted(bf.incomplete):
            lines.append(f"    incomplete {sym} {d}: only {n} bars from the vendor")
    if cov.corporate_actions:
        lines += ["", "CORPORATE ACTIONS"] + [f"  {line}" for line in cov.corporate_actions]
    return "\n".join(lines)


def format_summary(s: Summary, cov: Optional[Coverage] = None) -> str:
    lines = [
        f"STRATEGY CHECK: {s.strategy}   {s.start} to {s.end}   markets {', '.join(s.symbols)}",
        f"Account: start {_money(s.initial_cash)}, {_money(s.per_deal)} per deal, minimum cash {_money(s.min_cash)}",
        "",
        f"Final equity        {_money(s.final_equity)}",
        f"Profit / loss       {_money(s.net_pnl)}  ({s.return_pct:+.2f}%)",
        f"  realised          {_money(s.realised_pnl)}",
        f"  unrealised (open) {_money(s.unrealised_pnl)}",
        "",
        f"Signals {s.signals}: opened {s.opened}, skipped {s.skipped}",
        f"Closed trades       {s.closed}  (wins {s.wins}, losses {s.losses})",
        f"Still open          {s.open}",
        f"Win rate            {_pct(s.win_rate)}  (closed trades only)",
        f"Average win / loss  {_money(s.avg_win)} / {_money(s.avg_loss)}",
        f"Profit factor       {'n/a (no losses)' if s.profit_factor is None else f'{s.profit_factor:.2f}'}",
        f"Average R           {'n/a' if s.avg_r is None else f'{s.avg_r:+.2f}R'}",
        f"Average time held   {_hold(s.avg_trading_minutes, s.avg_sessions_held)}",
        f"Best / worst trade  {_money(s.best_trade)} / {_money(s.worst_trade)}",
        f"Max drawdown        {_money(s.max_drawdown)}  ({s.max_drawdown_pct:.2f}% of peak equity)",
        f"Average invested    {s.avg_invested_pct:.1f}% of equity",
        "",
        "BY MARKET",
    ]
    for sym, d in s.by_symbol.items():
        lines.append(
            f"  {sym}: {d['signals']} signals, {d['wins']} wins, {d['losses']} losses, "
            f"{d['open']} open, {d['skipped']} skipped, P&L {_money(d['pnl'])}"
        )
    if s.warnings:
        lines += ["", "WARNINGS"] + [f"  ! {w}" for w in s.warnings]
    if cov is not None:
        lines += ["", format_coverage(cov)]
    lines += ["", "Informational only: a simulation on stored 1-minute bars, not an order and not a promise."]
    return "\n".join(lines)
