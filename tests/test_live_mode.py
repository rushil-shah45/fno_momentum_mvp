"""Unit tests for Live Trading Mode, Margin Checks, and Broker Order Execution."""

import io
import json
import tempfile
import unittest
import zipfile
from datetime import date, datetime, time
from pathlib import Path
from unittest import mock

# Mock urlopen before breeze_connect is imported
_zbuf = io.BytesIO()
with zipfile.ZipFile(_zbuf, "w") as _zf:
    pass
_zip_bytes = _zbuf.getvalue()

class _FakeResp:
    def read(self):
        return _zip_bytes

_p = mock.patch("urllib.request.urlopen", return_value=_FakeResp())
_p.start()
try:
    import breeze_connect
finally:
    _p.stop()

import auth
import broker
import run
import settings
from settings import Settings
from strategy import IST, Bar, Contract, OpeningRange, Position


class TradingModeSettingsTests(unittest.TestCase):
    def test_settings_trading_mode_default_paper(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            with mock.patch("settings._read_env_file", return_value={}):
                cfg = settings.load_settings()
                self.assertEqual(cfg.trading_mode, "paper")

    def test_settings_trading_mode_live(self):
        with mock.patch.dict("os.environ", {"TRADING_MODE": "live"}):
            with mock.patch("settings._read_env_file", return_value={}):
                cfg = settings.load_settings()
                self.assertEqual(cfg.trading_mode, "live")

    def test_settings_trading_mode_case_insensitive(self):
        with mock.patch.dict("os.environ", {"MODE": "LIVE"}):
            with mock.patch("settings._read_env_file", return_value={}):
                cfg = settings.load_settings()
                self.assertEqual(cfg.trading_mode, "live")


class INDMoneyLiveMarginAndOrderTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Settings(
            active_broker="indmoney",
            trading_mode="live",
            indmoney_client_id="test_client",
            indmoney_access_token="test_token",
        )
        with mock.patch.object(auth, "get_access_token", return_value="test_token"):
            self.broker = broker.INDMoney(self.cfg)

    def test_get_funds_and_margin(self):
        fake_response = {
            "status": "Ok",
            "result": [
                {
                    "availableMargin": 75000.0,
                    "fnoDay": 0.0,
                    "fnoNrml": 50000.0,
                    "marginUsed": 10000.0,
                }
            ],
        }
        with mock.patch.object(self.broker, "_get", return_value=fake_response):
            funds = self.broker.get_funds()
            self.assertEqual(funds["available_margin"], 75000.0)
            self.assertEqual(funds["fno_margin"], 50000.0)
            self.assertEqual(self.broker.get_fno_margin(), 50000.0)

    def test_check_margin_available(self):
        contract = Contract("NFO_51011", "CE", date(2026, 11, 26), 2800.0, 250)
        # Required = 100 * 250 * 1 = 25,000
        with mock.patch.object(self.broker, "get_fno_margin", return_value=30000.0):
            avail, req, cur = self.broker.check_margin_available(contract, price=100.0, lots=1)
            self.assertTrue(avail)
            self.assertEqual(req, 25000.0)
            self.assertEqual(cur, 30000.0)

        with mock.patch.object(self.broker, "get_fno_margin", return_value=15000.0):
            avail, req, cur = self.broker.check_margin_available(contract, price=100.0, lots=1)
            self.assertFalse(avail)
            self.assertEqual(req, 25000.0)
            self.assertEqual(cur, 15000.0)

    def test_place_order(self):
        contract = Contract("NFO_51011", "CE", date(2026, 11, 26), 2800.0, 250)
        fake_res = {"status": "success", "order_id": "IND123456"}
        with mock.patch.object(self.broker, "_post", return_value=fake_res) as mock_post:
            res = self.broker.place_order("RELIANCE", contract, action="BUY", qty=250, price=105.0)
            self.assertEqual(res["order_id"], "IND123456")
            mock_post.assert_called_once()
            called_path, called_kwargs = mock_post.call_args[0][0], mock_post.call_args[1]
            self.assertEqual(called_path, "/order")
            payload = called_kwargs["payload"]
            self.assertEqual(payload["txn_type"], "BUY")
            self.assertEqual(payload["security_id"], "51011")
            self.assertEqual(payload["qty"], 250)
            self.assertEqual(payload["product"], "MARGIN")

    def test_get_trade_list(self):
        fake_trades = {
            "result": [
                {
                    "order_id": "IND123456",
                    "trade_id": "TRD999",
                    "security_id": "51011",
                    "trading_symbol": "RELIANCE26NOV2800CE",
                    "trade_price": 105.5,
                    "trade_qty": 250,
                    "txn_type": "BUY",
                    "status": "EXECUTED",
                }
            ]
        }
        with mock.patch.object(self.broker, "_get", return_value=fake_trades):
            trades = self.broker.get_trade_list("2026-11-09")
            self.assertEqual(len(trades), 1)
            self.assertEqual(trades[0]["order_id"], "IND123456")
            self.assertEqual(trades[0]["price"], 105.5)
            self.assertEqual(trades[0]["qty"], 250)


class ICICILiveMarginAndOrderTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Settings(
            active_broker="icici",
            trading_mode="live",
            icici_api_key="key",
            icici_api_secret="secret",
            icici_session_token="token",
        )
        with mock.patch.object(auth, "get_access_token", return_value="token"):
            with mock.patch("breeze_connect.BreezeConnect") as mock_breeze:
                self.broker = broker.ICICIDirect(self.cfg)
                self.mock_breeze = mock_breeze.return_value

    def test_get_funds_and_margin(self):
        self.mock_breeze.get_funds.return_value = {
            "Success": {
                "total_bank_balance": 100000.0,
                "allocated_fno": 60000.0,
                "block_by_trade_equity": 0.0,
            }
        }
        self.mock_breeze.get_margin.return_value = {
            "Success": {
                "cash_limit": 60000.0,
                "block_by_trade": 5000.0,
            }
        }
        funds = self.broker.get_funds()
        self.assertEqual(funds["fno_margin"], 60000.0)
        self.assertEqual(funds["available_margin"], 55000.0)

    def test_place_order(self):
        contract = Contract("51011:RELIANCE:26-Nov-2026:2800:CE", "CE", date(2026, 11, 26), 2800.0, 250)
        self.mock_breeze.place_order.return_value = {
            "Success": {"order_id": "ICI78901"}
        }
        res = self.broker.place_order("RELIANCE", contract, action="BUY", qty=250, price=105.0)
        self.assertEqual(res["order_id"], "ICI78901")
        self.mock_breeze.place_order.assert_called_once()


class LiveModeExecutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch_data = mock.patch.object(run, "DATA", Path(self.tmp.name))
        self.patch_data.start()

    def tearDown(self):
        self.patch_data.stop()
        self.tmp.cleanup()

    def test_live_mode_insufficient_margin_skips_trade(self):
        cfg = Settings(
            active_broker="indmoney",
            trading_mode="live",
            max_risk_per_trade=10000.0,
            enforce_risk_limit=False,
        )
        mock_broker = mock.MagicMock()
        # Option bars setup
        t0 = int(datetime(2026, 11, 9, 9, 15).timestamp())
        t1 = int(datetime(2026, 11, 9, 9, 20).timestamp())
        bars = [
            Bar(t0, open=100.0, high=105.0, low=95.0, close=100.0, volume=1000),
            Bar(t1, open=100.0, high=110.0, low=98.0, close=108.0, volume=2000),  # Breakout close > 105
        ]
        mock_broker.option_candles.return_value = bars

        # Margin: Required is 108 * 250 * 1 = 27,000; Available is 5,000 -> insufficient!
        mock_broker.check_margin_available.return_value = (False, 27000.0, 5000.0)

        contract = Contract("NFO_51011", "CE", date(2026, 11, 26), 2800.0, 250)
        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "2885", "close": 2800.0}]
        picks = {"RELIANCE": contract}

        with mock.patch("run.today", return_value="2026-11-09"):
            positions = run.simulate_once(cfg, mock_broker, movers, picks)

        # Trade must be skipped, no order placed
        self.assertEqual(len(positions), 0)
        mock_broker.place_order.assert_not_called()

        skipped_file = Path(self.tmp.name) / "2026-11-09" / "skipped.csv"
        self.assertTrue(skipped_file.exists())
        content = skipped_file.read_text()
        self.assertIn("insufficient F&O margin", content)

    def test_live_mode_sufficient_margin_takes_trade_and_checks_trade_list(self):
        cfg = Settings(
            active_broker="indmoney",
            trading_mode="live",
            max_risk_per_trade=10000.0,
            enforce_risk_limit=False,
        )
        mock_broker = mock.MagicMock()
        t0 = int(datetime(2026, 11, 9, 9, 15).timestamp())
        t1 = int(datetime(2026, 11, 9, 9, 20).timestamp())
        bars = [
            Bar(t0, open=100.0, high=105.0, low=95.0, close=100.0, volume=1000),
            Bar(t1, open=100.0, high=110.0, low=98.0, close=108.0, volume=2000),
        ]
        mock_broker.option_candles.return_value = bars

        # Margin: Sufficient
        mock_broker.check_margin_available.return_value = (True, 27000.0, 50000.0)
        mock_broker.place_order.return_value = {"order_id": "ORD9988", "status": "PLACED"}
        mock_broker.get_trade_list.return_value = [
            {
                "order_id": "ORD9988",
                "trade_id": "TRD123",
                "price": 108.5,
                "qty": 250,
                "action": "BUY",
                "symbol": "RELIANCE",
            }
        ]

        contract = Contract("NFO_51011", "CE", date(2026, 11, 26), 2800.0, 250)
        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "2885", "close": 2800.0}]
        picks = {"RELIANCE": contract}

        with mock.patch("run.today", return_value="2026-11-09"):
            positions = run.simulate_once(cfg, mock_broker, movers, picks)

        self.assertEqual(len(positions), 1)
        pos = positions[0]
        self.assertEqual(pos.mode, "live")
        self.assertEqual(pos.order_id, "ORD9988")
        self.assertEqual(pos.entry, 108.5)  # updated from broker trade list
        mock_broker.place_order.assert_called_once_with(
            "RELIANCE", contract, action="BUY", qty=250, price=108.0, order_type="MARKET"
        )
        mock_broker.get_trade_list.assert_called_once()

    def test_paper_mode_does_not_place_real_order(self):
        cfg = Settings(
            active_broker="indmoney",
            trading_mode="paper",
            max_risk_per_trade=10000.0,
            enforce_risk_limit=False,
        )
        mock_broker = mock.MagicMock()
        t0 = int(datetime(2026, 11, 9, 9, 15).timestamp())
        t1 = int(datetime(2026, 11, 9, 9, 20).timestamp())
        bars = [
            Bar(t0, open=100.0, high=105.0, low=95.0, close=100.0, volume=1000),
            Bar(t1, open=100.0, high=110.0, low=98.0, close=108.0, volume=2000),
        ]
        mock_broker.option_candles.return_value = bars

        contract = Contract("NFO_51011", "CE", date(2026, 11, 26), 2800.0, 250)
        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "2885", "close": 2800.0}]
        picks = {"RELIANCE": contract}

        with mock.patch("run.today", return_value="2026-11-09"):
            positions = run.simulate_once(cfg, mock_broker, movers, picks)

        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0].mode, "paper")
        mock_broker.check_margin_available.assert_not_called()
        mock_broker.place_order.assert_not_called()

    def test_live_session_tick_stop_loss_places_sell_order(self):
        cfg = Settings(active_broker="indmoney", trading_mode="live")
        mock_broker = mock.MagicMock()
        mock_broker.place_order.return_value = {"order_id": "EXIT123", "status": "PLACED"}
        mock_broker.get_trade_list.return_value = [
            {"order_id": "EXIT123", "action": "SELL", "price": 94.0, "symbol": "RELIANCE"}
        ]

        contract = Contract("NFO_51011", "CE", date(2026, 11, 26), 2800.0, 250)
        pos = Position(
            symbol="RELIANCE",
            direction="CALL",
            contract=contract,
            lots=1,
            entry_ts=1700000000,
            entry=100.0,
            initial_stop=95.0,
            stop=95.0,
            risk=5.0,
            mode="live",
            order_id="BUY123",
            last_price=100.0,
        )

        session = run.LiveTradeSession(cfg, mock_broker, [], {"RELIANCE": contract}, [pos])
        # Incoming tick hits stop loss (price 94 <= stop 95)
        with mock.patch("run.today", return_value="2026-11-09"):
            session.on_tick("NFO_51011", price=94.0, ts=1700000060)

        self.assertEqual(pos.status, "EXIT_STOP")
        self.assertEqual(pos.exit_order_id, "EXIT123")
        self.assertEqual(pos.exit_price, 94.0)
        mock_broker.place_order.assert_called_once_with(
            "RELIANCE", contract, action="SELL", qty=250, price=94.0, order_type="MARKET"
        )


class PositionStatusAndRefreshTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch_data = mock.patch.object(run, "DATA", Path(self.tmp.name))
        self.patch_data.start()
        self.contract = Contract("NFO_51011", "CE", date(2026, 11, 26), 2800.0, 250)

    def tearDown(self):
        self.patch_data.stop()
        self.tmp.cleanup()

    def test_is_script_open_in_memory(self):
        pos_open = Position("RELIANCE", "CALL", self.contract, 1, 1000, 100.0, 95.0, 95.0, 5.0, status="OPEN")
        pos_closed = Position("TCS", "CALL", self.contract, 1, 1000, 100.0, 95.0, 95.0, 5.0, status="EXIT_STOP")

        self.assertTrue(run.is_script_open("RELIANCE", self.contract, [pos_open]))
        self.assertFalse(run.is_script_open("TCS", self.contract, [pos_closed]))
        self.assertFalse(run.is_script_open("INFY", self.contract, [pos_open]))

    def test_is_script_open_in_trades_csv(self):
        day = "2026-11-09"
        trades_dir = Path(self.tmp.name) / day
        trades_dir.mkdir(parents=True, exist_ok=True)
        trades_file = trades_dir / "trades.csv"

        with mock.patch("run.today", return_value=day):
            # No file yet
            self.assertFalse(run.is_script_open("RELIANCE", self.contract))

            # Write trades.csv with OPEN position
            run.write_csv(trades_file, [{
                "symbol": "RELIANCE", "direction": "CALL", "option": "CE", "strike": 2800.0,
                "expiry": "2026-11-26", "lots": 1, "qty": 250, "capital_used": 25000.0,
                "entry_time": "09:20:00", "entry": 100.0, "initial_stop": 95.0, "stop_now": 95.0,
                "exit_time": "", "exit_or_last": 102.0, "pnl": 500.0, "r_multiple": 0.4,
                "trailing": "False", "status": "OPEN", "mode": "live", "order_id": "ORD1",
                "exit_order_id": ""
            }])
            self.assertTrue(run.is_script_open("RELIANCE", self.contract))
            self.assertFalse(run.is_script_open("INFY", self.contract))

            # Update to EXIT_STOP
            run.write_csv(trades_file, [{
                "symbol": "RELIANCE", "direction": "CALL", "option": "CE", "strike": 2800.0,
                "expiry": "2026-11-26", "lots": 1, "qty": 250, "capital_used": 25000.0,
                "entry_time": "09:20:00", "entry": 100.0, "initial_stop": 95.0, "stop_now": 95.0,
                "exit_time": "10:00:00", "exit_or_last": 95.0, "pnl": -1250.0, "r_multiple": -1.0,
                "trailing": "False", "status": "EXIT_STOP", "mode": "live", "order_id": "ORD1",
                "exit_order_id": "EXIT1"
            }])
            self.assertFalse(run.is_script_open("RELIANCE", self.contract))

    def test_is_script_open_broker_positions(self):
        mock_broker = mock.MagicMock()
        mock_broker.get_positions.return_value = [
            {"security_id": "51011", "symbol": "RELIANCE26NOV2800CE", "net_qty": 250}
        ]

        infy_contract = Contract("NFO_52000", "CE", date(2026, 11, 26), 1800.0, 400)
        with mock.patch("run.today", return_value="2026-11-09"):
            self.assertTrue(run.is_script_open("RELIANCE", self.contract, broker=mock_broker))
            self.assertFalse(run.is_script_open("INFY", infy_contract, broker=mock_broker))

            # Broker reports 0 net quantity (flat/closed)
            mock_broker.get_positions.return_value = [
                {"security_id": "51011", "symbol": "RELIANCE26NOV2800CE", "net_qty": 0}
            ]
            self.assertFalse(run.is_script_open("RELIANCE", self.contract, broker=mock_broker))

    def test_simulate_once_skips_script_already_in_open_position(self):
        cfg = Settings(active_broker="indmoney", trading_mode="live")
        mock_broker = mock.MagicMock()
        mock_broker.check_margin_available.return_value = (True, 25000.0, 50000.0)

        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "2885", "close": 2800.0}]
        picks = {"RELIANCE": self.contract}

        pos_existing = Position("RELIANCE", "CALL", self.contract, 1, 1000, 100.0, 95.0, 95.0, 5.0, status="OPEN")

        with mock.patch("run.today", return_value="2026-11-09"):
            # Provide existing open position
            positions = run.simulate_once(cfg, mock_broker, movers, picks, existing_positions=[pos_existing])

            # Must NOT place another order
            mock_broker.place_order.assert_not_called()
            mock_broker.option_candles.assert_not_called()
            # Existing position preserved
            self.assertEqual(len(positions), 1)
            self.assertEqual(positions[0], pos_existing)

    def test_is_script_traded_today_detects_open_and_closed_states(self):
        day = "2026-11-09"
        trades_dir = Path(self.tmp.name) / day
        trades_dir.mkdir(parents=True, exist_ok=True)
        trades_file = trades_dir / "trades.csv"

        pos_closed = Position("TCS", "CALL", self.contract, 1, 1000, 100.0, 95.0, 95.0, 5.0, status="EXIT_STOP")
        self.assertTrue(run.is_script_traded_today("TCS", self.contract, positions=[pos_closed]))
        self.assertFalse(run.is_script_traded_today("INFY", self.contract, positions=[pos_closed]))

        with mock.patch("run.today", return_value=day):
            run.write_csv(trades_file, [{
                "symbol": "INFY", "direction": "CALL", "option": "CE", "strike": 1800.0,
                "expiry": "2026-11-26", "lots": 1, "qty": 400, "capital_used": 16000.0,
                "entry_time": "09:20:00", "entry": 40.0, "initial_stop": 35.0, "stop_now": 35.0,
                "exit_time": "09:45:00", "exit_or_last": 35.0, "pnl": -2000.0, "r_multiple": -1.0,
                "trailing": "False", "status": "EXIT_STOP", "mode": "paper", "order_id": "",
                "exit_order_id": ""
            }])
            self.assertTrue(run.is_script_traded_today("INFY", self.contract))

        mock_broker = mock.MagicMock()
        mock_broker.get_positions.return_value = []
        mock_broker.get_order_list.return_value = [
            {"stock_code": "IDEA", "action": "BUY", "status": "REQUESTED"}
        ]
        self.assertTrue(run.is_script_traded_today("IDEA", self.contract, broker=mock_broker))
        self.assertFalse(run.is_script_traded_today("SBIN", self.contract, broker=mock_broker))

    def test_simulate_once_skips_script_already_closed_today(self):
        cfg = Settings(active_broker="indmoney", trading_mode="live")
        mock_broker = mock.MagicMock()
        mock_broker.check_margin_available.return_value = (True, 25000.0, 50000.0)

        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "2885", "close": 2800.0}]
        picks = {"RELIANCE": self.contract}

        # Previously traded and stopped out earlier today
        pos_stopped = Position("RELIANCE", "CALL", self.contract, 1, 1000, 100.0, 95.0, 95.0, 5.0, status="EXIT_STOP")

        with mock.patch("run.today", return_value="2026-11-09"):
            positions = run.simulate_once(cfg, mock_broker, movers, picks, existing_positions=[pos_stopped])

            # Must NOT re-trade or place duplicate order
            mock_broker.place_order.assert_not_called()
            mock_broker.option_candles.assert_not_called()
            self.assertEqual(len(positions), 1)
            self.assertEqual(positions[0].status, "EXIT_STOP")

    def test_10s_status_check_reports_open_position_and_syncs_broker(self):
        cfg = Settings(active_broker="indmoney", trading_mode="live")
        mock_broker = mock.MagicMock()
        mock_broker.get_order_list.return_value = [
            {"order_id": "ORD99", "status": "EXECUTED", "average_price": 105.0}
        ]
        mock_broker.get_positions.return_value = [
            {"security_id": "51011", "symbol": "RELIANCE26NOV2800CE", "net_qty": 250}
        ]

        pos = Position(
            symbol="RELIANCE", direction="CALL", contract=self.contract, lots=1,
            entry_ts=1000, entry=100.0, initial_stop=95.0, stop=95.0, risk=5.0,
            status="OPEN", mode="live", order_id="ORD99", last_price=108.0
        )
        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "2885", "close": 2800.0}]
        picks = {"RELIANCE": self.contract}

        with mock.patch("run.today", return_value="2026-11-09"):
            session = run.LiveTradeSession(cfg, mock_broker, movers, picks, [pos])
            report = session.check_status_10s()

            self.assertIn("RELIANCE", report)
            self.assertIn("ORDER_EXECUTED", report["RELIANCE"]["trade_status"])
            self.assertIn("OPEN", report["RELIANCE"]["position_status"])
            self.assertEqual(pos.entry, 105.0)  # synced from broker order avg price

    def test_10s_status_check_reports_waiting_breakout_when_no_position(self):
        cfg = Settings(active_broker="indmoney", trading_mode="paper")
        mock_broker = mock.MagicMock()
        movers = [{"symbol": "TCS", "direction": "CALL", "security_id": "11536", "close": 3500.0}]
        picks = {"TCS": self.contract}

        with mock.patch("run.today", return_value="2026-11-09"):
            session = run.LiveTradeSession(cfg, mock_broker, movers, picks, [])
            report = session.check_status_10s()

            self.assertIn("TCS", report)
            self.assertEqual(report["TCS"]["trade_status"], "WAITING_BREAKOUT")
            self.assertEqual(report["TCS"]["position_status"], "NONE")

    def test_30s_refresh_does_not_take_script_again_when_in_open_position(self):
        cfg = Settings(active_broker="indmoney", trading_mode="live")
        mock_broker = mock.MagicMock()

        pos = Position(
            symbol="RELIANCE", direction="CALL", contract=self.contract, lots=1,
            entry_ts=1000, entry=100.0, initial_stop=95.0, stop=95.0, risk=5.0,
            status="OPEN", mode="live", order_id="ORD99", last_price=108.0
        )
        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "2885", "close": 2800.0}]
        picks = {"RELIANCE": self.contract}

        with mock.patch("run.today", return_value="2026-11-09"):
            session = run.LiveTradeSession(cfg, mock_broker, movers, picks, [pos])
            new_trades = session.refresh_30s()

            # Script is in open position -> MUST NOT take that script again!
            self.assertEqual(len(new_trades), 0)
            mock_broker.place_order.assert_not_called()
            mock_broker.option_candles.assert_not_called()

    def test_30s_refresh_takes_trade_when_new_confirmation_bar_arrives(self):
        cfg = Settings(active_broker="indmoney", trading_mode="live")
        mock_broker = mock.MagicMock()
        t0 = int(datetime(2026, 11, 9, 9, 15).timestamp())
        t1 = int(datetime(2026, 11, 9, 9, 20).timestamp())
        bars = [
            Bar(t0, open=100.0, high=105.0, low=95.0, close=100.0, volume=1000),
            Bar(t1, open=100.0, high=110.0, low=98.0, close=108.0, volume=2000),  # Breakout confirmation
        ]
        mock_broker.option_candles.return_value = bars
        mock_broker.check_margin_available.return_value = (True, 27000.0, 50000.0)
        mock_broker.place_order.return_value = {"order_id": "ORD101", "status": "PLACED"}
        mock_broker.get_trade_list.return_value = [
            {"order_id": "ORD101", "trade_id": "TRD101", "price": 108.0, "qty": 250, "action": "BUY", "symbol": "RELIANCE"}
        ]

        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "2885", "close": 2800.0}]
        picks = {"RELIANCE": self.contract}

        with mock.patch("run.today", return_value="2026-11-09"):
            # Start session with NO open positions
            session = run.LiveTradeSession(cfg, mock_broker, movers, picks, [])
            self.assertEqual(len(session.positions), 0)

            # 30-second refresh runs
            new_trades = session.refresh_30s()

            self.assertEqual(len(new_trades), 1)
            self.assertEqual(len(session.positions), 1)
            pos = session.positions[0]
            self.assertEqual(pos.symbol, "RELIANCE")
            self.assertEqual(pos.status, "OPEN")
            self.assertEqual(pos.order_id, "ORD101")
            mock_broker.place_order.assert_called_once()

            # Second 30-second refresh runs: now that it is in OPEN position, MUST NOT take that script again!
            mock_broker.place_order.reset_mock()
            new_trades_second = session.refresh_30s()
            self.assertEqual(len(new_trades_second), 0)
            mock_broker.place_order.assert_not_called()
            self.assertEqual(len(session.positions), 1)

    def test_refresh_30s_with_spot_candles_confirmation(self):
        cfg = Settings(active_broker="indmoney", trading_mode="paper")
        mock_broker = mock.MagicMock()
        t0 = int(datetime(2026, 11, 9, 9, 15).timestamp())
        t1 = int(datetime(2026, 11, 9, 9, 20).timestamp())

        # Spot stock candles: 09:15 range (high=2520), 09:20 breakout close=2525
        spot_bars = [
            Bar(t0, open=2500.0, high=2520.0, low=2490.0, close=2515.0, volume=10000),
            Bar(t1, open=2515.0, high=2530.0, low=2510.0, close=2525.0, volume=20000),
        ]
        mock_broker.stock_candles.return_value = spot_bars

        # Option candles matching confirmation
        opt_bars = [
            Bar(t0, open=50.0, high=55.0, low=45.0, close=52.0, volume=1000),
            Bar(t1, open=52.0, high=65.0, low=50.0, close=62.0, volume=2000),
        ]
        mock_broker.option_candles.return_value = opt_bars

        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "2885", "close": 2515.0}]
        picks = {"RELIANCE": self.contract}

        with mock.patch("run.today", return_value="2026-11-09"):
            session = run.LiveTradeSession(cfg, mock_broker, movers, picks, [])
            new_trades = session.refresh_30s()
            self.assertEqual(len(new_trades), 1)
            pos = new_trades[0]
            self.assertEqual(pos.symbol, "RELIANCE")
            self.assertEqual(pos.entry, 62.0)
            self.assertEqual(pos.initial_stop, 45.0)

    def test_refresh_30s_skips_script_already_closed_today(self):
        cfg = Settings(active_broker="indmoney", trading_mode="paper")
        mock_broker = mock.MagicMock()
        pos_closed = Position("RELIANCE", "CALL", self.contract, 1, 1000, 100.0, 95.0, 95.0, 5.0, status="EXIT_STOP")
        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "2885", "close": 2515.0}]
        picks = {"RELIANCE": self.contract}

        with mock.patch("run.today", return_value="2026-11-09"):
            session = run.LiveTradeSession(cfg, mock_broker, movers, picks, [pos_closed])
            new_trades = session.refresh_30s()
            self.assertEqual(len(new_trades), 0)
            mock_broker.place_order.assert_not_called()
            mock_broker.option_candles.assert_not_called()

    def test_simulate_once_skips_when_after_1130_cutoff(self):
        cfg = Settings(active_broker="indmoney", trading_mode="live")
        mock_broker = mock.MagicMock()
        mock_broker.check_margin_available.return_value = (True, 25000.0, 50000.0)

        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "2885", "close": 2800.0}]
        picks = {"RELIANCE": self.contract}

        with mock.patch("run.today", return_value="2026-11-09"):
            # Provide now_time >= 11:30 AM
            positions = run.simulate_once(cfg, mock_broker, movers, picks, now_time=time(11, 35))
            mock_broker.place_order.assert_not_called()
            mock_broker.option_candles.assert_not_called()
            self.assertEqual(len(positions), 0)

    def test_refresh_30s_skips_when_after_1130_cutoff(self):
        cfg = Settings(active_broker="indmoney", trading_mode="live")
        mock_broker = mock.MagicMock()
        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "2885", "close": 2515.0}]
        picks = {"RELIANCE": self.contract}

        with mock.patch("run.today", return_value="2026-11-09"):
            session = run.LiveTradeSession(cfg, mock_broker, movers, picks, [])
            new_trades = session.refresh_30s(now_time=time(11, 35))
            self.assertEqual(len(new_trades), 0)
            mock_broker.place_order.assert_not_called()
            mock_broker.option_candles.assert_not_called()

    def test_live_activation_marks_pending_until_broker_position_is_open(self):
        cfg = Settings(
            active_broker="indmoney",
            trading_mode="live",
            max_risk_per_trade=10000.0,
            enforce_risk_limit=False,
        )
        mock_broker = mock.MagicMock()
        t0 = int(datetime(2026, 11, 9, 9, 15).timestamp())
        t1 = int(datetime(2026, 11, 9, 9, 20).timestamp())
        bars = [
            Bar(t0, open=100.0, high=105.0, low=95.0, close=100.0, volume=1000),
            Bar(t1, open=100.0, high=110.0, low=98.0, close=108.0, volume=2000),
        ]
        mock_broker.option_candles.return_value = bars
        mock_broker.check_margin_available.return_value = (True, 27000.0, 50000.0)
        mock_broker.place_order.return_value = {"order_id": "ORD555", "status": "PLACED"}
        mock_broker.get_trade_list.return_value = []
        mock_broker.get_order_list.return_value = [
            {"order_id": "ORD555", "status": "REQUESTED", "average_price": 0.0}
        ]
        # Broker has NO open position yet
        mock_broker.get_positions.return_value = []

        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "2885", "close": 2800.0}]
        picks = {"RELIANCE": self.contract}

        with mock.patch("run.today", return_value="2026-11-09"):
            positions = run.simulate_once(cfg, mock_broker, movers, picks, now_time=time(9, 25))
            self.assertEqual(len(positions), 1)
            pos = positions[0]
            self.assertEqual(pos.status, "PENDING")

            # 10s check while still pending on broker: must NOT show OPEN
            session = run.LiveTradeSession(cfg, mock_broker, movers, picks, positions)
            report1 = session.check_status_10s()
            self.assertEqual(report1["RELIANCE"]["position_status"], "PENDING")
            self.assertEqual(pos.status, "PENDING")

            # Now broker fills the order and shows an open position
            mock_broker.get_order_list.return_value = [
                {"order_id": "ORD555", "status": "EXECUTED", "average_price": 107.5}
            ]
            mock_broker.get_positions.return_value = [
                {"security_id": "51011", "symbol": "RELIANCE26NOV2800CE", "net_qty": 250, "ltp": 109.0}
            ]
            report2 = session.check_status_10s()
            self.assertEqual(pos.status, "OPEN")
            self.assertIn("OPEN (Broker Qty: 250)", report2["RELIANCE"]["position_status"])
            self.assertEqual(pos.entry, 107.5)

    def test_10s_status_check_manual_close_captures_exit_order_id_and_price(self):
        """When an active trade is manually closed on broker, capture its SELL order_id and exit price."""
        cfg = Settings(
            trading_mode="live",
            max_risk_per_trade=10000.0,
            enforce_risk_limit=False,
        )
        t0 = int(datetime(2026, 11, 9, 9, 20).timestamp())
        pos = Position(
            symbol="RELIANCE", direction="CALL", contract=self.contract, lots=1,
            entry_ts=t0, entry=105.0, initial_stop=95.0, stop=106.0, risk=10.0,
            trailing=True, status="OPEN", last_price=108.0, mode="live",
            order_id="ORD100", executed_entry=105.0,
        )
        mock_broker = mock.MagicMock()
        mock_broker.quotes.return_value = {}
        mock_broker.get_positions.return_value = [
            {"security_id": "51011", "symbol": "RELIANCE26NOV2800CE", "net_qty": 0}
        ]
        mock_broker.get_order_list.return_value = [
            {"order_id": "ORD100", "status": "EXECUTED", "action": "BUY", "symbol": "RELIANCE26NOV2800CE", "average_price": 105.0},
            {"order_id": "MAN_SELL_777", "status": "EXECUTED", "action": "SELL", "symbol": "RELIANCE26NOV2800CE", "average_price": 112.5},
        ]
        mock_broker.get_trade_list.return_value = [
            {"order_id": "ORD100", "action": "BUY", "symbol": "RELIANCE26NOV2800CE", "price": 105.0},
            {"order_id": "MAN_SELL_777", "action": "SELL", "symbol": "RELIANCE26NOV2800CE", "price": 112.5},
        ]

        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "2885", "close": 2800.0}]
        picks = {"RELIANCE": self.contract}
        session = run.LiveTradeSession(cfg, mock_broker, movers, picks, [pos])

        with mock.patch("run.today", return_value="2026-11-09"):
            report = session.check_status_10s()

        self.assertEqual(pos.status, "EXIT_EXTERNAL")
        self.assertEqual(pos.exit_order_id, "MAN_SELL_777")
        self.assertEqual(pos.exit_price, 112.5)
        self.assertEqual(pos.executed_exit, 112.5)
        self.assertIn("MAN_SELL_777", report["RELIANCE"]["position_status"])

    def test_10s_status_check_syncs_closed_trade_exit_price_from_order_id(self):
        """Already-closed trade with exit_order_id syncs exact fill price from broker trade book."""
        cfg = Settings(
            trading_mode="live",
            max_risk_per_trade=10000.0,
            enforce_risk_limit=False,
        )
        t0 = int(datetime(2026, 11, 9, 9, 20).timestamp())
        pos = Position(
            symbol="RELIANCE", direction="CALL", contract=self.contract, lots=1,
            entry_ts=t0, entry=105.0, initial_stop=95.0, stop=106.0, risk=10.0,
            trailing=True, status="EXIT_STOP", last_price=106.0, exit_price=106.0,
            exit_ts=t0 + 300, mode="live", order_id="ORD100", exit_order_id="EXIT_999",
            executed_entry=105.0,
        )
        mock_broker = mock.MagicMock()
        mock_broker.quotes.return_value = {}
        mock_broker.get_positions.return_value = []
        mock_broker.get_order_list.return_value = [
            {"order_id": "EXIT_999", "status": "EXECUTED", "action": "SELL", "symbol": "RELIANCE26NOV2800CE", "average_price": 105.8},
        ]
        mock_broker.get_trade_list.return_value = [
            {"order_id": "EXIT_999", "action": "SELL", "symbol": "RELIANCE26NOV2800CE", "price": 105.8},
        ]

        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "2885", "close": 2800.0}]
        picks = {"RELIANCE": self.contract}
        session = run.LiveTradeSession(cfg, mock_broker, movers, picks, [pos])

        with mock.patch("run.today", return_value="2026-11-09"):
            session.check_status_10s()

        self.assertEqual(pos.exit_price, 105.8)
        self.assertEqual(pos.executed_exit, 105.8)

    def test_icici_stock_code_and_strike_matching_in_broker_positions(self):
        icici_contract = Contract("1001:RELIND:26-Nov-2026:2800.0:CE", "CE", date(2026, 11, 26), 2800.0, 250)
        wrong_strike = {"stock_code": "RELIND", "strike_price": "2900", "right": "Call", "quantity": "250"}
        wrong_right = {"stock_code": "RELIND", "strike_price": "2800", "right": "Put", "quantity": "250"}
        right_pos = {"stock_code": "RELIND", "strike_price": "2800", "right": "Call", "quantity": "250", "ltp": "110.0"}

        m, qty = run._find_broker_position([wrong_strike, wrong_right, right_pos], "RELIANCE", icici_contract)
        self.assertIsNotNone(m)
        self.assertEqual(qty, 250.0)
        self.assertEqual(m["ltp"], "110.0")

    def test_live_exit_waits_for_pending_sell_order_before_closing(self):
        cfg = Settings(active_broker="icici", trading_mode="live")
        icici_contract = Contract("1001:RELIND:26-Nov-2026:2800.0:CE", "CE", date(2026, 11, 26), 2800.0, 250)
        pos = Position(
            symbol="RELIANCE", direction="CALL", contract=icici_contract, lots=1,
            entry_ts=1700000000, entry=100.0, initial_stop=95.0, stop=95.0, risk=5.0,
            status="OPEN", mode="live", order_id="BUY123", executed_entry=100.0, last_price=100.0,
        )
        mock_broker = mock.MagicMock()
        mock_broker.place_order.return_value = {"order_id": "SELL_PEND_1", "status": "PLACED"}
        mock_broker.get_order_list.return_value = [
            {"order_id": "SELL_PEND_1", "status": "Ordered", "action": "Sell", "stock_code": "RELIND"}
        ]
        mock_broker.get_trade_list.return_value = []
        mock_broker.get_positions.return_value = [
            {"stock_code": "RELIND", "strike_price": "2800", "right": "Call", "quantity": "250"}
        ]

        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "RELIND", "close": 2800.0}]
        picks = {"RELIANCE": icici_contract}
        session = run.LiveTradeSession(cfg, mock_broker, movers, picks, [pos])

        with mock.patch("run.today", return_value="2026-11-09"), mock.patch("run.time.sleep"):
            session.on_tick("1001:RELIND:26-Nov-2026:2800.0:CE", price=94.0, ts=1700000060)
            # Sell order is still Ordered on broker -> position must remain OPEN (waiting fill)
            self.assertEqual(pos.status, "OPEN")
            self.assertEqual(pos.exit_order_id, "SELL_PEND_1")

            # 10s check while still Ordered -> must NOT mark EXIT_EXTERNAL or EXIT_STOP
            report1 = session.check_status_10s()
            self.assertEqual(pos.status, "OPEN")
            self.assertIn("OPEN", report1["RELIANCE"]["position_status"])

            # Now broker executes the SELL order and flattens position
            mock_broker.get_order_list.return_value = [
                {"order_id": "BUY123", "status": "Executed", "action": "Buy", "stock_code": "RELIND", "average_price": 100.0},
                {"order_id": "SELL_PEND_1", "status": "Executed", "action": "Sell", "stock_code": "RELIND", "average_price": 93.5},
            ]
            mock_broker.get_trade_list.return_value = [
                {"order_id": "SELL_PEND_1", "action": "SELL", "price": 93.5, "symbol": "RELIND"}
            ]
            mock_broker.get_positions.return_value = []
            session.check_status_10s()
            self.assertEqual(pos.status, "EXIT_STOP")
            self.assertEqual(pos.exit_price, 93.5)

    def test_live_exit_rejected_keeps_position_open_and_clears_exit_order_id(self):
        cfg = Settings(active_broker="icici", trading_mode="live")
        icici_contract = Contract("1001:RELIND:26-Nov-2026:2800.0:CE", "CE", date(2026, 11, 26), 2800.0, 250)
        pos = Position(
            symbol="RELIANCE", direction="CALL", contract=icici_contract, lots=1,
            entry_ts=1700000000, entry=100.0, initial_stop=95.0, stop=95.0, risk=5.0,
            status="OPEN", mode="live", order_id="BUY123", executed_entry=100.0, last_price=100.0,
        )
        mock_broker = mock.MagicMock()
        mock_broker.place_order.return_value = {"order_id": "SELL_REJ_1", "status": "PLACED"}
        mock_broker.get_order_list.return_value = [
            {"order_id": "SELL_REJ_1", "status": "Rejected", "action": "Sell", "stock_code": "RELIND"}
        ]

        session = run.LiveTradeSession(cfg, mock_broker, [], {"RELIANCE": icici_contract}, [pos])
        with mock.patch("run.today", return_value="2026-11-09"), mock.patch("run.time.sleep"):
            session.on_tick("1001:RELIND:26-Nov-2026:2800.0:CE", price=94.0, ts=1700000060)

        self.assertEqual(pos.status, "OPEN")
        self.assertEqual(pos.exit_order_id, "")

    def test_10s_check_keeps_pending_when_icici_order_queued(self):
        cfg = Settings(active_broker="icici", trading_mode="live")
        icici_contract = Contract("1001:RELIND:26-Nov-2026:2800.0:CE", "CE", date(2026, 11, 26), 2800.0, 250)
        pos = Position(
            symbol="RELIANCE", direction="CALL", contract=icici_contract, lots=1,
            entry_ts=1700000000, entry=100.0, initial_stop=95.0, stop=95.0, risk=5.0,
            status="PENDING", mode="live", order_id="BUY_Q1", last_price=100.0,
        )
        mock_broker = mock.MagicMock()
        mock_broker.get_order_list.return_value = [
            {"order_id": "BUY_Q1", "status": "Queued", "action": "Buy", "stock_code": "RELIND"}
        ]
        mock_broker.get_trade_list.return_value = []
        mock_broker.get_positions.return_value = []

        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "RELIND", "close": 2800.0}]
        picks = {"RELIANCE": icici_contract}
        session = run.LiveTradeSession(cfg, mock_broker, movers, picks, [pos])
        with mock.patch("run.today", return_value="2026-11-09"):
            report = session.check_status_10s()

        self.assertEqual(pos.status, "PENDING")
        self.assertEqual(report["RELIANCE"]["position_status"], "PENDING")

    def test_10s_check_does_not_mark_exit_external_without_sell_order_or_trade(self):
        """If broker get_positions misses an open position (or lags) with NO sell order/trade,
        the position must remain OPEN and continue updating quotes/P&L.
        """
        cfg = Settings(active_broker="icici", trading_mode="live")
        icici_contract = Contract("1001:RELIND:26-Nov-2026:2800.0:CE", "CE", date(2026, 11, 26), 2800.0, 250)
        pos = Position(
            symbol="RELIANCE", direction="CALL", contract=icici_contract, lots=1,
            entry_ts=1700000000, entry=100.0, initial_stop=95.0, stop=95.0, risk=5.0,
            status="OPEN", mode="live", order_id="BUY123", executed_entry=100.0, last_price=100.0,
        )
        mock_broker = mock.MagicMock()
        mock_broker.quotes.return_value = {"1001:RELIND:26-Nov-2026:2800.0:CE": {"last_price": 103.5}}
        mock_broker.get_order_list.return_value = [
            {"order_id": "BUY123", "status": "Executed", "action": "Buy", "stock_code": "RELIND", "average_price": 100.0}
        ]
        mock_broker.get_trade_list.return_value = [
            {"order_id": "BUY123", "action": "BUY", "price": 100.0, "stock_code": "RELIND"}
        ]
        mock_broker.get_positions.return_value = []

        movers = [{"symbol": "RELIANCE", "direction": "CALL", "security_id": "RELIND", "close": 2800.0}]
        picks = {"RELIANCE": icici_contract}
        session = run.LiveTradeSession(cfg, mock_broker, movers, picks, [pos])
        with mock.patch("run.today", return_value="2026-11-09"):
            report = session.check_status_10s()

        self.assertEqual(pos.status, "OPEN")
        self.assertEqual(pos.last_price, 103.5)
        self.assertEqual(report["RELIANCE"]["position_status"], "OPEN (Broker Syncing)")

    def test_find_broker_position_skips_zero_qty_row_and_sums_active_qty(self):
        icici_contract = Contract("1001:RELIND:26-Nov-2026:2800.0:CE", "CE", date(2026, 11, 26), 2800.0, 250)
        zero_row = {"stock_code": "RELIND", "strike_price": "2800", "right": "Call", "quantity": "0"}
        active_row = {"stock_code": "RELIND", "strike_price": "2800", "right": "Call", "quantity": "250", "ltp": "112.0"}

        m, qty = run._find_broker_position([zero_row, active_row], "RELIANCE", icici_contract)
        self.assertIsNotNone(m)
        self.assertEqual(qty, 250.0)
        self.assertEqual(m["ltp"], "112.0")

    def test_icici_get_positions_returns_none_on_api_error(self):
        from broker import ICICIDirect
        client = object.__new__(ICICIDirect)
        client.breeze = mock.MagicMock()
        client.breeze.get_portfolio_positions.return_value = {"Status": 500, "Error": "Limit exceed", "Success": None}
        self.assertIsNone(client.get_positions())

        client.breeze.get_portfolio_positions.side_effect = RuntimeError("network timeout")
        self.assertIsNone(client.get_positions())

        client.breeze.get_portfolio_positions.side_effect = None
        client.breeze.get_portfolio_positions.return_value = {"Status": 200, "Error": "No Data Found", "Success": None}
        self.assertEqual(client.get_positions(), [])


if __name__ == "__main__":
    unittest.main()
