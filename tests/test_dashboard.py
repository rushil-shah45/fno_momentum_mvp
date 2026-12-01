"""Offline tests for the dashboard (temp data folder, no network to brokers)."""

import csv
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dashboard

FIELDS = ["symbol", "direction", "option", "strike", "expiry", "lots", "qty", "capital_used",
          "entry_time", "entry", "initial_stop", "stop_now", "exit_time", "exit_or_last",
          "pnl", "r_multiple", "trailing", "status"]


def trade(symbol, pnl, status="EXIT_STOP", r=1.0, trailing=False, capital_used=1000.0):
    return dict(symbol=symbol, direction="CALL", option="CE", strike=1400.0, expiry="2026-09-29",
                lots=1, qty=100, capital_used=capital_used, entry_time="09:20:00", entry=10.0,
                initial_stop=9.0, stop_now=9.0, exit_time="" if status == "OPEN" else "10:05:00",
                exit_or_last=11.0, pnl=pnl, r_multiple=r, trailing=trailing, status=status)


def write_day(root: Path, day: str, rows: list[dict]):
    (root / day).mkdir(parents=True)
    with (root / day / "trades.csv").open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)


class FormatTests(unittest.TestCase):
    def test_inr_grouping(self):
        self.assertEqual(dashboard.inr(1234567), "₹12,34,567")
        self.assertEqual(dashboard.inr(-950), "-₹950")
        self.assertEqual(dashboard.inr(0), "₹0")
        self.assertEqual(dashboard.inr(100000), "₹1,00,000")


