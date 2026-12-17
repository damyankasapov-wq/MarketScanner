"""
Corporate actions in the backtester: a split, a distribution or a dividend inside a
held trade must not read as a price move. Synthetic sessions (tests/backtest_fixtures.py):
a BUY on 2024-11-06 at 581.2 (TP 586.7, SL 575.7), then a 2-for-1 split on 2024-11-07,
so the raw bars from that day on trade at half price, as XLE did on 2025-12-05.
"""
import csv
from datetime import date

import numpy as np
import pandas as pd
import pytest

from marketscanner.backtest.__main__ import run
from marketscanner.backtest.engine import LOSS, OPEN, WIN, find_exits, run_engine
from marketscanner.backtest.equity import build_equity
from marketscanner.backtest.ideas import generate_ideas
from marketscanner.backtest.metrics import corporate_action_lines, unexplained_gaps
from marketscanner.backtest.strategy import OrbStrategy
from marketscanner.data.bar_store import InMemoryBarStore
from marketscanner.data.corporate_actions import (
    Action, Adjustments, NO_ADJUSTMENTS, actions_from_history, load_adjustments,
)
from tests.backtest_fixtures import make_session, quiet, stack
from tests.test_backtest_engine import BIG, D, SHARES

PRICES = ["open", "high", "low", "close"]


def scaled(df: pd.DataFrame, k: float) -> pd.DataFrame:
    out = df.copy()
    out[PRICES] = out[PRICES] * k
    return out


def split(symbol="SPY", day=date(2024, 11, 7), ratio=2.0) -> Adjustments:
    return Adjustments(mode="all", source="test",
                       actions={symbol: [Action(symbol, day, "split", 1.0 / ratio, f"split {ratio:g}:1")]})


def pipeline(frames, start, end, adjustments=None):
    store = InMemoryBarStore()
    for sym, f in frames.items():
        store.upsert_bars(sym, f)
    res = generate_ideas(store, OrbStrategy(), list(frames), start, end)
    exits = find_exits(res.ideas, res.frames, adjustments)
    trades = run_engine(res.ideas, exits, res.frames, BIG, list(frames), adjustments=adjustments)
    return res, trades


def held_over_split(after=None):
    """BUY on the 6th, quiet day on the 7th (raw at half price after the split), optional 8th."""
    days = [make_session("2024-11-06", "UP"), scaled(quiet("2024-11-07"), 0.5)]
    if after is not None:
        days.append(scaled(after, 0.5))
    return {"SPY": stack(*days)}


class TestHistoryParsing:
    def _hist(self):
        idx = pd.DatetimeIndex(["2025-12-03", "2025-12-04", "2025-12-05", "2025-12-08", "2025-12-22"],
                               tz="America/New_York")
        return pd.DataFrame({"Close": [45.9, 46.11, 45.92, 45.42, 44.0],
                             "Dividends": [0, 0, 0, 0, 0.373],
                             "Stock Splits": [0, 0, 2.0, 0, 0]}, index=idx)

    def test_split_and_dividend_factors(self):
        acts = actions_from_history("XLE", self._hist(), "all", date(2025, 12, 1), date(2025, 12, 31))
        assert [(a.ex_date, a.kind, a.detail) for a in acts] == [
            (date(2025, 12, 5), "split", "split 2:1"), (date(2025, 12, 22), "dividend", "dividend 0.3730")]
        assert acts[0].factor == 0.5
        # Yahoo's close and dividend are both split-adjusted: the ratio is the raw ratio.
        assert acts[1].factor == pytest.approx(1 - 0.373 / 45.42)

    def test_splits_mode_skips_dividends_and_period_filters(self):
        assert [a.kind for a in actions_from_history("XLE", self._hist(), "splits")] == ["split"]
        assert actions_from_history("XLE", self._hist(), "all", date(2025, 12, 5), date(2025, 12, 21)) == []

    def test_spin_off_recorded_as_a_fractional_split(self):
        idx = pd.DatetimeIndex(["2016-09-16", "2016-09-19"], tz="America/New_York")
        hist = pd.DataFrame({"Close": [19.2, 19.3], "Dividends": [0, 0], "Stock Splits": [0, 1.231]}, index=idx)
        (a,) = actions_from_history("XLF", hist, "all")
        assert a.detail == "split 1.231:1" and a.factor == pytest.approx(1 / 1.231)

    def test_load_keeps_a_failing_symbol_raw_and_says_so(self):
        def fetch(symbol, start, end):
            if symbol == "XLF":
                raise ConnectionError("offline")
            return self._hist()
        adj = load_adjustments(["XLE", "XLF"], date(2025, 12, 1), date(2025, 12, 31), fetch=fetch)
        assert adj.has("XLE") and not adj.has("XLF") and "offline" in adj.errors["XLF"]
        assert any("XLF: not adjusted" in line for line in adj.describe())

    def test_none_mode_fetches_nothing(self):
        adj = load_adjustments(["XLE"], date(2025, 12, 1), date(2025, 12, 31), "none",
                               fetch=lambda *a: pytest.fail("fetched"))
        assert adj.mode == "none" and not adj.has("XLE")

    def test_bad_mode(self):
        with pytest.raises(ValueError):
            load_adjustments(["XLE"], date(2025, 12, 1), date(2025, 12, 31), "dividends")


