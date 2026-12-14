"""Command-line entry point.

    python run.py login             # authenticate with INDMoney (MPIN + TOTP) & cache token
    python run.py universe          # once a day (or week): list F&O stocks
    python run.py scan              # at ~09:20 IST: find setups + top movers
    python run.py trade             # after 09:20: paper-trade the movers' ATM options
    python run.py trade --watch     # same, 10s status check and 30s signal refresh until force exit
    python run.py daemon            # run ONCE; does all of the above every trading day (08:55 login)
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import logging
import os
import tempfile
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from broker import (INDMoney, ICICIDirect, build_universe, get_broker, get_stream,
                    load_master, option_contracts)
from settings import ROOT, Settings, load_settings
from strategy import (ENTRY_CUTOFF_TIME, IST, MARKET_OPEN, Bar, CandleAggregator, OpeningRange, Position, classify,
                      fmt_time, open_position, pick_atm, rank_movers, run_session)

DATA = ROOT / "data"
log = logging.getLogger("run")


class NoMarketData(Exception):
    """Raised when there is nothing usable to scan (market holiday / no feed)."""


def quotes_are_stale(quotes: dict, day: datetime) -> bool:
    """True only if quotes carry a readable trade date and none of them is today.
    Unknown or unparseable formats return False, so a format surprise can never
    make us skip a real trading day."""
    seen = []
    for q in quotes.values():
        raw = str(q.get("last_trade_time") or "").replace("T", " ").split(" ")[0]
        for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
            try:
                seen.append(datetime.strptime(raw, fmt).date())
                break
            except ValueError:
                continue
    return bool(seen) and day.date() not in seen


def today() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def write_csv(path: Path, rows: list[dict]) -> None:
    """Write via a unique temp file + atomic rename, so readers never see a half-written CSV."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as fh:
            if rows:
                writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
                writer.writeheader()
                writer.writerows(rows)
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


# --------------------------------------------------------------------- universe
def cmd_universe(cfg: Settings) -> None:
    broker_name = "ICICI Direct" if cfg.active_broker in ("icici", "icicidirect") else "INDMoney"
    rows = build_universe(load_master(cfg), cfg)
    write_csv(DATA / "universe.csv", rows)
    print(f"Universe ({broker_name}): {len(rows)} F&O stocks -> data/universe.csv")


# ------------------------------------------------------------------------- scan
def cmd_scan(cfg: Settings, use_history: bool) -> None:
    uni_file = DATA / "universe.csv"
    if not uni_file.exists():
        raise SystemExit("Run `python run.py universe` first.")
    with uni_file.open(encoding="utf-8") as fh:
        universe = list(csv.DictReader(fh))

    # Auto-heal legacy universe files containing truncated symbols (BAJAJ/NAM) or option tokens
    if any(u.get("symbol") in ("BAJAJ", "NAM") or u.get("security_id") in ("74928", "115385", "56598", "138474") for u in universe):
        print("Detected outdated universe file with legacy tokens. Re-generating data/universe.csv...")
        cmd_universe(cfg)
        with uni_file.open(encoding="utf-8") as fh:
            universe = list(csv.DictReader(fh))

    broker, day = get_broker(cfg), today()
    now = datetime.now(IST).time()
    # At opening-candle close (e.g. 09:16-09:17 for 1m, 09:20-09:21 for 5m) the opening OHLC
    # is fully formed in one quote request. Outside that window we fall back to historical candles.
    close_dt = datetime.combine(date.today(), MARKET_OPEN) + timedelta(minutes=cfg.timeframe_minutes)
    next_dt = close_dt + timedelta(minutes=1)
    live = not use_history and (now.hour, now.minute) in {
        (close_dt.hour, close_dt.minute),
        (next_dt.hour, next_dt.minute),
    }
    quotes = broker.quotes([u["security_id"] for u in universe])   # also gives prev close
    if quotes_are_stale(quotes, datetime.now(IST)):
        raise NoMarketData("quotes are not from today (market holiday?)")
    print(f"Scanning {len(universe)} stocks ({'live snapshot' if live else 'historical candles'}, {cfg.timeframe_label} TF)...")

    setups = []
    for u in universe:
        sid, q = u["security_id"], quotes.get(u["security_id"], {})
        try:
            if live and q.get("ohlc"):
                o = q["ohlc"]
                rng = OpeningRange(float(o["open"]), float(o["high"]), float(o["low"]),
                                   float(q.get("last_price") or o["close"]), float(q.get("volume", 0)))
            else:
                rng = broker.stock_opening_range(sid, day)
            direction, reason, range_pct = classify(
                rng, cfg.tolerance, cfg.close_zone, cfg.max_range_pct,
                timeframe_minutes=cfg.timeframe_minutes,
            )
            prev_close = float(q.get("ohlc", {}).get("close") or 0)
            last = float(q.get("last_price") or 0)
            change = (last - prev_close) / prev_close * 100 if prev_close and last else 0.0
            setups.append({"symbol": u["symbol"], "security_id": sid, "lot_size": u["lot_size"],
                           "direction": direction, "open": rng.open, "high": rng.high,
                           "low": rng.low, "close": rng.close, "range_pct": round(range_pct, 2),
                           "change_pct": round(change, 2), "status": reason})
        except Exception as err:                       # one bad stock must not stop the scan
            setups.append({"symbol": u["symbol"], "security_id": sid, "lot_size": u["lot_size"],
                           "direction": "", "open": "", "high": "", "low": "", "close": "",
                           "range_pct": 0, "change_pct": 0, "status": f"data unavailable: {err}"})

    if all(str(s["status"]).startswith("data unavailable") for s in setups):
        raise NoMarketData("no usable market data for any stock")
    write_csv(DATA / day / "setups.csv", setups)
    qualified = [s for s in setups if s["direction"]]
    movers = rank_movers(qualified, cfg.top_n)
    write_csv(DATA / day / "movers.csv", movers)

    print(f"Qualified setups: {len(qualified)}   Selected movers: {len(movers)}")
    for m in movers:
        print(f"  {m['direction']:<4} {m['symbol']:<12} {m['change_pct']:>+6.2f}%  range {m['range_pct']}%")


