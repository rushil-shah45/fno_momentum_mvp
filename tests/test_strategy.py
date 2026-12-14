"""Offline tests for the strategy logic. Run:  python -m unittest discover -s tests"""

import sys
import unittest
from datetime import date, datetime, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from settings import Settings, load_settings, parse_timeframe
from strategy import (IST, Bar, Contract, OpeningRange, Position, classify, entry_time_for,
                      open_position, pick_atm, rank_movers, run_session, trade_cutoff_for)


def ts(hhmm: str) -> int:
    h, m = map(int, hhmm.split(":"))
    return int(datetime(2026, 9, 25, h, m, tzinfo=IST).timestamp())


def bar(hhmm, o, h, l, c):
    return Bar(ts(hhmm), o, h, l, c)


ARGS = dict(tolerance=0.05, close_zone=0.20, max_range_pct=3.0)
CE = Contract("1", "CE", date(2026, 9, 29), 100.0, 100)


def opening_bars(low=90.0):
    return [bar(f"09:{15 + i}", 95, 100, low, 98) for i in range(5)]


class ClassifyTests(unittest.TestCase):
    def test_call(self):
        self.assertEqual(classify(OpeningRange(100, 102, 100, 101.9), **ARGS)[0], "CALL")

    def test_put(self):
        self.assertEqual(classify(OpeningRange(102, 102, 100, 100.1), **ARGS)[0], "PUT")

    def test_close_not_near_extreme(self):
        self.assertEqual(classify(OpeningRange(100, 102, 100, 101.0), **ARGS)[0], "")

    def test_range_too_large(self):
        self.assertEqual(classify(OpeningRange(100, 110, 100, 109.9), **ARGS)[1],
                         "opening range too large")

    def test_pattern_not_qualified(self):
        self.assertEqual(classify(OpeningRange(101, 102, 100, 101.5), **ARGS)[0], "")

    def test_flat(self):
        self.assertEqual(classify(OpeningRange(100, 100, 100, 100), **ARGS)[0], "")


class SelectionTests(unittest.TestCase):
    def test_rank_aligns_direction_and_caps(self):
        rows = [{"direction": "CALL", "change_pct": c, "symbol": f"C{c}"} for c in (3, 2, 1, -1)]
        rows += [{"direction": "PUT", "change_pct": c, "symbol": f"P{c}"} for c in (-3, -2, 1)]
        got = [r["symbol"] for r in rank_movers(rows, top_n=2)]
        self.assertEqual(got, ["C3", "C2", "P-3", "P-2"])

    def test_atm_pick(self):
        cs = [Contract("a", "CE", date(2026, 9, 26), 100, 1),   # too close to expiry
              Contract("b", "CE", date(2026, 9, 29), 95, 1),
              Contract("c", "CE", date(2026, 9, 29), 105, 1),
              Contract("d", "CE", date(2026, 10, 27), 101, 1)]
        self.assertEqual(pick_atm(cs, 104, date(2026, 9, 25), 3).security_id, "c")