class TestLevels:
    def test_level_between_and_adjust_closes(self):
        adj = Adjustments(mode="all", actions={"X": [
            Action("X", date(2024, 11, 7), "split", 0.5, "split 2:1"),
            Action("X", date(2024, 11, 12), "dividend", 0.99, "dividend 1.0000")]})
        assert [adj.level("X", date(2024, 11, d)) for d in (6, 7, 11, 12)] == [1.0, 0.5, 0.5, pytest.approx(0.495)]
        assert adj.level("Y", date(2024, 11, 12)) == 1.0
        days = np.array(["2024-11-06", "2024-11-07"], dtype="datetime64[D]")
        assert list(adj.levels("X", days)) == [1.0, 0.5]
        assert [a.ex_date for a in adj.between("X", date(2024, 11, 6), date(2024, 11, 11))] == [date(2024, 11, 7)]
        assert adj.between("X", date(2024, 11, 7), date(2024, 11, 11)) == []
        closes = pd.Series([100.0, 50.0, 49.5], index=[date(2024, 11, 6), date(2024, 11, 7), date(2024, 11, 12)])
        assert list(adj.adjust_closes("X", closes, date(2024, 11, 12))) == pytest.approx([49.5, 49.5, 49.5])
        assert list(adj.adjust_closes("X", closes, date(2024, 11, 6))) == pytest.approx([100.0, 100.0, 100.0])


class TestHeldOverASplit:
    def test_raw_prices_turn_the_split_into_a_fake_gap_stop(self):
        _, (t,) = pipeline(held_over_split(), D[6], D[7])
        assert (t.status, t.exit_kind, t.exit_price) == (LOSS, "GAP_SL", 288.5)
        assert t.r_multiple < -50                       # the XLE -69.65R case

    def test_adjusted_the_split_is_not_a_move(self):
        _, (t,) = pipeline(held_over_split(), D[6], D[7], split())
        assert t.status == OPEN and t.exit_kind is None
        assert t.mark_price == pytest.approx(577.0)      # raw close 288.5 x 2: the entry session's prices
        assert t.unrealised == pytest.approx(SHARES * (577.0 - 581.2))
        assert t.corporate_actions == "2024-11-07 split 2:1"

    def test_after_the_split_the_target_fills_in_entry_prices(self):
        day3 = quiet("2024-11-08", {100: (581.0, 587.0, 581.0, 586.0)})
        _, (t,) = pipeline(held_over_split(day3), D[6], D[8], split())
        assert (t.status, t.exit_kind, t.exit_price) == (WIN, "TP", 586.7)
        assert t.pnl == pytest.approx(SHARES * 5.5) and t.r_multiple == pytest.approx(1.0)
        assert t.sessions_held == 2 and t.corporate_actions == "2024-11-07 split 2:1"

    def test_a_real_gap_after_the_split_still_stops(self):
        day3 = quiet("2024-11-08", {0: (570.0, 571.0, 569.0, 570.0)})
        _, (t,) = pipeline(held_over_split(day3), D[6], D[8], split())
        assert (t.exit_kind, t.exit_price) == ("GAP_SL", pytest.approx(570.0))

    def test_short_over_a_reverse_split(self):
        # SELL at 573.2 (TP 567.7, SL 578.7); a 1-for-2 reverse split doubles the raw price.
        frames = {"SPY": stack(make_session("2024-11-06", "DOWN"), scaled(quiet("2024-11-07", box_high=578.0), 2.0))}
        _, (raw,) = pipeline(frames, D[6], D[7])
        assert raw.exit_kind == "GAP_SL"
        _, (t,) = pipeline(frames, D[6], D[7], split(ratio=0.5))
        assert t.status == OPEN and t.mark_price == pytest.approx(577.0)

    def test_entry_after_the_split_is_untouched(self):
        # Ideas on the split day itself already trade in post-split prices: nothing to adjust.
        frames = {"SPY": stack(quiet("2024-11-06"), scaled(make_session("2024-11-07", "UP", {100: (581.2, 587.0, 581.0, 586.0)}), 0.5))}
        _, (raw,) = pipeline(frames, D[6], D[7])
        _, (t,) = pipeline(frames, D[6], D[7], split())
        assert (t.exit_kind, t.exit_price, t.pnl) == (raw.exit_kind, raw.exit_price, raw.pnl)
        assert t.corporate_actions == ""

    def test_no_dip_in_the_equity_curve(self):
        res, trades = pipeline(held_over_split(), D[6], D[7], split())
        eq = build_equity(trades, res.frames, BIG, adjustments=split())
        # Never below the quiet day's real low (576): raw, the split would show as about -500.
        assert eq["unrealised"].min() >= SHARES * (576.0 - 581.2) - 1e-9
        assert eq["equity"].iloc[-1] == pytest.approx(BIG.initial_cash + trades[0].unrealised)