class StatsTests(unittest.TestCase):
    def test_summary_numbers(self):
        rows = [dict(trade("A", 300), pnl=300.0), dict(trade("B", -100), pnl=-100.0),
                dict(trade("C", 100), pnl=100.0), dict(trade("D", 50, "OPEN"), pnl=50.0)]
        s = dashboard.summarize(rows)
        self.assertEqual((s["trades"], s["closed"], s["open"], s["wins"], s["losses"]), (4, 3, 1, 2, 1))
        self.assertAlmostEqual(s["win_rate"], 66.666, places=2)       # open trade excluded
        self.assertEqual((s["net"], s["realised"], s["unrealised"]), (350.0, 300.0, 50.0))
        self.assertAlmostEqual(s["profit_factor"], 4.0)

    def test_empty_summary(self):
        s = dashboard.summarize([])
        self.assertIsNone(s["win_rate"])
        self.assertIsNone(s["profit_factor"])


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patch = mock.patch.object(dashboard, "DATA", self.root)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_history_drawdown_and_curve(self):
        write_day(self.root, "2026-09-21", [trade("A", 500.0)])
        write_day(self.root, "2026-09-22", [trade("A", -800.0)])
        write_day(self.root, "2026-09-23", [trade("A", 200.0)])
        h = dashboard.history()
        self.assertEqual([round(v) for _, v in h["cumulative"]], [500, -300, -100])
        self.assertEqual(h["stats"]["max_drawdown"], 800.0)
        self.assertEqual((h["stats"]["days"], h["stats"]["winning_days"]), (3, 2))

    def test_render_shows_trade_and_totals(self):
        write_day(self.root, "2026-09-25", [trade("RELIANCE", 1234.0), trade("TCS", -500.0)])
        html = dashboard.render("2026-09-25")
        for text in ("RELIANCE", "TCS", "₹1,234", "-₹500", "50%", "09:20:00", "10:05:00", "PAPER ONLY"):
            self.assertIn(text, html)
        self.assertNotIn("<script", html.lower())                    # no JavaScript at all

    def test_render_capital_used_and_trailing(self):
        write_day(self.root, "2026-09-25", [
            trade("RELIANCE", 500.0, status="OPEN", trailing=True, capital_used=25000.0),
            trade("TCS", -200.0, status="EXIT_STOP", trailing=True, capital_used=15000.0),
            trade("INFY", -100.0, status="EXIT_STOP", trailing=False, capital_used=8000.0),
        ])
        html = dashboard.render("2026-09-25")
        self.assertIn("Capital Used", html)
        self.assertIn("₹25,000", html)
        self.assertIn("₹15,000", html)
        self.assertIn("₹8,000", html)
        self.assertIn("TSL active", html)
        self.assertIn("Trailed", html)
        self.assertIn("Fixed", html)

    def test_render_ltp_change_and_trail_sl_prices(self):
        write_day(self.root, "2026-09-25", [
            dict(symbol="RELIANCE", direction="CALL", option="CE", strike=1400.0, expiry="2026-09-29",
                 lots=1, qty=100, capital_used=10000.0, entry_time="09:20:00", entry=100.0,
                 initial_stop=90.0, stop_now=105.0, exit_time="", exit_or_last=110.0,
                 pnl=1000.0, r_multiple=1.0, trailing=True, status="OPEN"),
            dict(symbol="TCS", direction="PUT", option="PE", strike=3500.0, expiry="2026-09-29",
                 lots=1, qty=50, capital_used=5000.0, entry_time="09:25:00", entry=100.0,
                 initial_stop=110.0, stop_now=110.0, exit_time="10:00:00", exit_or_last=95.0,
                 pnl=-250.0, r_multiple=-0.5, trailing=False, status="EXIT_STOP"),
        ])
        html = dashboard.render("2026-09-25")
        self.assertIn("Trail SL ₹", html)
        self.assertIn("LTP / Exit ₹", html)
        self.assertIn("LTP Change", html)
        # RELIANCE: entry 100, last 110 -> diff +10.00 (+10.0%), trailSL 105.00
        self.assertIn("+10.00 (+10.0%)", html)
        self.assertIn("105.00", html)
        # TCS: entry 100, last 95 -> diff -5.00 (-5.0%), initial stop 110.00
        self.assertIn("-5.00 (-5.0%)", html)
        self.assertIn("110.00", html)

    def test_render_active_trade_banner_and_fast_refresh(self):
        write_day(self.root, "2026-09-25", [
            dict(symbol="RELIANCE", direction="CALL", option="CE", strike=1400.0, expiry="2026-09-29",
                 lots=1, qty=100, capital_used=10000.0, entry_time="09:20:00", entry=100.0,
                 initial_stop=90.0, stop_now=105.0, exit_time="", exit_or_last=112.5,
                 pnl=1250.0, r_multiple=1.25, trailing=True, status="OPEN"),
        ])
        html = dashboard.render("2026-09-25")
        self.assertIn("Active Positions (Live Tracker)", html)
        self.assertIn("● ACTIVE POSITION", html)
        self.assertIn("TSL active (Trailing)", html)
        self.assertIn("₹112.50", html)
        self.assertIn("₹105.00", html)
        self.assertIn("row-open", html)

    def test_html_is_escaped(self):
        write_day(self.root, "2026-09-25", [trade("<script>alert(1)</script>", 10.0)])
        html = dashboard.render("2026-09-25")
        self.assertNotIn("<script>alert", html)
        self.assertIn("&lt;script&gt;", html)

    def test_empty_data_renders(self):
        html = dashboard.render(None)
        self.assertIn("No trades recorded", html)

    def test_malformed_row_is_skipped(self):
        write_day(self.root, "2026-09-25", [trade("OK", 5.0), dict(trade("BAD", 1.0), pnl="oops")])
        self.assertEqual([t["symbol"] for t in dashboard.load_trades("2026-09-25")], ["OK"])

    def test_load_trades_deduplicates_by_symbol(self):
        # Multiple rows for RELIANCE (one EXIT_STOP, one OPEN)
        write_day(self.root, "2026-09-25", [
            trade("RELIANCE", -500.0, status="EXIT_STOP"),
            trade("RELIANCE", 1000.0, status="OPEN"),
            trade("TCS", 200.0, status="EXIT_STOP"),
            trade("TCS", 300.0, status="EXIT_STOP"),
        ])
        trades = dashboard.load_trades("2026-09-25")
        self.assertEqual(len(trades), 2)
        symbols = {t["symbol"] for t in trades}
        self.assertEqual(symbols, {"RELIANCE", "TCS"})
        rel = next(t for t in trades if t["symbol"] == "RELIANCE")
        # Should prefer OPEN
        self.assertEqual(rel["status"], "OPEN")

    def test_bad_date_param_is_ignored(self):
        html = dashboard.render("../../etc/passwd")
        self.assertNotIn("passwd", html)

    def test_render_live_includes_websocket_script_and_containers(self):
        html = dashboard.render()
        self.assertIn("<script>", html)
        self.assertIn("WebSocket", html)
        self.assertIn('id="active-trades-container"', html)
        self.assertIn('id="trades-table-container"', html)
        self.assertIn('id="day-cards-container"', html)
        self.assertIn('id="ws-badge"', html)

    def test_websocket_frame_encoding(self):
        # Short payload (<126 bytes)
        frame1 = dashboard.make_ws_frame("hello")
        self.assertEqual(frame1[:2], b"\x81\x05")
        self.assertEqual(frame1[2:], b"hello")

        # Medium payload (>=126 bytes)
        payload2 = "x" * 200
        frame2 = dashboard.make_ws_frame(payload2)
        self.assertEqual(frame2[0], 0x81)
        self.assertEqual(frame2[1], 126)
        self.assertEqual(len(frame2), 2 + 2 + 200)

        # Control frames
        self.assertEqual(dashboard.make_pong_frame(b"ping"), b"\x8a\x04ping")
        self.assertEqual(dashboard.make_close_frame(), b"\x88\x00")

    def test_broadcast_trade_update_sends_to_clients(self):
        write_day(self.root, "2026-09-25", [trade("RELIANCE", 1500.0, status="OPEN")])
        mock_socket = mock.MagicMock()
        with dashboard._CLIENTS_LOCK:
            dashboard._WS_CLIENTS[mock_socket] = "2026-09-25"

        try:
            dashboard.broadcast_trade_update("2026-09-25")
            mock_socket.sendall.assert_called_once()
            call_args = mock_socket.sendall.call_args[0][0]
            # Frame starts with 0x81 (text)
            self.assertEqual(call_args[0], 0x81)
            # Contains JSON payload with trade_update
            self.assertIn(b"trade_update", call_args)
            self.assertIn(b"RELIANCE", call_args)
            self.assertIn(b"active_banner", call_args)
        finally:
            with dashboard._CLIENTS_LOCK:
                dashboard._WS_CLIENTS.pop(mock_socket, None)

    def test_broadcast_trade_update_does_not_leak_across_days(self):
        today_str = dashboard.datetime.now(dashboard.IST).strftime("%Y-%m-%d")
        write_day(self.root, "2026-09-24", [trade("OTHER_DAY_STOCK", 999.0, status="OPEN")])
        write_day(self.root, today_str, [trade("TODAY_STOCK", 100.0, status="OPEN")])
        today_sock = mock.MagicMock()
        other_sock = mock.MagicMock()
        with dashboard._CLIENTS_LOCK:
            dashboard._WS_CLIENTS[today_sock] = today_str
            dashboard._WS_CLIENTS[other_sock] = "2026-09-24"

        try:
            dashboard.broadcast_trade_update("2026-09-24")
            today_sock.sendall.assert_not_called()
            other_sock.sendall.assert_called_once()
        finally:
            with dashboard._CLIENTS_LOCK:
                dashboard._WS_CLIENTS.pop(today_sock, None)
                dashboard._WS_CLIENTS.pop(other_sock, None)

    def test_get_trade_update_payload_structure(self):
        write_day(self.root, "2026-09-25", [trade("RELIANCE", 1500.0, status="OPEN")])
        payload = dashboard.get_trade_update_payload("2026-09-25")
        self.assertEqual(payload["type"], "trade_update")
        self.assertEqual(payload["day"], "2026-09-25")
        self.assertEqual(len(payload["trades"]), 1)
        self.assertEqual(payload["trades"][0]["symbol"], "RELIANCE")
        self.assertIn("html", payload)
        self.assertIn("active_banner", payload["html"])
        self.assertIn("trade_table", payload["html"])
        self.assertIn("day_cards", payload["html"])
        self.assertEqual(dashboard.Handler.protocol_version, "HTTP/1.1")

    def test_http_server(self):
        write_day(self.root, "2026-09-25", [trade("INFY", 77.0)])
        try:
            server = dashboard.make_server(port=0)
        except (PermissionError, OSError) as e:
            self.skipTest(f"Socket binding restricted: {e}")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            body = urllib.request.urlopen(f"{base}/?date=2026-09-25").read().decode()
            self.assertIn("INFY", body)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/secret")
            self.assertEqual(ctx.exception.code, 404)
        except (urllib.error.URLError, PermissionError, OSError) as e:
            if "Operation not permitted" in str(e):
                self.skipTest(f"Socket networking restricted: {e}")
            raise
        finally:
            server.shutdown()
            server.server_close()


class BrokerSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patch = mock.patch.object(dashboard, "DATA", self.root)
        self.patch.start()
        dashboard._LAST_BROKER_SYNC.clear()
        dashboard._BROKER_TRADES_CACHE.clear()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _write_live_day(self, day: str, rows: list[dict]):
        fields = FIELDS + ["trail_sl", "ltp", "price_change", "price_change_pct", "mode", "order_id", "exit_order_id"]
        (self.root / day).mkdir(parents=True, exist_ok=True)
        with (self.root / day / "trades.csv").open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)

    def test_sync_pending_to_open_and_ltp_update(self):
        today_str = dashboard.datetime.now(dashboard.IST).strftime("%Y-%m-%d")
        row = dict(trade("RELIANCE", 0.0, status="PENDING"),
                   entry=100.0, initial_stop=90.0, stop_now=90.0, trail_sl=90.0,
                   ltp=100.0, exit_or_last=100.0, price_change=0.0, price_change_pct=0.0,
                   mode="live", order_id="ORD101", exit_order_id="")
        self._write_live_day(today_str, [row])

        mock_broker = mock.MagicMock()
        mock_broker.get_order_list.return_value = [
            {"order_id": "ORD101", "status": "EXECUTED", "action": "BUY", "symbol": "RELIANCE", "average_price": 101.0}
        ]
        mock_broker.get_trade_list.return_value = [
            {"order_id": "ORD101", "action": "BUY", "symbol": "RELIANCE", "price": 101.0, "qty": 100}
        ]
        mock_broker.get_positions.return_value = [
            {"symbol": "RELIANCE26DEC1400CE", "net_qty": 100, "ltp": 111.0}
        ]

        with mock.patch.object(dashboard, "_get_live_broker", return_value=mock_broker):
            trades = dashboard.load_trades(today_str)

        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["status"], "OPEN")
        self.assertEqual(trades[0]["entry"], 101.0)
        self.assertEqual(trades[0]["ltp"], 111.0)
        self.assertEqual(trades[0]["pnl"], 1000.0)

    def test_sync_manual_close_captures_exit_order_id(self):
        today_str = dashboard.datetime.now(dashboard.IST).strftime("%Y-%m-%d")
        row = dict(trade("RELIANCE", 500.0, status="OPEN"),
                   entry=100.0, initial_stop=90.0, stop_now=102.0, trail_sl=102.0,
                   ltp=105.0, exit_or_last=105.0, price_change=5.0, price_change_pct=5.0,
                   mode="live", order_id="ORD101", exit_order_id="")
        self._write_live_day(today_str, [row])

        mock_broker = mock.MagicMock()
        mock_broker.get_order_list.return_value = [
            {"order_id": "ORD101", "status": "EXECUTED", "action": "BUY", "symbol": "RELIANCE", "average_price": 100.0},
            {"order_id": "SELL_MAN_42", "status": "EXECUTED", "action": "SELL", "symbol": "RELIANCE", "average_price": 115.0},
        ]
        mock_broker.get_trade_list.return_value = [
            {"order_id": "ORD101", "action": "BUY", "symbol": "RELIANCE", "price": 100.0, "qty": 100},
            {"order_id": "SELL_MAN_42", "action": "SELL", "symbol": "RELIANCE", "price": 115.0, "qty": 100},
        ]
        mock_broker.get_positions.return_value = [
            {"symbol": "RELIANCE", "net_qty": 0}
        ]

        with mock.patch.object(dashboard, "_get_live_broker", return_value=mock_broker):
            trades = dashboard.load_trades(today_str)

        self.assertEqual(trades[0]["status"], "EXIT_EXTERNAL")
        self.assertEqual(trades[0]["exit_order_id"], "SELL_MAN_42")
        self.assertEqual(trades[0]["exit_or_last"], 115.0)
        self.assertEqual(trades[0]["pnl"], 1500.0)

    def test_sync_trailed_out_updates_exact_exit_price_from_exit_order_id(self):
        today_str = dashboard.datetime.now(dashboard.IST).strftime("%Y-%m-%d")
        row = dict(trade("TCS", 500.0, status="EXIT_STOP", trailing=True),
                   entry=100.0, initial_stop=90.0, stop_now=105.0, trail_sl=105.0,
                   ltp=105.0, exit_or_last=105.0, price_change=5.0, price_change_pct=5.0,
                   mode="live", order_id="ORD201", exit_order_id="EXIT202")
        self._write_live_day(today_str, [row])

        mock_broker = mock.MagicMock()
        mock_broker.get_order_list.return_value = [
            {"order_id": "ORD201", "status": "EXECUTED", "action": "BUY", "symbol": "TCS", "average_price": 100.0},
            {"order_id": "EXIT202", "status": "EXECUTED", "action": "SELL", "symbol": "TCS", "average_price": 104.5},
        ]
        mock_broker.get_trade_list.return_value = [
            {"order_id": "ORD201", "action": "BUY", "symbol": "TCS", "price": 100.0, "qty": 100},
            {"order_id": "EXIT202", "action": "SELL", "symbol": "TCS", "price": 104.5, "qty": 100},
        ]
        mock_broker.get_positions.return_value = []

        with mock.patch.object(dashboard, "_get_live_broker", return_value=mock_broker):
            trades = dashboard.load_trades(today_str)
            html = dashboard.render(today_str)

        self.assertEqual(trades[0]["exit_or_last"], 104.5)
        self.assertEqual(trades[0]["pnl"], 450.0)
        self.assertIn("Trailed out", html)

    def test_sync_rejected_order_updates_status(self):
        today_str = dashboard.datetime.now(dashboard.IST).strftime("%Y-%m-%d")
        row = dict(trade("INFY", 0.0, status="PENDING"),
                   entry=100.0, initial_stop=90.0, stop_now=90.0, trail_sl=90.0,
                   ltp=100.0, exit_or_last=100.0, price_change=0.0, price_change_pct=0.0,
                   mode="live", order_id="ORD301", exit_order_id="")
        self._write_live_day(today_str, [row])

        mock_broker = mock.MagicMock()
        mock_broker.get_order_list.return_value = [
            {"order_id": "ORD301", "status": "REJECTED", "action": "BUY", "symbol": "INFY"}
        ]
        mock_broker.get_trade_list.return_value = []
        mock_broker.get_positions.return_value = []

        with mock.patch.object(dashboard, "_get_live_broker", return_value=mock_broker):
            trades = dashboard.load_trades(today_str)
            html = dashboard.render(today_str)

        self.assertEqual(trades[0]["status"], "ORDER_REJECTED")
        self.assertIn("Rejected", html)

    def test_broker_trades_without_local_csv_and_ignores_ghost_csv(self):
        """Dashboard builds today's trade list purely from broker API (even with no trades.csv or stale CSV)."""
        today_str = dashboard.datetime.now(dashboard.IST).strftime("%Y-%m-%d")
        # Write a stale ghost trade in local CSV that does NOT exist on broker
        ghost = dict(trade("GHOST_LOCAL", 9999.0, status="OPEN"), mode="live", order_id="OLD_GHOST")
        self._write_live_day(today_str, [ghost])

        mock_broker = mock.MagicMock()
        mock_broker.get_order_list.return_value = [
            {"order_id": "B_ORD1", "status": "EXECUTED", "action": "BUY", "symbol": "SBIN26DEC800CE", "security_id": "9001"},
            {"order_id": "B_ORD2", "status": "EXECUTED", "action": "BUY", "symbol": "HDFC26DEC1600PE", "security_id": "9002"},
            {"order_id": "B_SELL2", "status": "EXECUTED", "action": "SELL", "symbol": "HDFC26DEC1600PE", "security_id": "9002"},
        ]
        mock_broker.get_trade_list.return_value = [
            {"order_id": "B_ORD1", "action": "BUY", "symbol": "SBIN26DEC800CE", "security_id": "9001", "price": 20.0, "qty": 750, "time": "09:20:05"},
            {"order_id": "B_ORD2", "action": "BUY", "symbol": "HDFC26DEC1600PE", "security_id": "9002", "price": 30.0, "qty": 300, "time": "09:22:00"},
            {"order_id": "B_SELL2", "action": "SELL", "symbol": "HDFC26DEC1600PE", "security_id": "9002", "price": 35.0, "qty": 300, "time": "09:40:10"},
        ]
        mock_broker.get_positions.return_value = [
            {"symbol": "SBIN26DEC800CE", "security_id": "9001", "net_qty": 750, "ltp": 24.0, "pnl": 3100.0},
            {"symbol": "HDFC26DEC1600PE", "security_id": "9002", "net_qty": 0, "realized_pnl": 1480.0},
        ]

        with mock.patch.object(dashboard, "_get_live_broker", return_value=mock_broker):
            trades = dashboard.load_trades(today_str)
            html = dashboard.render(today_str)

        symbols = [t["symbol"] for t in trades]
        self.assertNotIn("GHOST_LOCAL", symbols)
        self.assertEqual(len(trades), 2)

        sbin = next(t for t in trades if "SBIN" in t["symbol"])
        hdfc = next(t for t in trades if "HDFC" in t["symbol"])
        self.assertEqual(sbin["status"], "OPEN")
        self.assertEqual(sbin["pnl"], 3100.0)   # explicit broker P&L
        self.assertEqual(hdfc["status"], "EXIT_EXTERNAL")
        self.assertEqual(hdfc["exit_order_id"], "B_SELL2")
        self.assertEqual(hdfc["pnl"], 1480.0)   # explicit broker realized P&L
        self.assertIn("₹4,580", html)           # total day P&L from broker = 3100 + 1480


if __name__ == "__main__":
    unittest.main()