# ------------------------------------------------------------------------ trade
def load_existing_positions(day_str: str, picks: dict[str, Contract]) -> list[Position]:
    """Load existing trades for the day from trades.csv to preserve open/closed positions.
    Deduplicates rows so only the latest/authoritative position per symbol is kept."""
    trades_path = DATA / day_str / "trades.csv"
    if not trades_path.exists():
        return []
    positions = []
    seen_symbols = set()
    try:
        with trades_path.open(encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
            # Sort with OPEN first so if duplicate rows exist, OPEN takes precedence
            rows.sort(key=lambda r: 0 if r.get("status") == "OPEN" else 1)
            for r in rows:
                sym = r.get("symbol")
                if not sym or sym in seen_symbols:
                    continue
                seen_symbols.add(sym)
                contract = picks.get(sym)
                if not contract:
                    try:
                        exp_str = r.get("expiry") or today()
                        exp_date = date.fromisoformat(exp_str) if "-" in exp_str else datetime.now(IST).date()
                        contract = Contract(
                            security_id=r.get("security_id", f"NFO_{sym}"),
                            option_type=r.get("option", "CE"),
                            expiry=exp_date,
                            strike=float(r.get("strike") or 0.0),
                            lot_size=int(float(r.get("qty") or 1)),
                        )
                    except Exception:
                        continue
                try:
                    lots = int(r.get("lots") or 1)
                    entry = float(r.get("entry") or 0.0)
                    initial_stop = float(r.get("initial_stop") or 0.0)
                    stop = float(r.get("stop_now") or initial_stop)
                    last_px = float(r.get("exit_or_last") or entry)
                    risk = abs(entry - initial_stop) if abs(entry - initial_stop) > 0 else 1.0
                    status = r.get("status") or "OPEN"
                    pos = Position(
                        symbol=sym,
                        direction=r.get("direction", "CALL"),
                        contract=contract,
                        lots=lots,
                        entry_ts=int(datetime.now(IST).timestamp()),
                        entry=entry,
                        initial_stop=initial_stop,
                        stop=stop,
                        risk=risk,
                        trailing=(r.get("trailing") == "True"),
                        status=status,
                        last_price=last_px,
                        mode=r.get("mode", "paper"),
                        order_id=r.get("order_id", ""),
                        exit_order_id=r.get("exit_order_id", ""),
                    )
                    if status not in ("OPEN", "PENDING"):
                        pos.exit_price = last_px
                        pos.exit_ts = int(datetime.now(IST).timestamp())
                    positions.append(pos)
                except (ValueError, TypeError):
                    continue
    except Exception:
        pass
    return positions


def is_script_open(symbol: str, contract: Contract | None = None,
                   positions: list[Position] | None = None,
                   broker = None, day_str: str | None = None) -> bool:
    """Return True if the script is currently in an open position in:
    1. The in-memory positions list (status == 'OPEN')
    2. Today's trades.csv file (status == 'OPEN')
    3. The broker's open portfolio/derivative positions (net_qty > 0)
    """
    # 1. Check in-memory positions list
    if positions:
        for p in positions:
            if p.symbol == symbol and p.status == "OPEN":
                return True

    # 2. Check today's trades.csv file
    day_str = day_str or today()
    trades_path = DATA / day_str / "trades.csv"
    if trades_path.exists():
        try:
            with trades_path.open(encoding="utf-8") as fh:
                for row in csv.DictReader(fh):
                    if row.get("symbol") == symbol and row.get("status") == "OPEN":
                        return True
        except Exception:
            pass

    # 3. Check broker's open positions if broker is provided and has get_positions()
    if broker and hasattr(broker, "get_positions"):
        try:
            b_positions = broker.get_positions()
            if isinstance(b_positions, list):
                for bp in b_positions:
                    if not isinstance(bp, dict):
                        continue
                    sec_id = str(bp.get("security_id") or bp.get("securityId") or "")
                    sym = str(bp.get("symbol") or bp.get("trading_symbol") or bp.get("tradingSymbol") or bp.get("stock_code") or "")
                    net_qty = float(bp.get("net_qty") or bp.get("netQty") or bp.get("net_quantity") or bp.get("quantity") or bp.get("qty") or 0.0)
                    if net_qty > 0:
                        matched = False
                        if symbol and sym and (symbol in sym or sym in symbol):
                            matched = True
                        elif symbol and sec_id and symbol in sec_id:
                            matched = True
                        elif contract and sec_id and (contract.security_id in sec_id or sec_id in contract.security_id):
                            if not sym or (symbol and (symbol in sym or sym in symbol)):
                                matched = True
                        if matched:
                            return True
        except Exception:
            pass

    return False


def is_script_traded_today(symbol: str, contract: Contract | None = None,
                           positions: list[Position] | None = None,
                           broker = None, day_str: str | None = None) -> bool:
    """Return True if the script was already traded today in ANY state (OPEN or CLOSED):
    Guarantees the rule of exactly 1 trade per stock per day.
    1. In-memory positions list (any status)
    2. Today's trades.csv file (any status)
    3. The broker's open portfolio/derivative positions (net_qty > 0)
    """
    # 1. Check in-memory positions list
    if positions:
        for p in positions:
            if p.symbol == symbol:
                return True

    # 2. Check today's trades.csv file
    day_str = day_str or today()
    trades_path = DATA / day_str / "trades.csv"
    if trades_path.exists():
        try:
            with trades_path.open(encoding="utf-8") as fh:
                for row in csv.DictReader(fh):
                    if row.get("symbol") == symbol:
                        return True
        except Exception:
            pass

    # 3. Check broker's open positions
    if broker and hasattr(broker, "get_positions"):
        try:
            b_positions = broker.get_positions()
            if isinstance(b_positions, list):
                for bp in b_positions:
                    if not isinstance(bp, dict):
                        continue
                    sec_id = str(bp.get("security_id") or bp.get("securityId") or "")
                    sym = str(bp.get("symbol") or bp.get("trading_symbol") or bp.get("tradingSymbol") or bp.get("stock_code") or "")
                    net_qty = float(bp.get("net_qty") or bp.get("netQty") or bp.get("net_quantity") or bp.get("quantity") or bp.get("qty") or 0.0)
                    if net_qty > 0:
                        matched = False
                        if symbol and sym and (symbol in sym or sym in symbol):
                            matched = True
                        elif symbol and sec_id and symbol in sec_id:
                            matched = True
                        elif contract and sec_id and (contract.security_id in sec_id or sec_id in contract.security_id):
                            if not sym or (symbol and (symbol in sym or sym in symbol)):
                                matched = True
                        if matched:
                            return True
        except Exception:
            pass

    # 4. Check broker's order list for today (prevents duplicate orders across scheduler restarts / crashes)
    if broker and hasattr(broker, "get_order_list"):
        try:
            b_orders = broker.get_order_list(day_str)
            if isinstance(b_orders, list):
                for o in b_orders:
                    if not isinstance(o, dict):
                        continue
                    action = str(o.get("action") or "").upper()
                    st = str(o.get("status") or o.get("order_status") or "").upper()
                    if action == "BUY" and st not in ("REJECTED", "CANCELLED"):
                        o_sym = str(o.get("symbol") or o.get("trading_symbol") or o.get("tradingSymbol") or o.get("stock_code") or "")
                        o_sec = str(o.get("security_id") or o.get("securityId") or o.get("scrip_code") or "")
                        matched = False
                        if symbol and o_sym and (symbol in o_sym or o_sym in symbol):
                            matched = True
                        elif symbol and o_sec and symbol in o_sec:
                            matched = True
                        elif contract and o_sec and (contract.security_id in o_sec or o_sec in contract.security_id):
                            matched = True
                        if matched:
                            return True
        except Exception:
            pass

    return False


_PENDING_ORDER_STATUSES = {
    "PENDING", "OPEN", "ORDERED", "REQUESTED", "TRANSIT", "TRIGGER PENDING",
    "OPEN PENDING", "VALIDATION PENDING", "MODIFY PENDING", "MODIFY VALIDATION PENDING",
    "AFTER_MARKET_ORDER_REQ_RECEIVED", "PLACED", "QUEUED",
    "PART EXECUTED", "PARTIALLY EXECUTED", "PARTIAL", "FREEZE", "FROZEN",
}
_EXECUTED_ORDER_STATUSES = {"COMPLETE", "EXECUTED", "TRADED", "FILLED"}
_FAILED_ORDER_STATUSES = {"REJECTED", "CANCELLED", "CANCELED", "EXPIRED", "FAILED"}


def _normalize_option_right(val: str) -> str:
    v = str(val or "").strip().upper()
    if v in ("CE", "CALL"):
        return "CE"
    if v in ("PE", "PUT"):
        return "PE"
    return v


def _matches_symbol_or_contract(item: dict, sym: str, contract: Contract | None) -> bool:
    """Return True if a broker order/trade/position dict matches the given symbol or contract."""
    o_sym = str(
        item.get("symbol") or item.get("trading_symbol") or item.get("tradingSymbol")
        or item.get("stock_code") or item.get("stock_name") or ""
    ).strip()
    o_sec = str(
        item.get("security_id") or item.get("securityId") or item.get("scrip_code")
        or item.get("token") or ""
    ).strip()

    sym_match = False
    sym_u = sym.upper() if sym else ""
    o_sym_u = o_sym.upper() if o_sym else ""
    if sym_u and o_sym_u and (sym_u in o_sym_u or o_sym_u in sym_u):
        sym_match = True
    elif sym_u and o_sec and sym_u in o_sec.upper():
        sym_match = True
    elif contract and o_sec and (contract.security_id in o_sec or o_sec in contract.security_id):
        sym_match = True
    elif contract and o_sym and ":" in contract.security_id:
        parts = contract.security_id.split(":")
        c_token = parts[0].strip()
        c_stock = parts[1].strip() if len(parts) >= 2 else ""
        if c_stock and (o_sym.upper() == c_stock.upper() or c_stock.upper() in o_sym.upper()):
            sym_match = True
        elif c_token and o_sec and o_sec == c_token:
            sym_match = True

    if not sym_match:
        return False

    if contract is not None:
        item_strike = item.get("strike_price") or item.get("strikePrice") or item.get("strike")
        if item_strike not in (None, ""):
            try:
                if abs(float(item_strike) - float(contract.strike)) > 1e-6:
                    return False
            except (TypeError, ValueError):
                pass
        item_right = item.get("right") or item.get("option_type") or item.get("optionType")
        if item_right not in (None, ""):
            if _normalize_option_right(str(item_right)) != _normalize_option_right(contract.option_type):
                return False

    return True


def _find_broker_position(broker_positions, sym: str, contract: Contract | None) -> tuple[dict | None, float]:
    """Find matching position entries in broker_positions and return (best_match_dict, total_net_qty)."""
    if not isinstance(broker_positions, list):
        return None, 0.0
    first_match: dict | None = None
    active_match: dict | None = None
    total_qty = 0.0
    for bp in broker_positions:
        if not isinstance(bp, dict):
            continue
        if _matches_symbol_or_contract(bp, sym, contract):
            if first_match is None:
                first_match = bp
            raw_qty = (
                bp.get("net_qty") if bp.get("net_qty") not in (None, "") else
                bp.get("netQty") if bp.get("netQty") not in (None, "") else
                bp.get("net_quantity") if bp.get("net_quantity") not in (None, "") else
                bp.get("quantity") if bp.get("quantity") not in (None, "") else
                bp.get("open_quantity") if bp.get("open_quantity") not in (None, "") else
                bp.get("qty")
            )
            try:
                qty = float(raw_qty or 0.0)
            except (TypeError, ValueError):
                qty = 0.0
            total_qty += qty
            if qty > 0 and active_match is None:
                active_match = bp
    if first_match is None:
        return None, 0.0
    return (active_match or first_match), total_qty


def _sync_live_activation(broker, pos: Position, sym: str, contract: Contract, prefix: str = "",
                          max_wait_polls: int = 3, poll_interval: float = 1.0) -> None:
    """After placing a live BUY order, wait and check broker trades, orders, and positions.
    Only mark pos.status as 'OPEN' if the broker confirms an open position (net_qty > 0)
    or (when position book is unavailable) an executed trade/order. Otherwise keep it 'PENDING'
    (or close it if rejected/cancelled/expired).
    """
    pos.status = "PENDING"
    order_id = pos.order_id
    ord_status = ""
    matched_trade = None

    for attempt in range(max(1, max_wait_polls)):
        time.sleep(poll_interval)
        matched_trade = None
        ord_status = ""

        try:
            trades = broker.get_trade_list(today())
            if isinstance(trades, list):
                for t in trades:
                    if not isinstance(t, dict):
                        continue
                    t_oid = str(t.get("order_id") or "")
                    if order_id and t_oid == order_id:
                        matched_trade = t
                        break
                    if t.get("action", "").upper() == "BUY" and _matches_symbol_or_contract(t, sym, contract):
                        matched_trade = t
                        break
                if matched_trade:
                    exec_px = float(matched_trade.get("price") or 0.0)
                    if exec_px > 0:
                        pos.entry = exec_px
                        pos.executed_entry = exec_px
                        pos.risk = abs(pos.entry - pos.initial_stop)
                        print(f"{prefix}[LIVE TRADE CONFIRMED] {sym} filled at Rs {exec_px:.2f} "
                              f"(Trade ID: {matched_trade.get('trade_id', order_id)})")
        except Exception as e:
            print(f"{prefix}[LIVE TRADE LIST] Could not verify broker trade list for {sym}: {e}")

        try:
            orders = broker.get_order_list(today())
            if isinstance(orders, list):
                matched_order = next(
                    (o for o in orders if isinstance(o, dict) and str(o.get("order_id") or o.get("order_reference") or "") == order_id),
                    None,
                )
                if matched_order:
                    ord_status = str(matched_order.get("status") or matched_order.get("order_status") or "").upper()
                    avg_px = float(matched_order.get("average_price") or matched_order.get("price") or 0.0)
                    if avg_px > 0 and pos.executed_entry is None:
                        pos.entry = avg_px
                        pos.executed_entry = avg_px
                        pos.risk = abs(pos.entry - pos.initial_stop)
                    if ord_status in _FAILED_ORDER_STATUSES:
                        pos.close(0.0, int(time.time()), f"ORDER_{ord_status}")
                        print(f"{prefix}[LIVE ORDER {ord_status}] {sym} order {order_id} was {ord_status}.")
                        return
                    print(f"{prefix}[LIVE ORDER STATUS] Order {order_id} on broker: {ord_status} (Avg Price: Rs {pos.entry:.2f})")
        except Exception as e:
            log.debug("Order list check failed for %s: %s", sym, e)

        try:
            broker_positions = broker.get_positions()
            if isinstance(broker_positions, list):
                b_match, net_qty = _find_broker_position(broker_positions, sym, contract)
                if b_match is not None and net_qty > 0:
                    pos.status = "OPEN"
                    print(f"{prefix}[LIVE POSITION OPEN] {sym} confirmed open on broker (Qty: {int(net_qty)}, Entry: Rs {pos.entry:.2f})")
                    return
                pos.status = "PENDING"
                if attempt < max_wait_polls - 1 and (ord_status in _PENDING_ORDER_STATUSES or not ord_status):
                    continue
                print(f"{prefix}[LIVE ORDER PENDING] {sym} order {order_id} is pending (not yet an open position on broker).")
                return
        except Exception as e:
            log.debug("Broker positions check failed for %s: %s", sym, e)

        if ord_status in _EXECUTED_ORDER_STATUSES or matched_trade is not None:
            pos.status = "OPEN"
            return

        if attempt < max_wait_polls - 1 and (ord_status in _PENDING_ORDER_STATUSES or not ord_status):
            continue

    pos.status = "PENDING"
    if ord_status:
        print(f"{prefix}[LIVE ORDER PENDING] {sym} order {order_id} status is {ord_status} on broker.")


def _find_sell_order_and_trade(sym: str, contract: Contract | None,
                               broker_orders: list[dict] | None,
                               broker_trades: list[dict] | None,
                               exit_order_id: str = "") -> tuple[str, float]:
    """Find a matching SELL order ID and executed price from broker trades/orders."""
    found_oid = exit_order_id or ""
    found_px = 0.0

    # 1. Check executed trades first (most accurate fill price)
    if isinstance(broker_trades, list):
        matched_t = None
        if found_oid:
            matched_t = next(
                (t for t in broker_trades if isinstance(t, dict) and str(t.get("order_id") or "") == found_oid),
                None,
            )
        if matched_t is None:
            for t in reversed(broker_trades):
                if not isinstance(t, dict):
                    continue
                act = str(t.get("action") or t.get("txn_type") or t.get("transaction_type") or t.get("side") or "").upper()
                if act in ("SELL", "S") and _matches_symbol_or_contract(t, sym, contract):
                    matched_t = t
                    break
        if matched_t:
            t_oid = str(matched_t.get("order_id") or "").strip()
            if t_oid and not found_oid:
                found_oid = t_oid
            px = float(matched_t.get("price") or matched_t.get("trade_price") or matched_t.get("average_price") or 0.0)
            if px > 0:
                found_px = px

    # 2. Check order book if order ID or price is still missing
    if isinstance(broker_orders, list) and (not found_oid or found_px <= 0):
        matched_o = None
        if found_oid:
            matched_o = next(
                (o for o in broker_orders
                 if isinstance(o, dict) and str(o.get("order_id") or o.get("order_reference") or "") == found_oid),
                None,
            )
        if matched_o is None:
            for o in reversed(broker_orders):
                if not isinstance(o, dict):
                    continue
                act = str(o.get("action") or o.get("txn_type") or o.get("transaction_type") or o.get("side") or "").upper()
                st = str(o.get("status") or o.get("order_status") or "").upper()
                if act in ("SELL", "S") and st not in ("REJECTED", "CANCELLED") and _matches_symbol_or_contract(o, sym, contract):
                    matched_o = o
                    break
        if matched_o:
            o_oid = str(matched_o.get("order_id") or matched_o.get("order_reference") or "").strip()
            if o_oid and not found_oid:
                found_oid = o_oid
            if found_px <= 0:
                avg_px = float(matched_o.get("average_price") or matched_o.get("price") or 0.0)
                if avg_px > 0:
                    found_px = avg_px

    return found_oid, found_px


def _sync_live_exit(broker, pos: Position,
                    broker_trades: list[dict] | None = None,
                    broker_orders: list[dict] | None = None) -> bool:
    """Sync exit_order_id and actual executed exit price from broker trades/orders."""
    if not broker:
        return False
    changed = False
    if broker_trades is None and hasattr(broker, "get_trade_list"):
        try:
            broker_trades = broker.get_trade_list(today())
        except Exception:
            broker_trades = []
    if broker_orders is None and hasattr(broker, "get_order_list"):
        try:
            broker_orders = broker.get_order_list(today())
        except Exception:
            broker_orders = []

    found_oid, found_px = _find_sell_order_and_trade(
        pos.symbol, pos.contract, broker_orders, broker_trades, exit_order_id=pos.exit_order_id
    )
    if found_oid and not pos.exit_order_id:
        pos.exit_order_id = found_oid
        changed = True
    if found_px > 0 and (pos.executed_exit is None or pos.exit_price != found_px):
        pos.exit_price = found_px
        pos.executed_exit = found_px
        changed = True
    return changed


def simulate_once(cfg: Settings, broker, movers: list[dict], picks: dict,
                  existing_positions: list[Position] | None = None,
                  now_time: time | None = None) -> list[Position]:
    positions = list(existing_positions) if existing_positions is not None else []

    # If no existing_positions was explicitly passed, load existing today's positions from trades.csv
    if existing_positions is None:
        for p in load_existing_positions(today(), picks):
            if not any(ep.symbol == p.symbol for ep in positions):
                positions.append(p)

    # Deduplicate positions list by symbol
    deduped = []
    seen = set()
    for p in positions:
        if p.symbol not in seen:
            seen.add(p.symbol)
            deduped.append(p)
    positions = deduped
    traded_symbols = {p.symbol for p in positions}

    later, skipped = {}, []
    is_live = (getattr(cfg, "trading_mode", "paper") == "live")

    for m in movers:
        sym = m["symbol"]
        contract = picks[sym]

        # Check if the script was already traded today (1 trade per stock per day rule)
        if sym in traded_symbols or is_script_traded_today(sym, contract, positions, broker if is_live else None):
            print(f"[TRADE EXISTS TODAY] Script {sym} was already traded today (1 trade per stock per day rule). Skipping duplicate entry.")
            skipped.append((sym, "already traded today"))
            continue

        # Enforce 11:30 AM cutoff: no new trades can be initiated at or after 11:30 AM
        if now_time is not None and now_time >= ENTRY_CUTOFF_TIME:
            print(f"[TRADE CUTOFF] Current time ({now_time.strftime('%H:%M:%S')}) is at/after 11:30 AM cutoff. Skipping new trade for {sym}.")
            skipped.append((sym, "after 11:30 AM trade cutoff"))
            continue

        bars = broker.option_candles(contract.security_id, today())
        stock_sid = m.get("security_id", sym)
        spot_bars = None
        if hasattr(broker, "stock_candles"):
            try:
                res = broker.stock_candles(stock_sid, today())
                if isinstance(res, list) and res and all(isinstance(b, Bar) for b in res):
                    spot_bars = res
            except Exception as e:
                print(f"[SPOT CANDLES ERROR] Could not fetch spot candles for {sym}: {e}")

        pos, rest, why = open_position(sym, m["direction"], contract, bars,
                                       cfg.max_risk_per_trade, cfg.enforce_risk_limit,
                                       spot_bars=spot_bars,
                                       timeframe_minutes=cfg.timeframe_minutes)
        if pos is None:
            skipped.append((sym, why))
            continue

        if is_live:
            pos.mode = "live"
            # Check available margin for that particular script in F&O wallet
            has_margin, req_margin, avail_margin = broker.check_margin_available(contract, pos.entry, pos.lots)
            if not has_margin:
                msg = f"insufficient F&O margin (required: Rs {req_margin:,.2f}, available: Rs {avail_margin:,.2f})"
                print(f"[MARGIN NOT AVAILABLE] {sym} {contract.option_type} {contract.strike}: "
                      f"Required Margin = Rs {req_margin:,.2f}, Available F&O Margin = Rs {avail_margin:,.2f}. "
                      f"Trade not taken.")
                skipped.append((sym, msg))
                continue

            print(f"[MARGIN AVAILABLE] {sym} {contract.option_type} {contract.strike}: "
                  f"Required Margin = Rs {req_margin:,.2f}, Available F&O Margin = Rs {avail_margin:,.2f}. "
                  f"Taking live trade...")
            try:
                order_res = broker.place_order(sym, contract, action="BUY", qty=pos.qty,
                                               price=pos.entry, order_type="MARKET")
                order_id = str(order_res.get("order_id") or "").strip()
                error_msg = str(order_res.get("error") or order_res.get("status") or "")

                if not order_id or order_id == "None":
                    raw_err = order_res.get("raw")
                    err_detail = error_msg if error_msg and error_msg != "FAILED" else f"Broker response: {raw_err}"
                    print(f"\n[LIVE ORDER FAILED] {pos.symbol} BUY {pos.qty} {contract.option_type} {contract.strike} failed!")
                    print(f"    Broker Error: {err_detail}")
                    skipped.append((sym, f"order rejected by broker: {err_detail}"))
                    continue

                pos.order_id = order_id
                print(f"[LIVE ORDER PLACED] {pos.symbol} BUY {pos.qty} {contract.option_type} {contract.strike} (Order ID: {order_id})")

                # After taking trade, check broker trade list, order book, and open positions
                _sync_live_activation(broker, pos, sym, contract)
                if pos.status.startswith("ORDER_"):
                    skipped.append((sym, f"order {pos.status.lower()}"))
                    continue
            except Exception as e:
                err_msg = f"Order placement failed: {e}"
                print(f"[LIVE ORDER ERROR] {sym}: {err_msg}")
                skipped.append((sym, err_msg))
                continue
        else:
            pos.mode = "paper"

        positions.append(pos)
        traded_symbols.add(pos.symbol)
        later[pos.symbol] = rest

        # Immediate persistence of trades.csv so any downstream error or interruption
        # never causes a placed order to be forgotten and duplicated!
        try:
            write_csv(DATA / today() / "trades.csv", [trade_row(p) for p in positions])
        except Exception as persist_err:
            log.warning("Could not persist trades.csv immediately: %s", persist_err)

    note = ""
    try:
        note = run_session(positions, later, cfg.max_daily_loss, cfg.force_exit)
    except Exception as e:
        log.warning("run_session encountered error: %s", e)
        note = f"session replay partial ({e})"
    finally:
        # Deduplicate positions by symbol before final write to trades.csv
        deduped = []
        seen = set()
        for p in positions:
            if p.symbol not in seen:
                seen.add(p.symbol)
                deduped.append(p)
        positions = deduped

        write_csv(DATA / today() / "trades.csv", [trade_row(p) for p in positions])
        write_csv(DATA / today() / "skipped.csv", [{"symbol": s, "reason": w} for s, w in skipped])

    print_report(positions, skipped, note, mode=cfg.trading_mode)
    return positions


def trade_row(p: Position) -> dict:
    capital_used = round(p.entry * p.qty, 2)   # premium paid = entry price × qty
    ltp = round(p.price_now, 2)
    entry = round(p.entry, 2)
    diff = round(ltp - entry, 2)
    diff_pct = round((diff / entry * 100) if entry else 0.0, 2)
    trail_sl = round(p.stop, 2)
    return {"symbol": p.symbol, "direction": p.direction, "option": p.contract.option_type,
            "strike": p.contract.strike, "expiry": p.contract.expiry.isoformat(),
            "lots": p.lots, "qty": p.qty, "capital_used": capital_used,
            "entry_time": fmt_time(p.entry_ts),
            "entry": entry, "initial_stop": round(p.initial_stop, 2),
            "stop_now": trail_sl, "trail_sl": trail_sl,
            "exit_time": fmt_time(p.exit_ts),
            "exit_or_last": ltp, "ltp": ltp,
            "price_change": diff, "price_change_pct": diff_pct,
            "pnl": round(p.pnl, 2),
            "r_multiple": round(p.r_multiple, 2), "trailing": p.trailing, "status": p.status,
            "mode": getattr(p, "mode", "paper"),
            "order_id": getattr(p, "order_id", ""),
            "exit_order_id": getattr(p, "exit_order_id", "")}


def print_report(positions: list[Position], skipped: list, note: str, mode: str = "paper") -> None:
    print(f"\n{'SYMBOL':<12}{'DIR':<5}{'STRIKE':>9}{'LOTS':>5}{'ENTRY':>9}{'STOP':>9}"
          f"{'NOW/EXIT':>10}{'P&L':>10}{'R':>7}  {'MODE':<6} STATUS")
    for p in positions:
        pmode = getattr(p, "mode", mode).upper()
        print(f"{p.symbol:<12}{p.direction:<5}{p.contract.strike:>9.1f}{p.lots:>5}{p.entry:>9.2f}"
              f"{p.stop:>9.2f}{p.price_now:>10.2f}{p.pnl:>10.0f}{p.r_multiple:>7.2f}  {pmode:<6} {p.status}")
    total = sum(p.pnl for p in positions)
    wins = sum(p.pnl > 0 for p in positions)
    print(f"\nTrades: {len(positions)}   Wins: {wins}   Net P&L: Rs {total:,.0f}"
          f"   Open: {sum(p.status == 'OPEN' for p in positions)}")
    for symbol, why in skipped:
        print(f"  skipped {symbol}: {why}")
    if note:
        print(f"  note: {note}")
    if mode == "live" or any(getattr(p, "mode", "") == "live" for p in positions):
        print("LIVE TRADING - Real broker orders were submitted.")
    else:
        print("PAPER ONLY - no order was sent.")


def load_movers() -> list[dict]:
    """Today's selected movers, or [] if the scan has not run / found none."""
    path = DATA / today() / "movers.csv"
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as fh:
        return [{**r, "close": float(r["close"])} for r in csv.DictReader(fh)]


class LiveTradeSession:
    """Manages real-time WebSocket watching, tick-by-tick stops, 10s trade & position status checking,
    30s candidate signal refreshes, candle aggregation, and live P&L updates.
    """

    def __init__(self, cfg: Settings, broker, movers: list[dict], picks: dict,
                 initial_positions: list[Position]):
        self.cfg = cfg
        self.broker = broker
        self.movers = movers
        self.picks = picks
        # Deduplicate initial_positions by symbol
        deduped = []
        seen = set()
        for p in initial_positions:
            if p.symbol not in seen:
                seen.add(p.symbol)
                deduped.append(p)
        self.positions = deduped
        self.aggregator = CandleAggregator(interval_seconds=cfg.timeframe_seconds)
        self.lock = threading.RLock()
        self.last_csv_write = 0.0
        self.last_tick_time = time.time()
        self.last_10s_check = 0.0
        self.last_30s_refresh = 0.0
        self.stream = None
        self.skipped: list[tuple[str, str]] = []

        # Map security_id variants to symbol
        self.sec_id_to_symbol: dict[str, str] = {}
        for sym, c in picks.items():
            sid = c.security_id
            self.sec_id_to_symbol[sid] = sym
            self.sec_id_to_symbol[sid.replace(":", "_")] = sym
            self.sec_id_to_symbol[sid.replace("_", ":")] = sym
            if ":" in sid:
                tok = sid.split(":")[0]
                self.sec_id_to_symbol[tok] = sym
                self.sec_id_to_symbol[f"4.1!{tok}"] = sym
                self.sec_id_to_symbol[f"4.2!{tok}"] = sym
                self.sec_id_to_symbol[sid.split(":")[-1]] = sym
            if "_" in sid:
                self.sec_id_to_symbol[sid.split("_")[-1]] = sym

    def _get_position(self, symbol: str) -> Position | None:
        for p in self.positions:
            if p.symbol == symbol:
                return p
        return None

    def _persist(self) -> None:
        with self.lock:
            # Deduplicate positions by symbol before writing
            seen = set()
            deduped = []
            for p in self.positions:
                if p.symbol not in seen:
                    seen.add(p.symbol)
                    deduped.append(p)
            self.positions = deduped
            write_csv(DATA / today() / "trades.csv", [trade_row(p) for p in self.positions])

    def _has_pending_broker_order(self, broker_orders: list[dict], sym: str,
                                  contract: Contract | None, order_id: str = "") -> tuple[bool, str]:
        """Return (True, status) if broker_orders has a pending order for this symbol/contract/order_id."""
        if not isinstance(broker_orders, list):
            return False, ""
        for o in broker_orders:
            if not isinstance(o, dict):
                continue
            oid = str(o.get("order_id") or o.get("order_reference") or "").strip()
            st = str(o.get("status") or o.get("order_status") or "").upper()
            if st in _PENDING_ORDER_STATUSES:
                if (order_id and oid == order_id) or _matches_symbol_or_contract(o, sym, contract):
                    return True, st
        return False, ""

    def _confirm_exit_on_broker(self, pos: Position, price: float, ts: int,
                                target_status: str, label: str = "LIVE EXIT",
                                max_wait_polls: int = 3, poll_interval: float = 0.5) -> bool:
        """Wait and check broker order/trade/position status before closing pos locally.
        Returns True if exit is confirmed executed/closed on broker, False if still pending or failed.
        """
        exit_oid = pos.exit_order_id
        for attempt in range(max(1, max_wait_polls)):
            time.sleep(poll_interval)
            exit_st = ""
            matched_trade = None

            if hasattr(self.broker, "get_order_list"):
                try:
                    orders = self.broker.get_order_list(today()) or []
                    if isinstance(orders, list):
                        matched_o = next(
                            (o for o in orders if isinstance(o, dict) and str(o.get("order_id") or o.get("order_reference") or "") == exit_oid),
                            None,
                        )
                        if matched_o:
                            exit_st = str(matched_o.get("status") or matched_o.get("order_status") or "").upper()
                            if exit_st in _FAILED_ORDER_STATUSES:
                                print(f"\n[{label} {exit_st}] {pos.symbol} exit order {exit_oid} was {exit_st}. Keeping position OPEN.")
                                pos.exit_order_id = ""
                                if hasattr(pos, "_pending_exit_status"):
                                    delattr(pos, "_pending_exit_status")
                                return False
                except Exception as e:
                    log.debug("Exit order list check failed for %s: %s", pos.symbol, e)

            if hasattr(self.broker, "get_trade_list"):
                try:
                    trades = self.broker.get_trade_list(today()) or []
                    if isinstance(trades, list):
                        matched_trade = next(
                            (t for t in trades if isinstance(t, dict) and str(t.get("order_id") or "") == exit_oid),
                            None,
                        )
                except Exception as e:
                    log.debug("Exit trade list check failed for %s: %s", pos.symbol, e)

            positions_fetched = False
            net_qty = 0.0
            if hasattr(self.broker, "get_positions"):
                try:
                    raw_pos = self.broker.get_positions()
                    if isinstance(raw_pos, list):
                        positions_fetched = True
                        _, net_qty = _find_broker_position(raw_pos, pos.symbol, pos.contract)
                except Exception as e:
                    log.debug("Exit positions check failed for %s: %s", pos.symbol, e)

            if exit_st in _PENDING_ORDER_STATUSES and (not positions_fetched or net_qty > 0) and matched_trade is None:
                if attempt < max_wait_polls - 1:
                    continue
                print(f"\n[{label} PENDING] {pos.symbol} exit order {exit_oid} is still {exit_st} on broker. Waiting for fill.")
                return False

            if (positions_fetched and net_qty <= 0) or exit_st in _EXECUTED_ORDER_STATUSES or matched_trade is not None:
                _sync_live_exit(self.broker, pos)
                exit_px = pos.executed_exit if pos.executed_exit and pos.executed_exit > 0 else price
                pos.close(exit_px, ts, target_status)
                if hasattr(pos, "_pending_exit_status"):
                    delattr(pos, "_pending_exit_status")
                print(f"\n[{label}] {pos.symbol} closed on broker "
                      f"(Order ID: {pos.exit_order_id}, Exit: Rs {pos.price_now:.2f})")
                return True

            if attempt < max_wait_polls - 1:
                continue

        # Fallback if broker APIs didn't return conclusive list data
        _sync_live_exit(self.broker, pos)
        exit_px = pos.executed_exit if pos.executed_exit and pos.executed_exit > 0 else price
        pos.close(exit_px, ts, target_status)
        if hasattr(pos, "_pending_exit_status"):
            delattr(pos, "_pending_exit_status")
        print(f"\n[{label}] {pos.symbol} closed on broker "
              f"(Order ID: {pos.exit_order_id}, Exit: Rs {pos.price_now:.2f})")
        return True

    def _execute_live_exit(self, pos: Position, price: float, ts: int | None = None,
                           target_status: str = "EXIT_STOP", label: str = "LIVE EXIT") -> None:
        """Place a live SELL order on the broker, wait/verify broker status, and only then close pos."""
        if getattr(pos, "mode", "paper") != "live" or pos.exit_order_id:
            return
        exit_ts = ts if ts is not None else int(time.time())
        try:
            exit_res = self.broker.place_order(pos.symbol, pos.contract, action="SELL",
                                               qty=pos.qty, price=price, order_type="MARKET")
            exit_oid = str(exit_res.get("order_id") or "").strip()
            if not exit_oid or exit_oid == "None":
                print(f"\n[{label} ERROR] Broker square-off failed: {exit_res.get('error') or exit_res.get('raw')}")
                return
            pos.exit_order_id = exit_oid
            pos._pending_exit_status = target_status
            self._confirm_exit_on_broker(pos, price, exit_ts, target_status, label=label)
        except Exception as e:
            print(f"\n[{label} ERROR] Failed to close {pos.symbol} on broker: {e}")

    def on_tick(self, sec_id: str, price: float, ts: int) -> None:
        with self.lock:
            self.last_tick_time = time.time()
            sym = self.sec_id_to_symbol.get(sec_id)
            if not sym:
                clean = sec_id.replace("NFO:", "").replace("NSE:", "").replace("NFO_", "").replace("NSE_", "")
                sym = self.sec_id_to_symbol.get(clean)
            if not sym and len(self.picks) == 1:
                sym = list(self.picks.keys())[0]
            if not sym:
                return

            pos = self._get_position(sym)
            is_live_pos = pos is not None and getattr(pos, "mode", "paper") == "live"
            if pos and pos.status == "OPEN" and not pos.exit_order_id:
                prev_stop = pos.stop
                prev_trailing = pos.trailing
                if is_live_pos:
                    pos.last_price = price
                    if price <= pos.stop:
                        self._execute_live_exit(pos, price, ts=ts, target_status="EXIT_STOP", label="LIVE STOP HIT")
                        self._persist()
                    else:
                        if not prev_trailing and price >= pos.entry + 1.0:
                            pos.trailing = True
                            pos.stop = max(pos.stop, pos.entry + 1.0)
                            print(f"\n[TRAILING SL ACTIVATED] {pos.symbol} LTP Rs {price:.2f} >= entry + 1.0 -> TSL active (Stop: Rs {pos.stop:.2f})")
                            self._persist()
                else:
                    # Instant tick-level stop-loss check (paper mode)
                    closed = pos.on_tick(price, ts)
                    if closed:
                        print(f"\n[WS STOP] {pos.symbol} stop loss hit at {price:.2f} (Stop: {pos.stop:.2f})")
                        self._persist()
                    else:
                        if not prev_trailing and pos.trailing:
                            print(f"\n[TRAILING SL ACTIVATED] {pos.symbol} LTP Rs {price:.2f} >= entry + 1.0 -> TSL active (Stop: Rs {pos.stop:.2f})")
                            self._persist()
                        elif pos.trailing and pos.stop != prev_stop:
                            print(f"\n[TRAILING SL] {pos.symbol} trailing stop ratcheted to Rs {pos.stop:.2f}")
                            self._persist()

            # Aggregate tick into 5-minute candle
            completed_bar = self.aggregator.add_tick(sym, price, ts)
            if completed_bar:
                if pos and pos.status == "OPEN" and not pos.exit_order_id:
                    prev_stop = pos.stop
                    if is_live_pos:
                        pos.last_price = completed_bar.close
                        if completed_bar.low <= pos.stop:
                            self._execute_live_exit(pos, pos.stop, ts=completed_bar.ts, target_status="EXIT_STOP", label="LIVE BAR STOP")
                        elif not pos.trailing and completed_bar.close >= pos.entry + 1.0:
                            pos.trailing = True
                            pos.stop = max(pos.stop, pos.entry + 1.0)
                            print(f"\n[TRAILING SL ACTIVATED] {pos.symbol} close Rs {completed_bar.close:.2f} >= entry + 1.0 -> TSL active (Stop: Rs {pos.stop:.2f})")
                        elif pos.trailing and (completed_bar.low - 1.0) > pos.stop:
                            pos.stop = completed_bar.low - 1.0
                            print(f"\n[TRAILING SL] {pos.symbol} trailing stop ratcheted to Rs {pos.stop:.2f}")
                    else:
                        pos.on_bar(completed_bar)
                        if pos.status == "OPEN" and pos.trailing and pos.stop != prev_stop:
                            print(f"\n[TRAILING SL] {pos.symbol} trailing stop ratcheted to Rs {pos.stop:.2f}")
                    self._persist()
            else:
                # In-progress candle: if trailing is active and candle low advances, ratchet stop
                if pos and pos.status == "OPEN" and not pos.exit_order_id and pos.trailing:
                    curr_bar = self.aggregator.get_bar(sym)
                    if curr_bar and (curr_bar.low - 1.0) > pos.stop:
                        pos.stop = round(curr_bar.low - 1.0, 2)
                        print(f"\n[TRAILING SL] {pos.symbol} trailing stop ratcheted to Rs {pos.stop:.2f}")
                        self._persist()

            # Shared daily loss limit check
            if sum(p.pnl for p in self.positions) <= -self.cfg.max_daily_loss:
                for p in self.positions:
                    if p.status == "OPEN" and not p.exit_order_id:
                        if getattr(p, "mode", "paper") == "live":
                            self._execute_live_exit(p, p.last_price, ts=ts, target_status="EXIT_DAILY_LOSS", label="DAILY LOSS EXIT")
                        else:
                            p.close(p.last_price, ts, "EXIT_DAILY_LOSS")
                self._persist()

            # Periodically write trades.csv to reflect live tick P&L and trailing stops
            now = time.time()
            has_open_pos = any(p.status == "OPEN" for p in self.positions)
            persist_interval = 1.0 if has_open_pos else 5.0
            if now - self.last_csv_write > persist_interval:
                self._persist()
                self.last_csv_write = now

    def check_status_10s(self) -> dict[str, dict]:
        """Check trade status or open position status for each selected script every 10 seconds.
        Queries broker orders/trades/positions (in live mode or when available),
        updates local position state, and logs real-time status.
        """
        now_ts = int(time.time())
        status_report = {}
        is_live = (getattr(self.cfg, "trading_mode", "paper") == "live")

        broker_orders = []
        broker_trades = []
        broker_positions = []
        positions_fetched = False
        if is_live and self.broker:
            try:
                broker_orders = self.broker.get_order_list(today()) or []
            except Exception as e:
                log.debug("10s check: error fetching order list: %s", e)
            try:
                broker_trades = self.broker.get_trade_list(today()) or []
            except Exception as e:
                log.debug("10s check: error fetching trade list: %s", e)
            try:
                raw_positions = self.broker.get_positions()
                if isinstance(raw_positions, list):
                    broker_positions = raw_positions
                    positions_fetched = True
            except Exception as e:
                log.debug("10s check: error fetching positions: %s", e)

        time_str = datetime.now(IST).strftime("%H:%M:%S")
        print(f"\n[10s STATUS CHECK] Checking trade & open position status ({time_str}):")

        # Refresh latest broker quotes so LTP and trailing stop are up to date
        self._poll_quotes()

        status_changed = False
        with self.lock:
            for m in self.movers:
                sym = m["symbol"]
                contract = self.picks.get(sym)
                pos = self._get_position(sym)

                trade_status = "NO_ORDER"
                position_status = "NO_POSITION"

                if pos:
                    trade_status = f"ORDER_PLACED ({pos.order_id})" if pos.order_id else "PAPER_ACTIVE"
                    position_status = pos.status
                    ord_st = ""

                    # Sync live orders if live mode
                    if is_live and pos.order_id:
                        matched_order = next(
                            (o for o in broker_orders if isinstance(o, dict) and str(o.get("order_id") or o.get("order_reference") or "") == pos.order_id),
                            None,
                        )
                        if matched_order:
                            ord_st = str(matched_order.get("status") or matched_order.get("order_status") or "").upper()
                            trade_status = f"ORDER_{ord_st} ({pos.order_id})"
                            avg_px = float(matched_order.get("average_price") or matched_order.get("price") or 0.0)
                            if avg_px > 0 and pos.executed_entry is None:
                                pos.executed_entry = avg_px
                                pos.entry = avg_px
                                pos.risk = abs(pos.entry - pos.initial_stop)
                                status_changed = True

                            if ord_st in _FAILED_ORDER_STATUSES and pos.status in ("OPEN", "PENDING"):
                                pos.close(0.0, now_ts, f"ORDER_{ord_st}")
                                position_status = pos.status
                                status_changed = True

                        if pos.exit_order_id:
                            matched_exit = next(
                                (o for o in broker_orders if isinstance(o, dict) and str(o.get("order_id") or o.get("order_reference") or "") == pos.exit_order_id),
                                None,
                            )
                            if matched_exit:
                                exit_st = str(matched_exit.get("status") or matched_exit.get("order_status") or "").upper()
                                trade_status += f" | EXIT_{exit_st} ({pos.exit_order_id})"
                                if exit_st in _FAILED_ORDER_STATUSES and pos.status == "OPEN":
                                    pos.exit_order_id = ""
                                    if hasattr(pos, "_pending_exit_status"):
                                        delattr(pos, "_pending_exit_status")
                                    status_changed = True
                                elif exit_st in _EXECUTED_ORDER_STATUSES and pos.status == "OPEN":
                                    _sync_live_exit(self.broker, pos, broker_trades=broker_trades, broker_orders=broker_orders)
                                    exit_px = pos.executed_exit if pos.executed_exit and pos.executed_exit > 0 else pos.last_price
                                    target_st = getattr(pos, "_pending_exit_status", "") or "EXIT_STOP"
                                    pos.close(exit_px, now_ts, target_st)
                                    if hasattr(pos, "_pending_exit_status"):
                                        delattr(pos, "_pending_exit_status")
                                    status_changed = True

                    # For already-closed live trades, sync exit_order_id and executed exit price from broker
                    if is_live and pos.status not in ("OPEN", "PENDING") and not pos.status.startswith("ORDER_"):
                        if _sync_live_exit(self.broker, pos, broker_trades=broker_trades, broker_orders=broker_orders):
                            status_changed = True

                    # Check broker open derivative positions
                    if is_live and positions_fetched and contract and pos.status in ("OPEN", "PENDING"):
                        b_match, net_qty = _find_broker_position(broker_positions, sym, contract)

                        if b_match and net_qty > 0:
                            if pos.status == "PENDING":
                                pos.status = "OPEN"
                                status_changed = True
                                # Sync fill price from broker trades if available
                                if pos.executed_entry is None and isinstance(broker_trades, list):
                                    matched_t = next(
                                        (t for t in broker_trades if isinstance(t, dict) and str(t.get("order_id") or "") == pos.order_id),
                                        None,
                                    )
                                    if matched_t and float(matched_t.get("price") or 0.0) > 0:
                                        exec_px = float(matched_t["price"])
                                        pos.entry = exec_px
                                        pos.executed_entry = exec_px
                                        pos.risk = abs(pos.entry - pos.initial_stop)
                                print(f"  [LIVE POSITION OPENED] {sym} confirmed open on broker (Qty: {int(net_qty)}, Entry: Rs {pos.entry:.2f})")
                            position_status = f"OPEN (Broker Qty: {int(net_qty)})"
                            bp_px = float(b_match.get("ltp") or b_match.get("last_price") or b_match.get("current_price") or b_match.get("market_price") or 0.0)
                            if bp_px > 0 and pos.status == "OPEN" and not pos.exit_order_id:
                                pos.last_price = bp_px
                                if bp_px <= pos.stop:
                                    self._execute_live_exit(pos, bp_px, ts=now_ts, target_status="EXIT_STOP", label="LIVE STOP HIT")
                                    status_changed = True
                                elif not pos.trailing and bp_px >= pos.entry + 1.0:
                                    pos.trailing = True
                                    pos.stop = max(pos.stop, pos.entry + 1.0)
                                    status_changed = True
                        else:
                            # Either net_qty == 0 or not present in broker open positions
                            has_pending_ord, pending_st = self._has_pending_broker_order(
                                broker_orders, sym, contract, order_id=pos.exit_order_id or pos.order_id
                            )
                            if pos.exit_order_id:
                                if has_pending_ord:
                                    position_status = f"EXIT_PENDING ({pending_st})"
                                else:
                                    _sync_live_exit(self.broker, pos, broker_trades=broker_trades, broker_orders=broker_orders)
                                    exit_px = pos.executed_exit if pos.executed_exit and pos.executed_exit > 0 else pos.last_price
                                    target_st = getattr(pos, "_pending_exit_status", "") or "EXIT_EXTERNAL"
                                    pos.close(exit_px, now_ts, target_st)
                                    if hasattr(pos, "_pending_exit_status"):
                                        delattr(pos, "_pending_exit_status")
                                    position_status = f"CLOSED_ON_BROKER ({pos.exit_order_id})"
                                    status_changed = True
                            elif has_pending_ord or pos.status == "PENDING" or ord_st in _PENDING_ORDER_STATUSES or pos.executed_entry is None:
                                if pos.status != "PENDING":
                                    pos.status = "PENDING"
                                    status_changed = True
                                position_status = "PENDING"
                            else:
                                entry_filled = (
                                    pos.status == "OPEN"
                                    or ord_st in _EXECUTED_ORDER_STATUSES
                                    or any(isinstance(t, dict) and str(t.get("order_id") or "") == pos.order_id for t in broker_trades)
                                )
                                if entry_filled and (pos.status == "OPEN" or b_match is not None or ord_st in _EXECUTED_ORDER_STATUSES):
                                    sell_oid, sell_px = _find_sell_order_and_trade(
                                        sym, contract, broker_orders, broker_trades, exit_order_id=pos.exit_order_id
                                    )
                                    if sell_oid or sell_px > 0:
                                        if sell_oid:
                                            pos.exit_order_id = sell_oid
                                        exit_px = sell_px if sell_px > 0 else pos.last_price
                                        if sell_px > 0:
                                            pos.executed_exit = sell_px
                                        pos.close(exit_px, now_ts, "EXIT_EXTERNAL")
                                        position_status = f"CLOSED_ON_BROKER ({pos.exit_order_id})" if pos.exit_order_id else "CLOSED_ON_BROKER"
                                        status_changed = True
                                        print(f"  [LIVE EXTERNAL EXIT] {sym} closed on broker (Order ID: {pos.exit_order_id or 'N/A'}, Exit: Rs {pos.exit_price:.2f})")
                                    else:
                                        position_status = "OPEN (Broker Syncing)"

                    if pos.status == "OPEN":
                        diff = pos.last_price - pos.entry
                        diff_pct = (diff / pos.entry * 100) if pos.entry else 0.0
                        sign = "+" if diff > 0 else ""
                        tsl_st = "TSL Active" if pos.trailing else "Fixed"
                        print(f"  [10s STATUS] {sym:<10} | Trade: {trade_status:<22} | Position: {position_status:<16} | "
                              f"Entry: Rs {pos.entry:>7.2f} | LTP: Rs {pos.last_price:>7.2f} ({sign}{diff:.2f}, {sign}{diff_pct:.1f}%) | "
                              f"Trail SL: Rs {pos.stop:>7.2f} ({tsl_st}) | P&L: Rs {pos.pnl:>+8.2f}")
                    elif pos.status == "PENDING":
                        print(f"  [10s STATUS] {sym:<10} | Trade: {trade_status:<22} | Position: {position_status:<16} | "
                              f"Entry: Rs {pos.entry:>7.2f} | LTP: Rs {pos.last_price:>7.2f} | "
                              f"SL: Rs {pos.stop:>7.2f} (Waiting Broker Fill)")
                    else:
                        diff = (pos.exit_price or pos.last_price) - pos.entry
                        diff_pct = (diff / pos.entry * 100) if pos.entry else 0.0
                        sign = "+" if diff > 0 else ""
                        tsl_st = "Trailed" if pos.trailing else "Fixed"
                        print(f"  [10s STATUS] {sym:<10} | Trade: {trade_status:<22} | Position: {pos.status:<16} | "
                              f"Exit: Rs {pos.exit_price or pos.last_price:>7.2f} ({sign}{diff:.2f}, {sign}{diff_pct:.1f}%) | "
                              f"Trail SL: Rs {pos.stop:>7.2f} ({tsl_st}) | P&L: Rs {pos.pnl:>+8.2f}")
                else:
                    # Check if broker shows an open position for it even without local pos
                    _, net_qty = _find_broker_position(broker_positions, sym, contract) if (is_live and positions_fetched and contract) else (None, 0.0)
                    if net_qty > 0:
                        trade_status = "EXTERNAL"
                        position_status = "OPEN_ON_BROKER"
                        print(f"  [10s STATUS] {sym:<10} | Trade: {trade_status:<22} | Position: {position_status:<16}")
                    else:
                        trade_status = "WAITING_BREAKOUT"
                        position_status = "NONE"
                        print(f"  [10s STATUS] {sym:<10} | Trade: {trade_status:<22} | Position: {position_status:<16}")

                status_report[sym] = {
                    "trade_status": trade_status,
                    "position_status": position_status,
                    "position": pos,
                }

            self._persist()
        return status_report

    def refresh_30s(self, now_time: time | None = None) -> list[Position]:
        """30-second refresh to check candidate scripts.
        If current time is at or past 11:30 AM, no new trades will be taken.
        If the script is in open position, it will NOT take that script again.
        If not in open position, checks for confirmation breakout candle and enters if qualified.
        """
        now_time = now_time or getattr(self, "_time_override", None)
        if now_time and now_time >= ENTRY_CUTOFF_TIME:
            time_str = now_time.strftime("%H:%M:%S")
            print(f"\n[30s REFRESH] 11:30 AM trade cutoff reached ({time_str}). No new trades will be taken today.")
            return []

        time_str = (now_time or datetime.now(IST).time()).strftime("%H:%M:%S")
        print(f"\n[30s REFRESH] Checking selected scripts (30s refresh cycle at {time_str})...")
        newly_opened = []
        is_live = (getattr(self.cfg, "trading_mode", "paper") == "live")

        for m in self.movers:
            sym = m["symbol"]
            contract = self.picks.get(sym)
            if not contract:
                continue

            pos = self._get_position(sym)
            # CRITICAL: 1 trade per stock per day rule.
            # If the script was already traded today (in self.positions, trades.csv, or on broker), do NOT trade again.
            if pos is not None or is_script_traded_today(sym, contract, self.positions, self.broker if is_live else None):
                status_str = pos.status if pos else "TRADED_OR_OPEN"
                print(f"  [30s REFRESH] Script {sym} was already traded today (Status: {status_str}) -> will not take that script again.")
                continue

            # Script is not in open position and has not entered yet: check if breakout confirmation occurred
            try:
                stock_sid = m.get("security_id", sym)
                spot_bars = None
                if hasattr(self.broker, "stock_candles"):
                    try:
                        res = self.broker.stock_candles(stock_sid, today())
                        if isinstance(res, list) and res and all(isinstance(b, Bar) for b in res):
                            spot_bars = res
                    except Exception as e:
                        print(f"  [SPOT CANDLES ERROR] Could not fetch spot candles for {sym}: {e}")

                bars = self.broker.option_candles(contract.security_id, today())
                new_pos, rest, why = open_position(sym, m["direction"], contract, bars,
                                                   self.cfg.max_risk_per_trade, self.cfg.enforce_risk_limit,
                                                   spot_bars=spot_bars,
                                                   timeframe_minutes=self.cfg.timeframe_minutes)
                if new_pos is None:
                    print(f"  [30s REFRESH] Script {sym}: {why}")
                    continue

                if is_live:
                    new_pos.mode = "live"
                    has_margin, req_margin, avail_margin = self.broker.check_margin_available(
                        contract, new_pos.entry, new_pos.lots
                    )
                    if not has_margin:
                        msg = f"insufficient F&O margin (required: Rs {req_margin:,.2f}, available: Rs {avail_margin:,.2f})"
                        print(f"  [MARGIN NOT AVAILABLE] {sym} {contract.option_type} {contract.strike}: {msg}. Trade not taken.")
                        self.skipped.append((sym, msg))
                        continue

                    order_res = self.broker.place_order(sym, contract, action="BUY", qty=new_pos.qty,
                                                        price=new_pos.entry, order_type="MARKET")
                    order_id = str(order_res.get("order_id") or "").strip()
                    if not order_id or order_id == "None":
                        err = order_res.get("error") or order_res.get("raw")
                        print(f"  [LIVE ORDER FAILED] {sym} BUY {new_pos.qty} failed: {err}")
                        self.skipped.append((sym, f"order rejected: {err}"))
                        continue

                    new_pos.order_id = order_id
                    print(f"  [LIVE ORDER PLACED] {sym} BUY {new_pos.qty} {contract.option_type} {contract.strike} (Order ID: {order_id})")

                    _sync_live_activation(self.broker, new_pos, sym, contract, prefix="  ")
                    if new_pos.status.startswith("ORDER_"):
                        self.skipped.append((sym, f"order {new_pos.status.lower()}"))
                        continue
                else:
                    new_pos.mode = "paper"

                with self.lock:
                    if any(p.symbol == sym for p in self.positions):
                        print(f"  [30s REFRESH] Race condition detected: {sym} already in positions. Skipping duplicate.")
                        continue
                    self.positions.append(new_pos)
                newly_opened.append(new_pos)
                self._persist()
                print(f"  [30s REFRESH] New trade taken for {sym}: Entry Rs {new_pos.entry:.2f}, Stop Rs {new_pos.stop:.2f}")
            except Exception as e:
                print(f"  [30s REFRESH] Error evaluating {sym}: {e}")

        return newly_opened

    def _poll_quotes(self) -> None:
        """Poll latest quotes from broker to advance ticks / stops."""
        try:
            sids = [c.security_id for c in self.picks.values()]
            quotes = self.broker.quotes(sids)
            now_ts = int(time.time())
            for sid, q in quotes.items():
                lp = float(q.get("last_price") or 0.0)
                if lp > 0:
                    self.on_tick(sid, lp, now_ts)
        except Exception as e:
            log.debug("Quote poll error: %s", e)

    def _force_close_at_exit(self) -> list[Position]:
        with self.lock:
            now_ts = int(datetime.now(IST).timestamp())
            for p in self.positions:
                if p.status == "OPEN" and not p.exit_order_id:
                    if getattr(p, "mode", "paper") == "live":
                        self._execute_live_exit(p, p.last_price, ts=now_ts, target_status="EXIT_FORCED", label="FORCE EXIT")
                    else:
                        p.close(p.last_price, now_ts, "EXIT_FORCED")
            self._persist()
            print_report(self.positions, self.skipped, "force-exit time reached", mode=self.cfg.trading_mode)
        return self.positions

    def run(self) -> list[Position]:
        contracts = list(self.picks.values())
        try:
            self.stream = get_stream(self.broker, contracts, on_tick=self.on_tick)
            self.stream.start()
            print(f"\n[WS] WebSocket live stream active for {len(contracts)} contracts.")
            print("[WS] Watching positions in real-time (instant stop-loss active)...")
        except Exception as err:
            print(f"\n[WS] WebSocket streaming unavailable ({err}). Falling back to REST polling.")
            return self._fallback_polling()

        self.last_10s_check = time.time()
        self.last_30s_refresh = time.time()

        try:
            while datetime.now(IST).time() < self.cfg.force_exit:
                time.sleep(1)
                now = time.time()

                # Every 10 seconds: check trade status or open position status
                if now - self.last_10s_check >= 10.0:
                    self.last_10s_check = now
                    self.check_status_10s()

                # Every 30 seconds: refresh candidate scripts (only until 11:30 AM cutoff)
                if now - self.last_30s_refresh >= 30.0:
                    self.last_30s_refresh = now
                    if datetime.now(IST).time() < ENTRY_CUTOFF_TIME:
                        self.refresh_30s()

                # Poll quotes via REST to keep LTP & trailing stop updated
                has_open_pos = any(p.status == "OPEN" for p in self.positions)
                max_tick_silence = 2.0 if has_open_pos else 10.0
                if time.time() - self.last_tick_time > max_tick_silence:
                    self.last_tick_time = time.time()
                    self._poll_quotes()
        finally:
            if self.stream:
                self.stream.stop()

        return self._force_close_at_exit()

    def _fallback_polling(self) -> list[Position]:
        self.last_10s_check = time.time()
        self.last_30s_refresh = time.time()
        self.last_fast_poll = 0.0

        while datetime.now(IST).time() < self.cfg.force_exit:
            time.sleep(1)
            now = time.time()

            # Fast quote poll every 2s for open positions to keep LTP / trailing stops live
            has_open_pos = any(p.status == "OPEN" for p in self.positions)
            poll_interval = 2.0 if has_open_pos else 10.0
            if now - self.last_fast_poll >= poll_interval:
                self.last_fast_poll = now
                self._poll_quotes()

            # Every 10 seconds: check status and update quotes
            if now - self.last_10s_check >= 10.0:
                self.last_10s_check = now
                self.check_status_10s()
                self._poll_quotes()

            # Every 30 seconds: refresh candidate scripts (only until 11:30 AM cutoff)
            if now - self.last_30s_refresh >= 30.0:
                self.last_30s_refresh = now
                if datetime.now(IST).time() < ENTRY_CUTOFF_TIME:
                    self.refresh_30s()

        return self._force_close_at_exit()


def cmd_trade(cfg: Settings, watch: bool) -> list[Position]:
    movers = load_movers()
    if not movers:
        raise SystemExit("No movers for today - run `python run.py scan` first.")

    master, broker = load_master(cfg), get_broker(cfg)
    broker_name = "ICICI Direct" if cfg.active_broker in ("icici", "icicidirect") else "INDMoney"
    mode_str = cfg.trading_mode.upper()
    print(f"\n{'=' * 65}")
    print(f" Trading Mode : [{mode_str}] | Active Broker: {broker_name}")
    if cfg.trading_mode == "live":
        try:
            fno_avail = broker.get_fno_margin()
            print(f" F&O Margin   : Rs {fno_avail:,.2f} available in wallet")
        except Exception as e:
            print(f" F&O Margin   : Could not fetch wallet margin ({e})")
        print(" WARNING      : LIVE MODE ACTIVE. Real orders will be submitted to broker!")
    else:
        print(" Simulation   : Paper mode active. Virtual orders only (no capital risk).")
    print(f"{'=' * 65}\n")

    picks = {}
    for m in movers:     # choose each ATM contract once, using the 5-min close as spot
        kind = "CE" if m["direction"] == "CALL" else "PE"
        picks[m["symbol"]] = pick_atm(option_contracts(master, m["security_id"], kind, cfg),
                                      m["close"], datetime.now(IST).date(), cfg.min_days_to_expiry)

    now_t = datetime.now(IST).time()
    if now_t >= ENTRY_CUTOFF_TIME:
        print(f"[TRADE CUTOFF] Current time ({now_t.strftime('%H:%M:%S')}) is past 11:30 AM trade cutoff. No new trade entries will be taken.")

    # Initial state computed from available historical candles (enforcing 11:30 AM cutoff for new entries)
    positions = simulate_once(cfg, broker, movers, picks, now_time=now_t)
    if not watch or datetime.now(IST).time() >= cfg.force_exit:
        return positions

    session = LiveTradeSession(cfg, broker, movers, picks, positions)
    return session.run()


def cmd_login(cfg: Settings, pin: str | None = None, totp: str | None = None, force: bool = False) -> None:
    from auth import login, check_access, _read_cache, _write_cache
    from datetime import timedelta
    is_icici = cfg.active_broker in ("icici", "icicidirect")
    broker_name = "ICICI Direct" if is_icici else "INDMoney"
    print(f"Authenticating with {broker_name}...")

    # For INDMoney, if not explicitly forcing a regeneration or overriding PIN/TOTP,
    # test whether current cached or .env token is already authenticated and active:
    if not is_icici and not force and not pin and not totp:
        cached = _read_cache(cfg.indmoney_client_id) if cfg.indmoney_client_id else None
        existing_token = (cached[0] if cached else None) or (cfg.indmoney_access_token if cfg else "")
        if existing_token:
            ok, status_code, msg, profile = check_access(existing_token, client_id=cfg.indmoney_client_id, active_broker="indmoney")
            if ok:
                expiry = cached[1] if cached else (datetime.now(IST) + timedelta(hours=23))
                _write_cache(cfg.indmoney_client_id, existing_token, expiry)
                masked = f"{existing_token[:8]}...{existing_token[-6:]}" if len(existing_token) > 14 else existing_token
                print(f"[✓] Existing {broker_name} access token is valid and active!")
                print(f"    Client ID : {cfg.indmoney_client_id or 'provided'}")
                print(f"    Token     : {masked}")
                print(f"    Expires   : {expiry.strftime('%Y-%m-%d %H:%M:%S %Z')}")
                print("    Cached in : data/indmoney_token.json")
                print(f"[✓] INDMoney API access verified.")
                if profile and isinstance(profile, dict) and profile.get("data", {}).get("name"):
                    print(f"    Account   : {profile['data']['name']}")
                elif profile and isinstance(profile, dict) and profile.get("name"):
                    print(f"    Account   : {profile['name']}")
                print("    (Pass `python run.py login --force` to request a new token via MPIN+TOTP)")
                return

    try:
        token, expiry = login(cfg, pin=pin, totp=totp)
    except Exception as e:
        raise SystemExit(f"Authentication failed: {e}")
    masked = f"{token[:8]}...{token[-6:]}" if len(token) > 14 else token
    print(f"[✓] {broker_name} authentication successful!")
    if is_icici:
        print(f"    User ID   : {cfg.icici_user_id or 'provided'}")
        print(f"    Token     : {masked}")
        print(f"    Expires   : {expiry.strftime('%Y-%m-%d %H:%M:%S %Z')}")
        print("    Cached in : data/icici_token.json")

        ok, status_code, msg, profile = check_access(token, api_key=cfg.icici_api_key, api_secret=cfg.icici_api_secret, active_broker="icici")
        if ok:
            print("[✓] ICICI Direct Breeze API access verified.")
        else:
            print(f"[!] Warning: Access check returned HTTP {status_code} ({msg}).")
    else:
        print(f"    Client ID : {cfg.indmoney_client_id or 'provided'}")
        print(f"    Token     : {masked}")
        print(f"    Expires   : {expiry.strftime('%Y-%m-%d %H:%M:%S %Z')}")
        print("    Cached in : data/indmoney_token.json")

        ok, status_code, msg, profile = check_access(token, client_id=cfg.indmoney_client_id, active_broker="indmoney")
        if ok:
            print("[✓] INDMoney API access verified.")
            if profile and isinstance(profile, dict) and profile.get("data", {}).get("name"):
                print(f"    Account   : {profile['data']['name']}")
            elif profile and isinstance(profile, dict) and profile.get("name"):
                print(f"    Account   : {profile['name']}")
        else:
            print(f"[!] Warning: Access check returned HTTP {status_code} ({msg}).")


def main() -> None:
    parser = argparse.ArgumentParser(description="F&O opening-range momentum - trading bot")
    parser.add_argument("--login", action="store_true", help="authenticate with INDMoney / active broker (MPIN + TOTP) and cache fresh access token")
    parser.add_argument("--force", action="store_true", help="force requesting a new token from broker even if cached/existing is valid")
    parser.add_argument("--pin", type=str, default=None, help="INDMoney MPIN (optional, overrides .env)")
    parser.add_argument("--totp", type=str, default=None, help="6-digit TOTP code or secret (optional, overrides .env)")
    parser.add_argument("--mode", type=str, choices=["paper", "live"], default=None, help="trading mode ('paper' or 'live')")
    parser.add_argument("--live", action="store_true", help="run in live trading mode with real broker orders")
    parser.add_argument("--paper", action="store_true", help="run in paper trading mode (simulation)")

    sub = parser.add_subparsers(dest="cmd", required=False)
    login_cmd = sub.add_parser("login", help="authenticate with INDMoney / active broker (MPIN + TOTP) and cache fresh access token")
    login_cmd.add_argument("--force", action="store_true", help="force requesting a new token from broker even if cached/existing is valid")
    login_cmd.add_argument("--pin", type=str, default=None, help="INDMoney MPIN (optional, overrides .env)")
    login_cmd.add_argument("--totp", type=str, default=None, help="6-digit TOTP code or secret (optional, overrides .env)")

    sub.add_parser("universe")
    scan = sub.add_parser("scan")
    scan.add_argument("--history", action="store_true", help="force historical candles")
    trade = sub.add_parser("trade")
    trade.add_argument("--watch", action="store_true", help="watch live positions with 10s status check and 30s signal refresh")
    trade.add_argument("--mode", type=str, choices=["paper", "live"], default=None, help="trading mode ('paper' or 'live')")
    trade.add_argument("--live", action="store_true", help="run in live trading mode with real broker orders")
    trade.add_argument("--paper", action="store_true", help="run in paper trading mode (simulation)")

    daemon_cmd = sub.add_parser("daemon", help="run once; handles every trading day automatically")
    daemon_cmd.add_argument("--mode", type=str, choices=["paper", "live"], default=None, help="trading mode ('paper' or 'live')")
    daemon_cmd.add_argument("--live", action="store_true", help="run in live trading mode with real broker orders")
    daemon_cmd.add_argument("--paper", action="store_true", help="run in paper trading mode (simulation)")

    args = parser.parse_args()

    cfg = load_settings()
    mode_arg = getattr(args, "mode", None)
    if getattr(args, "live", False) or mode_arg == "live":
        cfg = dataclasses.replace(cfg, trading_mode="live")
        os.environ["TRADING_MODE"] = "live"
    elif getattr(args, "paper", False) or mode_arg == "paper":
        cfg = dataclasses.replace(cfg, trading_mode="paper")
        os.environ["TRADING_MODE"] = "paper"

    if getattr(args, "login", False) or args.cmd == "login":
        pin = getattr(args, "pin", None)
        totp = getattr(args, "totp", None)
        force = getattr(args, "force", False)
        cmd_login(cfg, pin=pin, totp=totp, force=force)
        return

    if not args.cmd:
        parser.print_help()
        return

    if args.cmd == "daemon":
        from scheduler import run_forever      # imported here to avoid a circular import
        run_forever()
        return

    if args.cmd == "universe":
        cmd_universe(cfg)
    elif args.cmd == "scan":
        cmd_scan(cfg, args.history)
    else:
        cmd_trade(cfg, args.watch)


if __name__ == "__main__":
    main()