class TestUnchangedWithoutActions:
    def test_other_symbols_and_empty_adjustments_are_bit_identical(self):
        frames = {"SPY": stack(make_session("2024-11-06", "UP"), quiet("2024-11-07"),
                               quiet("2024-11-08", {0: (590.0, 591.0, 589.0, 590.0)})),
                  "QQQ": stack(make_session("2024-11-06", "DOWN"), quiet("2024-11-07", box_high=578.0),
                               quiet("2024-11-08", box_high=578.0))}
        _, base = pipeline(frames, D[6], D[8])
        for adj in (NO_ADJUSTMENTS, split("GLD")):
            _, got = pipeline(frames, D[6], D[8], adj)
            assert [(t.exit_kind, t.exit_price, t.pnl, t.mark_price) for t in got] == \
                   [(t.exit_kind, t.exit_price, t.pnl, t.mark_price) for t in base]


class TestDividend:
    def test_long_over_an_ex_date_keeps_the_dividend(self):
        # A 1% dividend on the 7th: raw bars drop by 1%, a stop 1% below would gap out.
        day2 = scaled(quiet("2024-11-07"), 0.99)
        frames = {"SPY": stack(make_session("2024-11-06", "UP"), day2)}
        adj = Adjustments(mode="all", actions={"SPY": [Action("SPY", D[7], "dividend", 0.99, "dividend 5.8120")]})
        _, (t,) = pipeline(frames, D[6], D[7], adj)
        assert t.status == OPEN and t.mark_price == pytest.approx(577.0)
        _, (raw,) = pipeline(frames, D[6], D[7])
        assert raw.exit_kind == "GAP_SL"                 # raw: the 1% drop opens below the 575.7 stop


class TestReport:
    def test_gap_check_flags_an_unadjusted_split_only(self):
        res, trades = pipeline(held_over_split(), D[6], D[7], None)
        (sym, d, mv, ids), = unexplained_gaps(trades, res.frames)
        assert (sym, d, ids) == ("SPY", D[7], [1]) and mv == pytest.approx(-0.5035, abs=1e-3)
        res, trades = pipeline(held_over_split(), D[6], D[7], split())
        assert unexplained_gaps(trades, res.frames, split()) == []

    def test_report_lines_name_the_method_and_the_trades(self):
        res, trades = pipeline(held_over_split(), D[6], D[7], split())
        text = "\n".join(corporate_action_lines(split(), trades, res.frames))
        assert "Adjusted for splits, distributions and cash dividends" in text
        assert "SPY 2024-11-07 split 2:1" in text and "Trades held over an action: 1 (ids 1;" in text
        none = "\n".join(corporate_action_lines(None, trades, res.frames))
        assert none.startswith("Not adjusted")

    def test_cli_run_reports_corporate_actions(self, tmp_path):
        store = InMemoryBarStore()
        store.upsert_bars("SPY", held_over_split()["SPY"])
        idx = pd.DatetimeIndex(["2024-11-06", "2024-11-07"], tz="America/New_York")
        hist = pd.DataFrame({"Close": [290.6, 288.5], "Dividends": [0, 0], "Stock Splits": [0, 2.0]}, index=idx)
        argv = ["--from", "2024-11-06", "--to", "2024-11-07", "--markets", "SPY", "--cash", "10000",
                "--per-deal", "1000", "--no-backfill", "--gallery", "none"]
        assert run(argv, store=store, today=date(2024, 11, 20), out_root=tmp_path,
                   actions_fetch=lambda s, a, b: hist) == 0
        out = next(tmp_path.iterdir())
        summary = (out / "summary.txt").read_text(encoding="utf-8")
        assert "CORPORATE ACTIONS" in summary and "SPY 2024-11-07 split 2:1" in summary
        assert "CORPORATE ACTIONS" in (out / "report.html").read_text(encoding="utf-8")
        with open(out / "ledger.csv", newline="", encoding="utf-8") as fh:
            (row,) = list(csv.DictReader(fh))
        assert row["status"] == "OPEN" and row["corporate_actions"] == "2024-11-07 split 2:1"

        assert run(argv + ["--corporate-actions", "none"], store=store, today=date(2024, 11, 20),
                   out_root=tmp_path / "raw", actions_fetch=lambda *a: pytest.fail("fetched")) == 0
        raw = (next((tmp_path / "raw").iterdir()) / "summary.txt").read_text(encoding="utf-8")
        assert "Not adjusted (--corporate-actions none)" in raw and "overnight move -50.4%" in raw