class PositionTests(unittest.TestCase):
    def make(self, later, **kw):
        bars = [bar("09:15", 95, 100, 90.0, 98),
                bar("09:20", 100, 105, 99, 102)] + later
        pos, rest, why = open_position("X", "CALL", CE, bars, kw.get("risk", 2000), kw.get("enf", True))
        return pos, rest, why

    def test_breakout_call_entry_and_stop(self):
        bars = [bar("09:15", 95, 100, 90, 98),
                bar("09:20", 99, 100, 98, 99),
                bar("09:25", 99, 105, 99, 103)]
        pos, rest, why = open_position("X", "CALL", CE, bars, 5000, True)
        self.assertIsNotNone(pos)
        self.assertEqual(why, "")
        self.assertEqual((pos.entry, pos.initial_stop), (103, 90))
        self.assertEqual(pos.lots, 1)
        self.assertEqual(len(rest), 0)

    def test_breakdown_put_entry_and_stop(self):
        pe = Contract("2", "PE", date(2026, 9, 29), 100.0, 100)
        bars = [bar("09:15", 95, 100, 90, 92),
                bar("09:20", 91, 91, 85, 88)]
        pos, rest, why = open_position("X", "PUT", pe, bars, 5000, True)
        self.assertIsNotNone(pos)
        self.assertEqual(why, "")
        self.assertEqual((pos.entry, pos.initial_stop), (88, 100))
        self.assertEqual(pos.lots, 1)

    def test_no_breakout_before_1130_skips(self):
        bars = [bar("09:15", 95, 100, 90, 98),
                bar("09:20", 95, 99, 94, 98),
                bar("11:25", 95, 100, 94, 99)]
        pos, _, why = open_position("X", "CALL", CE, bars, 5000, True)
        self.assertIsNone(pos)
        self.assertEqual(why, "no breakout/breakdown confirmation by 11:30")

    def test_breakout_after_1130_is_not_taken(self):
        bars = [bar("09:15", 95, 100, 90, 98),
                bar("09:20", 95, 99, 94, 98),
                bar("11:30", 100, 105, 99, 102)]
        pos, _, why = open_position("X", "CALL", CE, bars, 5000, True)
        self.assertIsNone(pos)
        self.assertEqual(why, "no breakout/breakdown confirmation by 11:30")

    def test_spot_breakout_call_entry_and_stop(self):
        spot_bars = [bar("09:15", 2500, 2520, 2490, 2515),
                     bar("09:20", 2515, 2525, 2510, 2522)]  # Breakout above 2520
        opt_bars = [bar("09:15", 50, 55, 45, 52),
                    bar("09:20", 52, 65, 50, 62),
                    bar("09:25", 62, 68, 60, 66)]
        pos, rest, why = open_position("RELIANCE", "CALL", CE, opt_bars, 5000, True, spot_bars=spot_bars)
        self.assertIsNotNone(pos)
        self.assertEqual(why, "")
        self.assertEqual((pos.entry, pos.initial_stop), (62, 45))
        self.assertEqual(pos.lots, 1)
        self.assertEqual(len(rest), 1)

    def test_spot_breakdown_put_entry_and_stop(self):
        pe = Contract("2", "PE", date(2026, 9, 29), 100.0, 100)
        spot_bars = [bar("09:15", 2500, 2510, 2480, 2485),
                     bar("09:20", 2485, 2488, 2470, 2475)]  # Breakdown below 2480
        opt_bars = [bar("09:15", 40, 55, 38, 50),
                    bar("09:20", 50, 68, 49, 65)]
        pos, rest, why = open_position("RELIANCE", "PUT", pe, opt_bars, 5000, True, spot_bars=spot_bars)
        self.assertIsNotNone(pos)
        self.assertEqual(why, "")
        self.assertEqual((pos.entry, pos.initial_stop), (65, 38))
        self.assertEqual(pos.lots, 1)

    def test_spot_no_breakout_skips_even_if_option_moves(self):
        spot_bars = [bar("09:15", 2500, 2520, 2490, 2515),
                     bar("09:20", 2515, 2518, 2510, 2514)]  # Inside range, no breakout
        opt_bars = [bar("09:15", 50, 55, 45, 52),
                    bar("09:20", 52, 70, 50, 68)]  # Option moved but spot didn't
        pos, _, why = open_position("RELIANCE", "CALL", CE, opt_bars, 5000, True, spot_bars=spot_bars)
        self.assertIsNone(pos)
        self.assertEqual(why, "no breakout/breakdown confirmation by 11:30")

    def test_stop_hit(self):
        pos, rest, _ = self.make([bar("09:25", 102, 103, 89, 90)])
        run_session([pos], {"X": rest}, 10**9, time(15, 0))
        self.assertEqual((pos.status, pos.exit_price), ("EXIT_STOP", 90.0))
        self.assertAlmostEqual(pos.r_multiple, -1.0)

    def test_trailing_then_stop(self):
        pos, rest, _ = self.make([bar("09:25", 102, 104, 101, 103.5),
                                  bar("09:30", 103.5, 108, 106, 107),
                                  bar("09:35", 107, 107, 104, 105)])
        run_session([pos], {"X": rest}, 10**9, time(15, 0))
        self.assertTrue(pos.trailing)
        self.assertEqual((pos.status, pos.exit_price), ("EXIT_STOP", 105.0))
        self.assertGreater(pos.pnl, 0)

    def test_always_one_lot(self):
        pos, _, _ = self.make([], risk=500)
        self.assertEqual(pos.lots, 1)
        pos2, _, _ = self.make([], risk=50000)
        self.assertEqual(pos2.lots, 1)

    def test_force_exit(self):
        pos, rest, _ = self.make([bar("14:55", 102, 103, 101, 102), bar("15:00", 102, 103, 101, 102)])
        run_session([pos], {"X": rest}, 10**9, time(15, 0))
        self.assertEqual((pos.status, pos.exit_price), ("EXIT_FORCED", 102.0))

    def test_daily_loss_limit_closes_open_positions(self):
        pos, rest, _ = self.make([bar("09:25", 102, 102.5, 95, 95)])
        note = run_session([pos], {"X": rest}, 500, time(15, 0))
        self.assertEqual(note, "daily loss limit hit")
        self.assertEqual(pos.status, "EXIT_DAILY_LOSS")

    def test_still_open(self):
        pos, rest, _ = self.make([bar("09:25", 102, 103, 101, 102.5)])
        run_session([pos], {"X": rest}, 10**9, time(15, 0))
        self.assertEqual(pos.status, "OPEN")

    def test_run_session_with_prior_positions_not_in_later(self):
        # A previously closed position (e.g. INDHOTEL) loaded from trades.csv has no new bars in `later`
        prior_pos = Position(
            symbol="INDHOTEL", direction="CALL", contract=CE, lots=1,
            entry_ts=1000, entry=500.0, initial_stop=490.0, stop=490.0, risk=10.0,
            status="EXIT_STOP", exit_price=490.0
        )
        pos, rest, _ = self.make([bar("09:25", 102, 103, 101, 102.5)])
        # Must not raise KeyError: 'INDHOTEL'
        note = run_session([prior_pos, pos], {"X": rest}, 10**9, time(15, 0))
        self.assertEqual(prior_pos.status, "EXIT_STOP")
        self.assertEqual(pos.status, "OPEN")


class TimeframeTests(unittest.TestCase):
    def test_parse_timeframe_variants(self):
        self.assertEqual(parse_timeframe("1m"), 1)
        self.assertEqual(parse_timeframe("5m"), 5)
        self.assertEqual(parse_timeframe("15min"), 15)
        self.assertEqual(parse_timeframe("1minute"), 1)
        self.assertEqual(parse_timeframe("5"), 5)
        with self.assertRaises(ValueError):
            parse_timeframe("0m")
        with self.assertRaises(ValueError):
            parse_timeframe("abc")

    def test_settings_timeframe_properties(self):
        cfg_1m = Settings(timeframe_minutes=1)
        self.assertEqual(cfg_1m.candle_interval, "1minute")
        self.assertEqual(cfg_1m.timeframe_seconds, 60)
        self.assertEqual(cfg_1m.timeframe_label, "1m")

        cfg_5m = Settings(timeframe_minutes=5)
        self.assertEqual(cfg_5m.candle_interval, "5minute")
        self.assertEqual(cfg_5m.timeframe_seconds, 300)
        self.assertEqual(cfg_5m.timeframe_label, "5m")

    def test_load_settings_reads_env_timeframe(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {"TIMEFRAME": "5m"}):
            self.assertEqual(load_settings().timeframe_minutes, 5)
        with mock.patch.dict(os.environ, {"TIMEFRAME": "1m"}):
            self.assertEqual(load_settings().timeframe_minutes, 1)

    def test_1m_entry_and_cutoff_windows(self):
        self.assertEqual(entry_time_for(1), time(9, 16))
        self.assertEqual(trade_cutoff_for(1), time(11, 29))
        self.assertEqual(entry_time_for(5), time(9, 20))
        self.assertEqual(trade_cutoff_for(5), time(11, 25))

    def test_open_position_1m_breakout_at_0916(self):
        spot_bars = [bar("09:15", 2500, 2510, 2498, 2508),
                     bar("09:16", 2508, 2515, 2507, 2514)]
        opt_bars = [bar("09:15", 50, 54, 48, 53),
                    bar("09:16", 53, 60, 52, 59),
                    bar("09:17", 59, 63, 57, 61)]
        pos, rest, why = open_position("RELIANCE", "CALL", CE, opt_bars, 5000, True,
                                       spot_bars=spot_bars, timeframe_minutes=1)
        self.assertIsNotNone(pos)
        self.assertEqual(why, "")
        self.assertEqual((pos.entry, pos.initial_stop), (59, 48))
        self.assertEqual(len(rest), 1)

    def test_open_position_1m_cutoff_1129_allowed_1130_rejected(self):
        bars_ok = [bar("09:15", 95, 100, 90, 98),
                   bar("11:29", 100, 105, 99, 102)]
        pos, _, why = open_position("X", "CALL", CE, bars_ok, 5000, True, timeframe_minutes=1)
        self.assertIsNotNone(pos)
        self.assertEqual(why, "")

        bars_late = [bar("09:15", 95, 100, 90, 98),
                     bar("09:16", 96, 99, 95, 97),
                     bar("11:30", 100, 105, 99, 102)]
        pos2, _, why2 = open_position("X", "CALL", CE, bars_late, 5000, True, timeframe_minutes=1)
        self.assertIsNone(pos2)
        self.assertEqual(why2, "no breakout/breakdown confirmation by 11:30")


if __name__ == "__main__":
    unittest.main()
