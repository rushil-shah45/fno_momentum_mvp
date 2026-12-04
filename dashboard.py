"""Read-only web dashboard. Pure Python: the server builds plain HTML + inline SVG,
so there is no JavaScript anywhere. The page refreshes itself with an HTML meta tag.

    python run.py dashboard            -> http://127.0.0.1:8501
(`python run.py daemon` also starts it in the background.)

It only reads the CSV files in data/<date>/ and never talks to the broker, so it
works without credentials, and also after the market has closed.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import json
import os
import re
import socket
import struct
import tempfile
import threading
import time
from datetime import date, datetime
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from settings import ROOT
from strategy import IST

DATA = ROOT / "data"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
REFRESH_SECONDS = 30
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
BROKER_SYNC_INTERVAL = 5.0

_PENDING_ORDER_STATUSES = {
    "PENDING", "OPEN", "ORDERED", "REQUESTED", "TRANSIT", "TRIGGER PENDING",
    "OPEN PENDING", "VALIDATION PENDING", "MODIFY PENDING", "MODIFY VALIDATION PENDING",
    "AFTER_MARKET_ORDER_REQ_RECEIVED", "PLACED",
}

_WS_CLIENTS: dict[socket.socket, str] = {}
_CLIENTS_LOCK = threading.Lock()
_WATCHER_STARTED = False
_SYNC_LOCK = threading.Lock()
_LAST_BROKER_SYNC: dict[str, float] = {}
_BROKER_TRADES_CACHE: dict[str, list[dict]] = {}
_BROKER_CACHE = None


# ------------------------------------------------------------------ formatting
def inr(x: float, decimals: int = 0) -> str:
    """Rupees with Indian digit grouping, e.g. 1234567 -> -₹12,34,567."""
    sign = "-" if x < 0 else ""
    whole, _, frac = f"{abs(x):.{decimals}f}".partition(".")
    if len(whole) > 3:
        head, tail, parts = whole[:-3], whole[-3:], []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts + [tail])
    return f"{sign}₹{whole}" + (f".{frac}" if frac else "")


def pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.0f}%"


def tone(x: float) -> str:
    return "pos" if x > 0 else "neg" if x < 0 else "flat"


# ------------------------------------------------------------------- data loading
def _read_rows(path) -> list[dict]:
    try:
        with path.open(encoding="utf-8") as fh:
            return list(csv.DictReader(fh))
    except OSError:
        return []


def _get_live_broker():
    """Return a cached live broker instance when trading_mode == 'live', else None."""
    global _BROKER_CACHE
    if _BROKER_CACHE is not None:
        return _BROKER_CACHE
    try:
        from settings import load_settings
        from broker import get_broker
        cfg = load_settings()
        if getattr(cfg, "trading_mode", "paper") != "live":
            return None
        _BROKER_CACHE = get_broker(cfg)
        return _BROKER_CACHE
    except Exception:
        return None


def _recalc_trade_metrics(t: dict) -> None:
    """Recompute derived P&L, R-multiple, capital_used, and price change fields."""
    qty = int(float(t.get("qty") or 0))
    entry = float(t.get("entry") or 0.0)
    ltp = float(t.get("ltp") or t.get("exit_or_last") or entry)
    init_stop = float(t.get("initial_stop") or 0.0)
    risk = abs(entry - init_stop) if abs(entry - init_stop) > 0 else 1.0
    diff = round(ltp - entry, 2)
    t["capital_used"] = round(entry * qty, 2)
    t["price_change"] = diff
    t["price_change_pct"] = round((diff / entry * 100) if entry else 0.0, 2)
    t["pnl"] = round((ltp - entry) * qty, 2)
    t["r_multiple"] = round((ltp - entry) / risk, 2)


def _match_broker_item(item: dict, sym: str) -> bool:
    b_sym = str(item.get("symbol") or item.get("trading_symbol") or item.get("tradingSymbol") or item.get("stock_code") or "")
    sec_id = str(item.get("security_id") or item.get("securityId") or item.get("scrip_code") or "")
    if sym and b_sym and (sym in b_sym or b_sym in sym):
        return True
    if sym and sec_id and sym in sec_id:
        return True
    return False


def _find_sell_order_and_trade(sym: str, broker_orders: list[dict], broker_trades: list[dict],
                               exit_order_id: str = "") -> tuple[str, float]:
    """Find a matching SELL order ID and executed price from broker trades/orders."""
    found_oid = exit_order_id or ""
    found_px = 0.0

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
                if act in ("SELL", "S") and _match_broker_item(t, sym):
                    matched_t = t
                    break
        if matched_t:
            t_oid = str(matched_t.get("order_id") or "").strip()
            if t_oid and not found_oid:
                found_oid = t_oid
            px = float(matched_t.get("price") or matched_t.get("trade_price") or matched_t.get("average_price") or 0.0)
            if px > 0:
                found_px = px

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
                if act in ("SELL", "S") and st not in ("REJECTED", "CANCELLED") and _match_broker_item(o, sym):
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


def _write_trades_csv(day: str, trades: list[dict]) -> None:
    """Atomically persist updated trades back to data/<day>/trades.csv."""
    path = DATA / day / "trades.csv"
    if not path.parent.exists():
        return
    fieldnames = None
    if path.exists():
        try:
            with path.open(encoding="utf-8") as fh:
                reader = csv.DictReader(fh)
                if reader.fieldnames:
                    fieldnames = list(reader.fieldnames)
        except OSError:
            pass
    if not fieldnames:
        fieldnames = [
            "symbol", "direction", "option", "strike", "expiry", "lots", "qty", "capital_used",
            "entry_time", "entry", "initial_stop", "stop_now", "trail_sl", "exit_time",
            "exit_or_last", "ltp", "price_change", "price_change_pct", "pnl", "r_multiple",
            "trailing", "status", "mode", "order_id", "exit_order_id",
        ]
    for extra in ("order_id", "exit_order_id"):
        if extra not in fieldnames and any(extra in t for t in trades):
            fieldnames.append(extra)

    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            for t in trades:
                writer.writerow({k: t.get(k, "") for k in fieldnames})
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def sync_trades_with_broker(day: str, trades: list[dict], broker=None, force: bool = False) -> list[dict]:
    """Fetch live order/trade/position status from the broker API for today's live trades."""
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    if day != today_str or not trades:
        return trades
    if not any(t.get("mode") == "live" or t.get("order_id") for t in trades):
        return trades

    now = time.time()
    if broker is None and not force and (now - _LAST_BROKER_SYNC.get(day, 0.0)) < BROKER_SYNC_INTERVAL:
        return trades

    with _SYNC_LOCK:
        now = time.time()
        if broker is None and not force and (now - _LAST_BROKER_SYNC.get(day, 0.0)) < BROKER_SYNC_INTERVAL:
            return trades
        b = broker or _get_live_broker()
        if b is None:
            return trades
        _LAST_BROKER_SYNC[day] = now

        broker_orders: list[dict] = []
        broker_trades: list[dict] = []
        broker_positions: list[dict] = []
        positions_fetched = False
        try:
            if hasattr(b, "get_order_list"):
                res = b.get_order_list(day)
                if isinstance(res, list):
                    broker_orders = res
        except Exception:
            pass
        try:
            if hasattr(b, "get_trade_list"):
                res = b.get_trade_list(day)
                if isinstance(res, list):
                    broker_trades = res
        except Exception:
            pass
        try:
            if hasattr(b, "get_positions"):
                res = b.get_positions()
                if isinstance(res, list):
                    broker_positions = res
                    positions_fetched = True
        except Exception:
            pass

        changed = False
        for t in trades:
            if t.get("mode") != "live" and not t.get("order_id"):
                continue
            sym = t.get("symbol", "")
            oid = str(t.get("order_id") or "").strip()
            ord_st = ""

            # 1. Sync entry order / executed entry price
            if oid:
                matched_buy_t = next(
                    (bt for bt in broker_trades if isinstance(bt, dict) and str(bt.get("order_id") or "") == oid),
                    None,
                )
                if matched_buy_t and float(matched_buy_t.get("price") or 0.0) > 0:
                    exec_entry = float(matched_buy_t["price"])
                    if abs(exec_entry - float(t.get("entry") or 0.0)) > 1e-6:
                        t["entry"] = exec_entry
                        _recalc_trade_metrics(t)
                        changed = True

                matched_o = next(
                    (o for o in broker_orders
                     if isinstance(o, dict) and str(o.get("order_id") or o.get("order_reference") or "") == oid),
                    None,
                )
                if matched_o:
                    ord_st = str(matched_o.get("status") or matched_o.get("order_status") or "").upper()
                    avg_px = float(matched_o.get("average_price") or matched_o.get("price") or 0.0)
                    if avg_px > 0 and not matched_buy_t and abs(avg_px - float(t.get("entry") or 0.0)) > 1e-6:
                        t["entry"] = avg_px
                        _recalc_trade_metrics(t)
                        changed = True
                    if ord_st in ("REJECTED", "CANCELLED") and t.get("status") in ("OPEN", "PENDING"):
                        t["status"] = f"ORDER_{ord_st}"
                        t["pnl"] = 0.0
                        t["r_multiple"] = 0.0
                        changed = True

            # 2. Sync open/pending position with broker positions
            if positions_fetched and t.get("status") in ("OPEN", "PENDING"):
                b_match = next(
                    (bp for bp in broker_positions if isinstance(bp, dict) and _match_broker_item(bp, sym)),
                    None,
                )
                net_qty = 0.0
                if b_match is not None:
                    net_qty = float(
                        b_match.get("net_qty") or b_match.get("netQty") or b_match.get("net_quantity")
                        or b_match.get("quantity") or b_match.get("qty") or 0.0
                    )

                if b_match is not None and net_qty > 0:
                    if t["status"] == "PENDING":
                        t["status"] = "OPEN"
                        changed = True
                    bp_px = float(
                        b_match.get("ltp") or b_match.get("last_price")
                        or b_match.get("current_price") or b_match.get("market_price") or 0.0
                    )
                    if bp_px > 0 and abs(bp_px - float(t.get("ltp") or 0.0)) > 1e-6:
                        t["ltp"] = bp_px
                        t["exit_or_last"] = bp_px
                        _recalc_trade_metrics(t)
                        changed = True
                else:
                    entry_filled = (
                        t["status"] == "OPEN"
                        or ord_st in ("COMPLETE", "EXECUTED", "TRADED", "FILLED")
                        or (oid and any(isinstance(bt, dict) and str(bt.get("order_id") or "") == oid for bt in broker_trades))
                    )
                    if entry_filled:
                        sell_oid, sell_px = _find_sell_order_and_trade(
                            sym, broker_orders, broker_trades, exit_order_id=str(t.get("exit_order_id") or "")
                        )
                        if sell_oid and t.get("exit_order_id") != sell_oid:
                            t["exit_order_id"] = sell_oid
                        if sell_px > 0:
                            t["exit_or_last"] = sell_px
                            t["ltp"] = sell_px
                        if not t.get("exit_time"):
                            t["exit_time"] = datetime.now(IST).strftime("%H:%M:%S")
                        t["status"] = "EXIT_EXTERNAL"
                        _recalc_trade_metrics(t)
                        changed = True
                    elif ord_st in _PENDING_ORDER_STATUSES and t["status"] != "PENDING":
                        t["status"] = "PENDING"
                        changed = True

            # 3. For already-closed trades, ensure exit_order_id and executed exit price are accurate
            elif t.get("status") not in ("OPEN", "PENDING", "ORDER_REJECTED", "ORDER_CANCELLED"):
                sell_oid, sell_px = _find_sell_order_and_trade(
                    sym, broker_orders, broker_trades, exit_order_id=str(t.get("exit_order_id") or "")
                )
                if sell_oid and not t.get("exit_order_id"):
                    t["exit_order_id"] = sell_oid
                    changed = True
                if sell_px > 0 and abs(sell_px - float(t.get("exit_or_last") or 0.0)) > 1e-6:
                    t["exit_or_last"] = sell_px
                    t["ltp"] = sell_px
                    _recalc_trade_metrics(t)
                    changed = True

        if changed:
            try:
                _write_trades_csv(day, trades)
            except Exception:
                pass

    return trades


def _fmt_broker_time(raw_tm: str) -> str:
    s = str(raw_tm or "").strip()
    if not s:
        return ""
    m = re.search(r"(\d{2}:\d{2}:\d{2})", s)
    return m.group(1) if m else s


def _parse_option_fields(raw_sym: str, item: dict) -> tuple[str, str, str, str]:
    """Extract (base_symbol, option_type, direction, strike) from broker item/symbol."""
    opt = str(item.get("option_type") or item.get("right") or "").upper()
    if opt in ("CALL", "CE"):
        opt = "CE"
    elif opt in ("PUT", "PE"):
        opt = "PE"
    elif raw_sym.upper().endswith("CE"):
        opt = "CE"
    elif raw_sym.upper().endswith("PE"):
        opt = "PE"
    direction = "CALL" if opt == "CE" else "PUT" if opt == "PE" else ""
    strike = str(item.get("strike_price") or item.get("strike") or "")
    if not strike and opt:
        m = re.search(r"(\d+(?:\.\d+)?)\s*(?:CE|PE)$", raw_sym.upper())
        if m:
            strike = m.group(1)
    m_base = re.match(r"^([A-Z0-9&-]+?)(?:\d{2}[A-Z]{3}|\d{4,}|$)", raw_sym.upper())
    base = m_base.group(1) if m_base else raw_sym
    return base, opt, direction, strike


def _extract_broker_pnl(pos: dict | None) -> float | None:
    """Return explicit P&L reported by the broker position dict, or None if unavailable."""
    if not isinstance(pos, dict):
        return None
    for key in ("pnl", "mtm", "m2m", "profit_loss", "net_pnl", "total_pnl"):
        val = pos.get(key)
        if val is not None and val != "":
            try:
                return float(val)
            except (ValueError, TypeError):
                pass
    realized = None
    unrealized = None
    for key in ("realized_pnl", "realised_pnl", "booked_pnl"):
        val = pos.get(key)
        if val is not None and val != "":
            try:
                realized = float(val)
                break
            except (ValueError, TypeError):
                pass
    for key in ("unrealized_pnl", "unrealised_pnl", "unbooked_pnl"):
        val = pos.get(key)
        if val is not None and val != "":
            try:
                unrealized = float(val)
                break
            except (ValueError, TypeError):
                pass
    if realized is not None or unrealized is not None:
        return (realized or 0.0) + (unrealized or 0.0)
    return None


def _item_ids(item: dict) -> tuple[str, str]:
    sec_id = str(item.get("security_id") or item.get("securityId") or item.get("scrip_code") or "").strip()
    sym = str(item.get("symbol") or item.get("trading_symbol") or item.get("tradingSymbol") or item.get("stock_code") or "").strip()
    return sec_id, sym


def fetch_broker_trades(day: str, broker=None, local_rows: list[dict] | None = None,
                        force: bool = False) -> list[dict]:
    """Build today's trade list directly from the broker's orders, trades, and positions."""
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    if day != today_str:
        return []

    now = time.time()
    if broker is None and not force and day in _BROKER_TRADES_CACHE and (now - _LAST_BROKER_SYNC.get(day, 0.0)) < BROKER_SYNC_INTERVAL:
        return [dict(t) for t in _BROKER_TRADES_CACHE[day]]

    with _SYNC_LOCK:
        now = time.time()
        if broker is None and not force and day in _BROKER_TRADES_CACHE and (now - _LAST_BROKER_SYNC.get(day, 0.0)) < BROKER_SYNC_INTERVAL:
            return [dict(t) for t in _BROKER_TRADES_CACHE[day]]
        b = broker or _get_live_broker()
        if b is None:
            return []
        _LAST_BROKER_SYNC[day] = now

        broker_orders: list[dict] = []
        broker_trades: list[dict] = []
        broker_positions: list[dict] = []
        try:
            if hasattr(b, "get_order_list"):
                res = b.get_order_list(day)
                if isinstance(res, list):
                    broker_orders = [o for o in res if isinstance(o, dict)]
        except Exception:
            pass
        try:
            if hasattr(b, "get_trade_list"):
                res = b.get_trade_list(day)
                if isinstance(res, list):
                    broker_trades = [t for t in res if isinstance(t, dict)]
        except Exception:
            pass
        try:
            if hasattr(b, "get_positions"):
                res = b.get_positions()
                if isinstance(res, list):
                    broker_positions = [p for p in res if isinstance(p, dict)]
        except Exception:
            pass

        # Group broker items by contract/symbol so orders, trades, and positions merge cleanly
        groups: dict[str, dict] = {}

        def _find_group_key(sec_id: str, sym: str) -> str:
            for k, g in groups.items():
                if sec_id and g["sec_id"] and sec_id == g["sec_id"]:
                    return k
                if sym and g["sym"] and (sym == g["sym"] or sym in g["sym"] or g["sym"] in sym):
                    if not sec_id or not g["sec_id"] or sec_id == g["sec_id"]:
                        return k
            key = sec_id or sym or f"unknown_{len(groups)}"
            groups[key] = {"sec_id": sec_id, "sym": sym, "orders": [], "trades": [], "pos": None, "raw": {}}
            return key

        for t in broker_trades:
            sec_id, sym = _item_ids(t)
            if not sec_id and not sym:
                continue
            k = _find_group_key(sec_id, sym)
            if sym and len(sym) > len(groups[k]["sym"]):
                groups[k]["sym"] = sym
            if sec_id and not groups[k]["sec_id"]:
                groups[k]["sec_id"] = sec_id
            groups[k]["trades"].append(t)

        for o in broker_orders:
            sec_id, sym = _item_ids(o)
            if not sec_id and not sym:
                continue
            k = _find_group_key(sec_id, sym)
            if sym and len(sym) > len(groups[k]["sym"]):
                groups[k]["sym"] = sym
            if sec_id and not groups[k]["sec_id"]:
                groups[k]["sec_id"] = sec_id
            groups[k]["orders"].append(o)

        for p in broker_positions:
            sec_id, sym = _item_ids(p)
            if not sec_id and not sym:
                continue
            k = _find_group_key(sec_id, sym)
            if sym and len(sym) > len(groups[k]["sym"]):
                groups[k]["sym"] = sym
            if sec_id and not groups[k]["sec_id"]:
                groups[k]["sec_id"] = sec_id
            groups[k]["pos"] = p

        # Optional strategy metadata lookup from local_rows (ONLY to enrich broker trades with stop/trailing info)
        local_by_oid: dict[str, dict] = {}
        local_by_sym: dict[str, dict] = {}
        for lr in (local_rows or []):
            if lr.get("order_id"):
                local_by_oid[str(lr["order_id"])] = lr
            if lr.get("exit_order_id"):
                local_by_oid[str(lr["exit_order_id"])] = lr
            if lr.get("symbol"):
                local_by_sym[str(lr["symbol"])] = lr

        # Fetch quotes for open positions missing LTP
        open_sids_needing_quote = []
        for g in groups.values():
            p = g["pos"]
            if p is not None:
                nq = float(p.get("net_qty") or p.get("netQty") or p.get("net_quantity") or p.get("quantity") or p.get("qty") or 0.0)
                ltp_val = float(p.get("ltp") or p.get("last_price") or p.get("current_price") or p.get("market_price") or 0.0)
                if nq > 0 and ltp_val <= 0 and g["sec_id"]:
                    open_sids_needing_quote.append(g["sec_id"])
        quotes_map: dict[str, dict] = {}
        if open_sids_needing_quote and hasattr(b, "quotes"):
            try:
                qres = b.quotes(open_sids_needing_quote)
                if isinstance(qres, dict):
                    quotes_map = qres
            except Exception:
                pass

        result: list[dict] = []
        for g in groups.values():
            raw_sym = g["sym"]
            sec_id = g["sec_id"]
            b_orders = g["orders"]
            b_trades = g["trades"]
            pos = g["pos"]

            buy_trades = [t for t in b_trades if str(t.get("action") or t.get("txn_type") or t.get("transaction_type") or t.get("side") or "").upper() in ("BUY", "B")]
            sell_trades = [t for t in b_trades if str(t.get("action") or t.get("txn_type") or t.get("transaction_type") or t.get("side") or "").upper() in ("SELL", "S")]
            buy_orders = [o for o in b_orders if str(o.get("action") or o.get("txn_type") or o.get("transaction_type") or o.get("side") or "").upper() in ("BUY", "B")]
            sell_orders = [o for o in b_orders if str(o.get("action") or o.get("txn_type") or o.get("transaction_type") or o.get("side") or "").upper() in ("SELL", "S")]

            # Order IDs
            order_id = ""
            if buy_trades:
                order_id = str(buy_trades[-1].get("order_id") or "").strip()
            elif buy_orders:
                order_id = str(buy_orders[-1].get("order_id") or buy_orders[-1].get("order_reference") or "").strip()

            exit_order_id = ""
            if sell_trades:
                exit_order_id = str(sell_trades[-1].get("order_id") or "").strip()
            else:
                active_sell_orders = [
                    o for o in sell_orders
                    if str(o.get("status") or o.get("order_status") or "").upper() not in ("REJECTED", "CANCELLED")
                ]
                if active_sell_orders:
                    exit_order_id = str(active_sell_orders[-1].get("order_id") or active_sell_orders[-1].get("order_reference") or "").strip()

            # Match optional local metadata ONLY for strategy fields
            lr = local_by_oid.get(order_id) or local_by_oid.get(exit_order_id)
            if lr is None:
                for lsym, lrow in local_by_sym.items():
                    if lsym and raw_sym and (lsym in raw_sym or raw_sym in lsym):
                        lr = lrow
                        break

            sample_item = pos or (b_trades[0] if b_trades else (b_orders[0] if b_orders else {}))
            base_sym, opt_type, direction, strike = _parse_option_fields(raw_sym, sample_item)
            sym_display = (lr.get("symbol") if lr else None) or raw_sym or base_sym
            opt_type = (lr.get("option") if lr else None) or opt_type
            direction = (lr.get("direction") if lr else None) or direction
            strike = (lr.get("strike") if lr else None) or strike or "0"
            expiry = (lr.get("expiry") if lr else None) or str(sample_item.get("expiry_date") or sample_item.get("expiry") or "")
            lots = (lr.get("lots") if lr else None) or str(sample_item.get("lots") or 1)

            # Entry price & quantity
            buy_qty = sum(int(float(t.get("qty") or 0)) for t in buy_trades)
            buy_val = sum(float(t.get("price") or 0.0) * int(float(t.get("qty") or 0)) for t in buy_trades)
            if buy_qty > 0 and buy_val > 0:
                entry = round(buy_val / buy_qty, 2)
                qty = buy_qty
            else:
                entry = float(buy_trades[-1].get("price") or 0.0) if buy_trades else 0.0
                qty = buy_qty
                if buy_orders:
                    o = buy_orders[-1]
                    if entry <= 0:
                        entry = float(o.get("average_price") or o.get("price") or 0.0)
                    if qty <= 0:
                        qty = int(float(o.get("quantity") or o.get("qty") or o.get("filled_qty") or 0))
                if pos is not None:
                    if entry <= 0:
                        entry = float(pos.get("buy_avg") or pos.get("buy_price") or pos.get("average_price") or pos.get("avg_price") or 0.0)
                    if qty <= 0:
                        qty = abs(int(float(pos.get("buy_qty") or pos.get("net_qty") or pos.get("netQty") or pos.get("quantity") or pos.get("qty") or 0)))
                if qty <= 0 and lr:
                    qty = int(float(lr.get("qty") or 0))
                if entry <= 0 and lr:
                    entry = float(lr.get("entry") or 0.0)

            entry_time = ""
            if buy_trades:
                entry_time = _fmt_broker_time(buy_trades[0].get("time") or "")
            elif buy_orders:
                entry_time = _fmt_broker_time(buy_orders[0].get("order_time") or buy_orders[0].get("created_at") or buy_orders[0].get("timestamp") or "")
            if not entry_time and lr:
                entry_time = str(lr.get("entry_time") or "")

            net_qty = 0.0
            if pos is not None:
                net_qty = float(pos.get("net_qty") or pos.get("netQty") or pos.get("net_quantity") or pos.get("quantity") or pos.get("qty") or 0.0)

            # Determine status, ltp/exit_or_last, exit_time
            exit_time = ""
            if pos is not None and net_qty > 0:
                status = "OPEN"
                ltp = float(pos.get("ltp") or pos.get("last_price") or pos.get("current_price") or pos.get("market_price") or 0.0)
                if ltp <= 0 and sec_id in quotes_map:
                    ltp = float(quotes_map[sec_id].get("last_price") or 0.0)
                if ltp <= 0:
                    ltp = entry
                exit_or_last = ltp
            elif sell_trades or exit_order_id or (pos is not None and net_qty == 0 and entry > 0):
                sell_qty = sum(int(float(t.get("qty") or 0)) for t in sell_trades)
                sell_val = sum(float(t.get("price") or 0.0) * int(float(t.get("qty") or 0)) for t in sell_trades)
                if sell_qty > 0 and sell_val > 0:
                    exit_px = round(sell_val / sell_qty, 2)
                else:
                    exit_px = float(sell_trades[-1].get("price") or 0.0) if sell_trades else 0.0
                    active_sells = [
                        o for o in sell_orders
                        if str(o.get("status") or o.get("order_status") or "").upper() not in ("REJECTED", "CANCELLED")
                    ]
                    if exit_px <= 0 and active_sells:
                        exit_px = float(active_sells[-1].get("average_price") or active_sells[-1].get("price") or 0.0)
                    if exit_px <= 0 and pos is not None:
                        exit_px = float(pos.get("sell_avg") or pos.get("sell_price") or pos.get("ltp") or pos.get("last_price") or 0.0)
                    if exit_px <= 0:
                        exit_px = entry
                ltp = exit_px
                exit_or_last = exit_px
                if sell_trades:
                    exit_time = _fmt_broker_time(sell_trades[-1].get("time") or "")
                elif sell_orders:
                    exit_time = _fmt_broker_time(sell_orders[-1].get("order_time") or sell_orders[-1].get("created_at") or sell_orders[-1].get("timestamp") or "")
                if not exit_time and lr:
                    exit_time = str(lr.get("exit_time") or "")
                if lr and lr.get("status") in ("EXIT_STOP", "EXIT_FORCED", "EXIT_DAILY_LOSS"):
                    status = str(lr["status"])
                else:
                    status = "EXIT_EXTERNAL"
            else:
                ord_st = ""
                if buy_orders:
                    ord_st = str(buy_orders[-1].get("status") or buy_orders[-1].get("order_status") or "").upper()
                if ord_st in ("REJECTED", "CANCELLED"):
                    status = f"ORDER_{ord_st}"
                elif buy_trades or ord_st in ("COMPLETE", "EXECUTED", "TRADED", "FILLED"):
                    status = (lr.get("status") if lr and lr.get("status") not in ("OPEN", "PENDING") else None) or "EXIT_EXTERNAL"
                else:
                    status = "PENDING"
                ltp = entry
                exit_or_last = entry

            init_stop = float(lr.get("initial_stop") or 0.0) if lr else 0.0
            stop_now = float(lr.get("stop_now") or init_stop) if lr else init_stop
            trail_sl = float(lr.get("trail_sl") or stop_now) if lr else stop_now
            trailing = lr.get("trailing", False) if lr else False

            # Broker P&L (prefer explicit broker P&L from position, fallback to trade math)
            broker_pnl = _extract_broker_pnl(pos)
            if broker_pnl is not None:
                pnl = round(broker_pnl, 2)
            elif status in ("PENDING", "ORDER_REJECTED", "ORDER_CANCELLED"):
                pnl = 0.0
            else:
                eff_qty = int(net_qty) if (status == "OPEN" and net_qty > 0) else qty
                pnl = round((ltp - entry) * eff_qty, 2)

            risk = abs(entry - init_stop) if init_stop > 0 and abs(entry - init_stop) > 0 else 1.0
            diff = round(ltp - entry, 2)
            diff_pct = round((diff / entry * 100) if entry else 0.0, 2)
            r_mult = round((ltp - entry) / risk, 2) if init_stop > 0 else 0.0

            result.append({
                "symbol": sym_display,
                "direction": direction,
                "option": opt_type,
                "strike": strike,
                "expiry": expiry,
                "lots": lots,
                "qty": str(qty),
                "capital_used": round(entry * qty, 2),
                "entry_time": entry_time,
                "entry": entry,
                "initial_stop": init_stop,
                "stop_now": stop_now,
                "trail_sl": trail_sl,
                "exit_time": exit_time,
                "exit_or_last": exit_or_last,
                "ltp": ltp,
                "price_change": diff,
                "price_change_pct": diff_pct,
                "pnl": pnl,
                "r_multiple": r_mult,
                "trailing": trailing,
                "status": status,
                "mode": "live",
                "order_id": order_id,
                "exit_order_id": exit_order_id,
            })

        _BROKER_TRADES_CACHE[day] = [dict(t) for t in result]
        return result


def load_trades(day: str, sync_broker: bool = True) -> list[dict]:
    rows = _read_rows(DATA / day / "trades.csv")
    today_str = datetime.now(IST).strftime("%Y-%m-%d")

    if sync_broker and day == today_str:
        b = _get_live_broker()
        if b is not None:
            return fetch_broker_trades(day, broker=b, local_rows=rows)

    trades = []
    if not rows:
        return []

    # Deduplicate rows by symbol so duplicates never appear on dashboard
    by_symbol: dict[str, list[dict]] = {}
    for row in rows:
        sym = row.get("symbol")
        if not sym:
            continue
        by_symbol.setdefault(sym, []).append(row)

    deduped_rows = []
    for sym, sym_rows in by_symbol.items():
        open_row = next((r for r in sym_rows if r.get("status") == "OPEN"), None)
        deduped_rows.append(open_row or sym_rows[-1])

    for row in deduped_rows:
        try:
            row["pnl"] = float(row["pnl"])
            row["r_multiple"] = float(row["r_multiple"])
            row["entry"] = float(row["entry"])
            row["exit_or_last"] = float(row["exit_or_last"])
            row["capital_used"] = float(row.get("capital_used") or 0)
            row["initial_stop"] = float(row.get("initial_stop") or 0)
            row["stop_now"] = float(row.get("stop_now") or 0)
            row["trail_sl"] = float(row.get("trail_sl") or row["stop_now"])
            row["ltp"] = float(row.get("ltp") or row["exit_or_last"])
            entry = row["entry"]
            ltp = row["ltp"]
            diff = ltp - entry
            row["price_change"] = float(row.get("price_change") or diff)
            row["price_change_pct"] = float(row.get("price_change_pct") or ((diff / entry * 100) if entry else 0.0))
            trades.append(row)
        except (KeyError, ValueError, TypeError):
            continue                                     # skip a malformed row, keep the rest
    if sync_broker:
        trades = sync_trades_with_broker(day, trades)
    return trades


def list_days() -> list[str]:
    if not DATA.exists():
        return []
    return sorted(p.name for p in DATA.iterdir()
                  if p.is_dir() and DATE_RE.match(p.name) and (p / "trades.csv").exists())


def summarize(trades: list[dict]) -> dict:
    closed = [t for t in trades if t["status"] not in ("OPEN", "PENDING")]
    wins = [t for t in closed if t["pnl"] > 0]
    losses = [t for t in closed if t["pnl"] < 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = -sum(t["pnl"] for t in losses)
    open_count = sum(1 for t in trades if t["status"] == "OPEN")
    return {
        "trades": len(trades), "open": open_count, "closed": len(closed),
        "wins": len(wins), "losses": len(losses),
        "win_rate": len(wins) / len(closed) * 100 if closed else None,
        "net": sum(t["pnl"] for t in trades),
        "realised": sum(t["pnl"] for t in closed),
        "unrealised": sum(t["pnl"] for t in trades if t["status"] == "OPEN"),
        "best": max((t["pnl"] for t in trades), default=0.0),
        "worst": min((t["pnl"] for t in trades), default=0.0),
        "avg_win": gross_win / len(wins) if wins else 0.0,
        "avg_loss": -gross_loss / len(losses) if losses else 0.0,
        "profit_factor": gross_win / gross_loss if gross_loss else None,
    }


def history() -> dict:
    """All recorded days -> daily P&L, cumulative curve, drawdown, overall stats."""
    daily, all_trades = [], []
    for day in list_days():
        trades = load_trades(day)
        if trades:
            daily.append((day, sum(t["pnl"] for t in trades)))
            all_trades += trades
    cumulative, running, peak, max_dd = [], 0.0, 0.0, 0.0
    for day, pnl in daily:
        running += pnl
        peak = max(peak, running)
        max_dd = max(max_dd, peak - running)
        cumulative.append((day, running))
    stats = summarize(all_trades)
    stats.update(days=len(daily), winning_days=sum(p > 0 for _, p in daily), max_drawdown=max_dd,
                 avg_day=(running / len(daily)) if daily else 0.0)
    return {"daily": daily, "cumulative": cumulative, "stats": stats}


# ------------------------------------------------------------------------ charts
def _scale(values: list[float], height: int, pad: int) -> tuple:
    lo, hi = min(0.0, *values), max(0.0, *values)
    if hi == lo:
        hi = lo + 1
    return (lambda v: pad + (hi - v) / (hi - lo) * (height - 2 * pad)), lo, hi


def line_chart(points: list[tuple[str, float]], width: int = 720, height: int = 220) -> str:
    if not points:
        return '<p class="muted">No closed days yet.</p>'
    pad = 28
    y, _, _ = _scale([v for _, v in points], height, pad)
    n = len(points)
    xs = [pad + (i * (width - 2 * pad) / (n - 1) if n > 1 else (width - 2 * pad) / 2)
          for i in range(n)]
    coords = " ".join(f"{x:.1f},{y(v):.1f}" for x, (_, v) in zip(xs, points))
    dots = "".join(f'<circle cx="{x:.1f}" cy="{y(v):.1f}" r="3" class="dot"><title>'
                   f'{escape(d)}: {escape(inr(v))}</title></circle>' for x, (d, v) in zip(xs, points))
    last = points[-1][1]
    return (f'<svg viewBox="0 0 {width} {height}" class="chart" role="img" '
            f'aria-label="Cumulative profit and loss">'
            f'<line x1="{pad}" x2="{width - pad}" y1="{y(0):.1f}" y2="{y(0):.1f}" class="axis"/>'
            f'<polyline points="{coords}" class="line {tone(last)}" fill="none"/>{dots}'
            f'<text x="{pad}" y="{height - 6}" class="lbl">{escape(points[0][0])}</text>'
            f'<text x="{width - pad}" y="{height - 6}" class="lbl" text-anchor="end">'
            f'{escape(points[-1][0])}</text></svg>')


def bar_chart(items: list[tuple[str, float]], width: int = 720, height: int = 220) -> str:
    if not items:
        return '<p class="muted">Nothing to chart yet.</p>'
    pad = 28
    y, _, _ = _scale([v for _, v in items], height, pad)
    slot = (width - 2 * pad) / len(items)
    bw = min(48.0, slot * 0.6)
    out = [f'<svg viewBox="0 0 {width} {height}" class="chart" role="img" aria-label="Profit and loss bars">',
           f'<line x1="{pad}" x2="{width - pad}" y1="{y(0):.1f}" y2="{y(0):.1f}" class="axis"/>']
    for i, (label, v) in enumerate(items):
        cx = pad + slot * (i + 0.5)
        top, bottom = sorted((y(v), y(0)))
        out.append(f'<rect x="{cx - bw / 2:.1f}" y="{top:.1f}" width="{bw:.1f}" '
                   f'height="{max(bottom - top, 1):.1f}" class="bar {tone(v)}">'
                   f'<title>{escape(label)}: {escape(inr(v))}</title></rect>')
        out.append(f'<text x="{cx:.1f}" y="{height - 6}" class="lbl" text-anchor="middle">'
                   f'{escape(label[:9])}</text>')
    out.append("</svg>")
    return "".join(out)


# -------------------------------------------------------------------------- HTML
CSS = """
:root{--bg:#f6f7f9;--card:#fff;--text:#16181d;--muted:#6b7280;--line:#e5e7eb;--pos:#15803d;
--neg:#b91c1c;--flat:#6b7280;--accent:#2563eb;--posbg:#dcfce7;--negbg:#fee2e2;--openbg:#dbeafe}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#171a21;--text:#e8eaed;--muted:#9aa3af;
--line:#2a2f3a;--pos:#4ade80;--neg:#f87171;--flat:#9aa3af;--accent:#60a5fa;--posbg:#14301f;
--negbg:#3b1717;--openbg:#13294b}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:1100px;margin:0 auto;padding:20px 16px 48px}
header{display:flex;flex-wrap:wrap;gap:8px 16px;align-items:center;justify-content:space-between}
h1{font-size:20px;margin:0}h2{font-size:15px;margin:28px 0 10px}
.badge{font-size:11px;font-weight:600;padding:2px 8px;border-radius:99px;background:var(--openbg);
color:var(--accent)}.muted{color:var(--muted)}
nav{display:flex;flex-wrap:wrap;gap:6px;margin:14px 0}
nav a{padding:4px 10px;border:1px solid var(--line);border-radius:6px;color:var(--text);
text-decoration:none;background:var(--card)}nav a.on{background:var(--accent);color:#fff;border-color:var(--accent)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.card .k{font-size:12px;color:var(--muted)}.card .v{font-size:22px;font-weight:650;margin-top:2px}
.card .s{font-size:12px;color:var(--muted)}
.pos{color:var(--pos)}.neg{color:var(--neg)}.flat{color:var(--flat)}
.wrap{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;min-width:780px;font-size:13px}
th,td{padding:7px 8px;text-align:right;border-bottom:1px solid var(--line);white-space:nowrap}
th{font-size:12px;color:var(--muted);font-weight:600}tr:last-child td{border-bottom:0}
th:first-child,td:first-child,th.l,td.l{text-align:left}
.tag{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;font-weight:600}
.tag.pos{background:var(--posbg)}.tag.neg{background:var(--negbg)}.tag.flat{background:var(--line)}
.tag.open{background:var(--openbg);color:var(--accent)}
.chart{width:100%;height:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}
.axis{stroke:var(--line);stroke-width:1}.lbl{fill:var(--muted);font-size:10px}
.line{stroke-width:2.2}.line.pos{stroke:var(--pos)}.line.neg{stroke:var(--neg)}.line.flat{stroke:var(--flat)}
.dot{fill:var(--accent)}.bar.pos{fill:var(--pos)}.bar.neg{fill:var(--neg)}.bar.flat{fill:var(--flat)}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:14px}
.active-card{border:1.5px solid var(--accent);background:var(--openbg);padding:14px 16px;border-radius:10px}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:0.4}}
.ws-live{animation:pulse 2s infinite}#ws-badge{display:none;margin-left:8px}
tr.row-open{background:var(--openbg)}
footer{margin-top:32px;font-size:12px;color:var(--muted)}
"""

WS_SCRIPT = """<script>
(function() {
    let ws = null;
    let timer = null;
    let lastUpdateTs = Date.now();

    function updateDOM(data) {
        if (!data) return;
        const mainEl = document.querySelector('main');
        const pageDay = mainEl ? mainEl.getAttribute('data-day') : null;
        if (pageDay && data.day && data.day !== pageDay) return;
        lastUpdateTs = Date.now();
        if (data.html) {
            if (data.html.active_banner !== undefined) {
                const banner = document.getElementById('active-trades-container');
                if (banner) banner.innerHTML = data.html.active_banner;
            }
            if (data.html.trade_table !== undefined) {
                const table = document.getElementById('trades-table-container');
                if (table) table.innerHTML = data.html.trade_table;
            }
            if (data.html.day_cards !== undefined) {
                const cards = document.getElementById('day-cards-container');
                if (cards) cards.innerHTML = data.html.day_cards;
            }
            if (data.html.pnl_chart !== undefined) {
                const chart = document.getElementById('pnl-chart-container');
                if (chart) chart.innerHTML = '<h2>P&amp;L per trade</h2>' + data.html.pnl_chart;
            }
            if (data.updated_at) {
                const timeEl = document.getElementById('updated-time-text');
                if (timeEl) timeEl.textContent = 'Updated ' + data.updated_at;
            }
        }
    }

    function pollFallback() {
        const url = '/api/trades' + location.search;
        fetch(url, {cache: 'no-store'})
            .then(res => res.json())
            .then(data => {
                updateDOM(data);
                const badge = document.getElementById('ws-badge');
                if (badge && (!ws || ws.readyState !== WebSocket.OPEN)) {
                    badge.style.display = 'inline-block';
                    badge.className = 'badge';
                    badge.style.background = 'var(--openbg)';
                    badge.style.color = 'var(--accent)';
                    badge.textContent = '● LIVE (HTTP)';
                }
            })
            .catch(() => {});
    }

    function connect() {
        const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
        const url = proto + '//' + location.host + '/ws' + location.search;
        try {
            ws = new WebSocket(url);
        } catch (e) {
            return;
        }
        ws.onopen = function() {
            const meta = document.querySelector('meta[http-equiv="refresh"]');
            if (meta) meta.remove();
            const badge = document.getElementById('ws-badge');
            if (badge) {
                badge.style.display = 'inline-block';
                badge.className = 'badge ws-live';
                badge.style.background = 'var(--posbg)';
                badge.style.color = 'var(--pos)';
                badge.textContent = '● WS LIVE';
            }
        };
        ws.onmessage = function(event) {
            try {
                const data = JSON.parse(event.data);
                if (data.type === 'trade_update') {
                    updateDOM(data);
                }
            } catch (err) {}
        };
        ws.onclose = function() {
            const badge = document.getElementById('ws-badge');
            if (badge) {
                badge.style.display = 'inline-block';
                badge.className = 'badge';
                badge.style.background = 'var(--negbg)';
                badge.style.color = 'var(--neg)';
                badge.textContent = '○ WS RECONNECTING';
            }
            clearTimeout(timer);
            timer = setTimeout(connect, 1500);
        };
        ws.onerror = function() {
            try { ws.close(); } catch (e) {}
        };
    }
    connect();

    // Polling fallback: If no WebSocket message arrived for 2s, poll /api/trades every 1.5s (updates DOM seamlessly without reloading page)
    setInterval(function() {
        if (!ws || ws.readyState !== WebSocket.OPEN || (Date.now() - lastUpdateTs > 2000)) {
            pollFallback();
        }
    }, 1500);
})();
</script>"""

STATUS = {"OPEN": "Open", "PENDING": "Pending", "EXIT_STOP": "Stop hit", "EXIT_FORCED": "Time exit",
          "EXIT_DAILY_LOSS": "Daily-loss exit", "EXIT_EXTERNAL": "External exit",
          "ORDER_REJECTED": "Rejected", "ORDER_CANCELLED": "Cancelled"}


def card(key: str, value: str, sub: str = "", cls: str = "") -> str:
    return (f'<div class="card"><div class="k">{escape(key)}</div>'
            f'<div class="v {cls}">{escape(value)}</div><div class="s">{escape(sub)}</div></div>')


def status_tag(t: dict) -> str:
    if t["status"] == "OPEN":
        return '<span class="tag open">Open</span>'
    if t["status"] == "PENDING":
        return '<span class="tag flat">Pending</span>'
    label = STATUS.get(t["status"], t["status"])
    if t["status"] == "EXIT_STOP" and t["pnl"] > 0:
        label = "Trailed out"
    return f'<span class="tag {tone(t["pnl"])}">{escape(label)}</span>'


def contract_label(t: dict) -> str:
    try:
        strike = f"{float(t['strike']):g}"
        expiry = date.fromisoformat(t["expiry"]).strftime("%d %b")
    except (KeyError, ValueError):
        strike, expiry = t.get("strike", ""), t.get("expiry", "")
    return f"{t.get('symbol', '')} {strike} {t.get('option', '')} · {expiry}"


def trailing_tag(t: dict) -> str:
    """Show TSL badge when trailing is active; plain stop value otherwise."""
    is_trailing = str(t.get("trailing", "")).lower() in ("true", "1")
    if is_trailing and t["status"] == "OPEN":
        return '<span class="tag open">TSL active</span>'
    if is_trailing:
        return '<span class="tag flat">Trailed</span>'
    return '<span class="tag flat">Fixed</span>'


def active_trades_banner(trades: list[dict]) -> str:
    open_trades = [t for t in trades if t.get("status") == "OPEN"]
    if not open_trades:
        return ""
    cards = []
    for t in open_trades:
        sym = t.get("symbol", "")
        opt_type = t.get("option", "")
        strike = f"{float(t.get('strike', 0)):g}"
        side = t.get("direction", "")
        entry = float(t.get("entry", 0.0))
        last_px = float(t.get("ltp", t.get("exit_or_last", 0.0)))
        diff = last_px - entry
        diff_pct = (diff / entry * 100) if entry else 0.0
        sign = "+" if diff > 0 else ""
        diff_str = f"{sign}{diff:.2f} ({sign}{diff_pct:.1f}%)" if diff != 0 else "0.00 (0.0%)"
        pnl = float(t.get("pnl", 0.0))
        r_mult = float(t.get("r_multiple", 0.0))

        init_stop = float(t.get("initial_stop", 0.0))
        stop_now = float(t.get("stop_now", 0.0))
        trail_sl = float(t.get("trail_sl", stop_now))
        is_trailing = str(t.get("trailing", "")).lower() in ("true", "1")

        current_sl = trail_sl if is_trailing else init_stop
        sl_status = '<span class="tag open">TSL active (Trailing)</span>' if is_trailing else '<span class="tag flat">Fixed Stop (Waiting +1.0 pt)</span>'

        card_html = (
            f'<div class="card active-card">'
            f'<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">'
            f'  <span style="font-weight:700;font-size:15px;">{escape(sym)} {escape(strike)} {escape(opt_type)} ({escape(side)})</span>'
            f'  <span class="badge" style="animation:pulse 2s infinite;">● ACTIVE POSITION</span>'
            f'</div>'
            f'<div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;">'
            f'  <div><div class="k">Entry Price</div><div class="v" style="font-size:18px;">₹{entry:.2f}</div><div class="s">{escape(t.get("entry_time", ""))}</div></div>'
            f'  <div><div class="k">Latest Price (LTP)</div><div class="v {tone(diff)}" style="font-size:18px;">₹{last_px:.2f}</div>'
            f'       <div class="s {tone(diff)}"><b>{escape(diff_str)}</b></div></div>'
            f'  <div><div class="k">Trailing Stop (SL)</div><div class="v" style="font-size:18px;color:var(--accent);">₹{current_sl:.2f}</div>'
            f'       <div class="s">{sl_status}</div></div>'
            f'  <div><div class="k">Live P&amp;L</div><div class="v {tone(pnl)}" style="font-size:18px;">{escape(inr(pnl))}</div>'
            f'       <div class="s {tone(r_mult)}">{r_mult:+.2f}R</div></div>'
            f'</div>'
            f'</div>'
        )
        cards.append(card_html)
    return f'<h2>Active Positions (Live Tracker)</h2><div style="display:flex;flex-direction:column;gap:10px;margin-bottom:16px;">{"".join(cards)}</div>'


def trade_table(trades: list[dict]) -> str:
    if not trades:
        return '<p class="muted">No trades recorded for this day.</p>'
    rows = []
    for t in sorted(trades, key=lambda x: (x.get("entry_time", ""), x.get("symbol", ""))):
        capital = t.get("capital_used", 0)
        capital_str = inr(float(capital)) if capital else "-"
        entry = float(t.get("entry", 0.0))
        last_px = float(t.get("ltp", t.get("exit_or_last", 0.0)))
        diff = last_px - entry
        diff_pct = (diff / entry * 100) if entry else 0.0
        sign = "+" if diff > 0 else ""
        diff_str = f"{sign}{diff:.2f} ({sign}{diff_pct:.1f}%)" if diff != 0 else "0.00 (0.0%)"

        init_stop = float(t.get("initial_stop", 0.0))
        stop_now = float(t.get("stop_now", 0.0))
        trail_sl = float(t.get("trail_sl", stop_now))
        is_trailing = str(t.get("trailing", "")).lower() in ("true", "1")

        trail_sl_display = f"{trail_sl:.2f}" if is_trailing else f"{init_stop:.2f}"
        is_open = t.get("status") == "OPEN"
        row_cls = ' class="row-open"' if is_open else ""

        rows.append(
            f'<tr{row_cls}><td>{escape(t["symbol"])}</td>'
            f'<td class="l">{escape(t["direction"])}</td>'
            f'<td class="l">{escape(contract_label(t))}</td>'
            f'<td>{escape(str(t["lots"]))} / {escape(str(t["qty"]))}</td>'
            f'<td class="pos">{capital_str}</td>'
            f'<td>{escape(t["entry_time"])}</td>'
            f'<td>{entry:.2f}</td>'
            f'<td>{init_stop:.2f}</td>'
            f'<td><b>{trail_sl_display}</b></td>'
            f'<td>{last_px:.2f}</td>'
            f'<td class="{tone(diff)}"><b>{diff_str}</b></td>'
            f'<td>{escape(t["exit_time"] or "-")}</td>'
            f'<td class="{tone(t["pnl"])}"><b>{escape(inr(t["pnl"]))}</b></td>'
            f'<td class="{tone(t["r_multiple"])}">{t["r_multiple"]:+.2f}R</td>'
            f'<td>{trailing_tag(t)}</td>'
            f'<td>{status_tag(t)}</td></tr>')
    head = ("<tr><th>Stock</th><th class='l'>Side</th><th class='l'>Contract</th><th>Lots / Qty</th>"
            "<th>Capital Used</th>"
            "<th>Entry time</th><th>Entry ₹</th><th>Initial Stop ₹</th><th>Trail SL ₹</th>"
            "<th>LTP / Exit ₹</th><th>LTP Change</th><th>Exit time</th>"
            "<th>P&amp;L</th><th>R</th><th>Trailing</th><th>Status</th></tr>")
    return f'<div class="wrap"><table>{head}{"".join(rows)}</table></div>'


def small_table(rows: list[dict], cols: list[tuple[str, str]]) -> str:
    if not rows:
        return '<p class="muted">None.</p>'
    head = "".join(f"<th>{escape(label)}</th>" for _, label in cols)
    body = "".join("<tr>" + "".join(f"<td>{escape(str(r.get(k, '')))}</td>" for k, _ in cols) + "</tr>"
                   for r in rows)
    return f'<div class="wrap"><table style="min-width:0"><tr>{head}</tr>{body}</table></div>'


def day_cards_html(s: dict, live: bool = False) -> str:
    return "".join([
        card("Net P&L" + (" (live)" if live else ""), inr(s["net"]),
             f'realised {inr(s["realised"])} · open {inr(s["unrealised"])}', tone(s["net"])),
        card("Win rate", pct(s["win_rate"]), f'{s["wins"]} won · {s["losses"]} lost · {s["open"]} open'),
        card("Trades", str(s["trades"]), f'{s["closed"]} closed'),
        card("Best / worst", f'{inr(s["best"])}', f'worst {inr(s["worst"])}', tone(s["best"])),
        card("Avg win / loss", inr(s["avg_win"]), f'avg loss {inr(s["avg_loss"])}', "pos"),
    ])


def make_ws_frame(payload_str: str) -> bytes:
    data = payload_str.encode("utf-8")
    length = len(data)
    if length < 126:
        header = bytes([0x81, length])
    elif length <= 0xFFFF:
        header = struct.pack("!BBH", 0x81, 126, length)
    else:
        header = struct.pack("!BBQ", 0x81, 127, length)
    return header + data


def make_pong_frame(payload: bytes = b"") -> bytes:
    length = len(payload)
    if length < 126:
        return bytes([0x8A, length]) + payload
    return struct.pack("!BBH", 0x8A, 126, length) + payload


def make_close_frame() -> bytes:
    return bytes([0x88, 0x00])


def get_trade_update_payload(target_day: str) -> dict:
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    trades = load_trades(target_day)
    s = summarize(trades)
    now_str = datetime.now(IST).strftime("%d %b %Y, %H:%M:%S IST")

    return {
        "type": "trade_update",
        "day": target_day,
        "updated_at": now_str,
        "trades_count": len(trades),
        "open_count": s["open"],
        "net_pnl": s["net"],
        "trades": [
            {
                "symbol": t.get("symbol"),
                "direction": t.get("direction"),
                "ltp": t.get("ltp"),
                "entry": t.get("entry"),
                "price_change": t.get("price_change"),
                "price_change_pct": t.get("price_change_pct"),
                "trail_sl": t.get("trail_sl"),
                "pnl": t.get("pnl"),
                "r_multiple": t.get("r_multiple"),
                "status": t.get("status"),
                "trailing": t.get("trailing"),
                "order_id": t.get("order_id", ""),
                "exit_order_id": t.get("exit_order_id", ""),
            }
            for t in trades
        ],
        "html": {
            "active_banner": active_trades_banner(trades),
            "trade_table": trade_table(trades),
            "day_cards": day_cards_html(s, live=(target_day == today_str)),
            "pnl_chart": bar_chart([(t["symbol"], t["pnl"]) for t in trades]),
        },
    }


def broadcast_trade_update(day: str | None = None) -> None:
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    target_day = day or today_str
    try:
        payload = get_trade_update_payload(target_day)
        frame = make_ws_frame(json.dumps(payload))
    except Exception:
        return

    with _CLIENTS_LOCK:
        dead = []
        for sock, client_day in list(_WS_CLIENTS.items()):
            if client_day == target_day:
                try:
                    sock.sendall(frame)
                except Exception:
                    dead.append(sock)
        for d in dead:
            _WS_CLIENTS.pop(d, None)


def _trade_watcher():
    last_mtimes: dict[str, float] = {}
    last_broadcast_ts: dict[str, float] = {}
    while True:
        try:
            time.sleep(0.5)
            now = time.time()
            today_str = datetime.now(IST).strftime("%Y-%m-%d")
            with _CLIENTS_LOCK:
                client_days = set(_WS_CLIENTS.values())
                days_to_check = client_days | {today_str}

            for d in days_to_check:
                trades_file = DATA / d / "trades.csv"
                force_periodic = (d in client_days) and (now - last_broadcast_ts.get(d, 0.0) >= 1.5)
                mtime = None
                if trades_file.exists():
                    try:
                        mtime = trades_file.stat().st_mtime
                    except Exception:
                        mtime = None
                if (mtime is not None and mtime != last_mtimes.get(d, 0.0)) or force_periodic:
                    if mtime is not None:
                        last_mtimes[d] = mtime
                    broadcast_trade_update(d)
                    last_broadcast_ts[d] = now
        except Exception:
            pass


def start_watcher():
    global _WATCHER_STARTED
    if not _WATCHER_STARTED:
        _WATCHER_STARTED = True
        threading.Thread(target=_trade_watcher, daemon=True, name="dashboard-ws-watcher").start()


def render(requested_day: str | None = None) -> str:
    today = datetime.now(IST).strftime("%Y-%m-%d")
    days = list_days()
    day = requested_day if requested_day and DATE_RE.match(requested_day) else today

    trades = load_trades(day)
    s = summarize(trades)
    hist = history()
    h = hist["stats"]

    has_open = any(t.get("status") == "OPEN" for t in trades)
    live = (day == today) or has_open

    day_cards = day_cards_html(s, live)
    pf = "n/a" if h["profit_factor"] is None else f'{h["profit_factor"]:.2f}'
    all_cards = "".join([
        card("Total P&L", inr(h["net"]), f'over {h["days"]} day(s)', tone(h["net"])),
        card("Win rate (all trades)", pct(h["win_rate"]), f'{h["wins"]} won · {h["losses"]} lost'),
        card("Winning days", f'{h["winning_days"]} / {h["days"]}', f'avg day {inr(h["avg_day"])}',
             tone(h["avg_day"])),
        card("Profit factor", pf, "gross profit ÷ gross loss"),
        card("Max drawdown", inr(h["max_drawdown"]), "peak to trough, daily", "neg" if h["max_drawdown"] else ""),
    ])

    recent = sorted(set(days[-14:] + [today]), reverse=True)
    nav = "".join(f'<a href="?date={d}" class="{"on" if d == day else ""}">'
                  f'{"Today" if d == today else d}</a>' for d in recent)

    movers = small_table(_read_rows(DATA / day / "movers.csv"),
                         [("symbol", "Stock"), ("direction", "Side"), ("change_pct", "Change %"),
                          ("range_pct", "5-min range %")])
    skipped = small_table(_read_rows(DATA / day / "skipped.csv"),
                          [("symbol", "Stock"), ("reason", "Why it was skipped")])

    refresh = ""
    now = datetime.now(IST).strftime("%d %b %Y, %H:%M:%S IST")
    refresh_note = " · WebSocket live streaming" if live else ""
    ws_script = WS_SCRIPT if live else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">{refresh}
<title>F&amp;O Momentum - Paper Dashboard</title><style>{CSS}</style></head><body><main data-day="{escape(day)}">
<header><h1>F&amp;O Momentum Dashboard <span class="badge">PAPER ONLY</span></h1>
<span class="muted"><span id="updated-time-text">Updated {escape(now)}</span>{refresh_note} <span id="ws-badge" class="badge"></span></span></header>
<nav>{nav}</nav>

<h2>{escape("Today" if live else day)} ({escape(day)})</h2>
<div class="grid" id="day-cards-container">{day_cards}</div>

<div id="active-trades-container">{active_trades_banner(trades)}</div>

<h2>Trades: entry and exit</h2>
<div id="trades-table-container">{trade_table(trades)}</div>

<div class="two"><div id="pnl-chart-container"><h2>P&amp;L per trade</h2>{bar_chart([(t["symbol"], t["pnl"]) for t in trades])}</div>
<div><h2>Selected movers</h2>{movers}<h2>Skipped trades</h2>{skipped}</div></div>

<h2>All days</h2>
<div class="grid">{all_cards}</div>
<div class="two"><div><h2>Cumulative P&amp;L</h2>{line_chart(hist["cumulative"])}</div>
<div><h2>Daily P&amp;L (last 30 days)</h2>{bar_chart([(day[5:], v) for day, v in hist["daily"][-30:]])}</div></div>

<footer>Simulated results only; no order is ever sent. Fills are assumed at the candle open and exits at the
exact stop price, so real trading would differ (slippage, spreads). Win rate counts closed trades only.</footer>
</main>{ws_script}</body></html>"""


# ------------------------------------------------------------------------ server
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _write_body(self, body: bytes) -> None:
        try:
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True

    def do_GET(self):                                       # noqa: N802 (stdlib name)
        url = urlparse(self.path)
        if url.path == "/ws":
            upgrade = self.headers.get("Upgrade", "").lower()
            if "websocket" in upgrade:
                self.handle_websocket(url)
                return
            self.send_error(400, "Bad Request: Expected WebSocket Upgrade")
            return
        if url.path == "/api/trades":
            day = parse_qs(url.query).get("date", [None])[0] or datetime.now(IST).strftime("%Y-%m-%d")
            payload = get_trade_update_payload(day)
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self._write_body(body)
            return
        if url.path != "/":
            self.send_error(404)
            return
        day = parse_qs(url.query).get("date", [None])[0]
        body = render(day).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self._write_body(body)

    def log_message(self, *args):                           # keep the console quiet
        pass

    def handle_websocket(self, url):
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self.send_error(400, "Missing Sec-WebSocket-Key")
            return
        accept_val = base64.b64encode(hashlib.sha1((key.strip() + WS_GUID).encode("utf-8")).digest()).decode("utf-8")
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept_val)
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True

        sock = self.connection
        target_day = parse_qs(url.query).get("date", [None])[0] or datetime.now(IST).strftime("%Y-%m-%d")
        with _CLIENTS_LOCK:
            _WS_CLIENTS[sock] = target_day

        def _recv_exact(n):
            buf = b""
            while len(buf) < n:
                chunk = sock.recv(n - len(buf))
                if not chunk:
                    return None
                buf += chunk
            return buf

        # Send initial data immediately
        try:
            init_payload = get_trade_update_payload(target_day)
            sock.sendall(make_ws_frame(json.dumps(init_payload)))
        except Exception:
            with _CLIENTS_LOCK:
                _WS_CLIENTS.pop(sock, None)
            return

        # Keep reading frames until disconnect or close
        try:
            while True:
                b1b2 = _recv_exact(2)
                if not b1b2 or len(b1b2) < 2:
                    break
                b1, b2 = b1b2[0], b1b2[1]
                opcode = b1 & 0x0F
                if opcode == 8:  # Close frame
                    try:
                        sock.sendall(make_close_frame())
                    except Exception:
                        pass
                    break
                payload_len = b2 & 0x7F
                if payload_len == 126:
                    raw_len = _recv_exact(2)
                    if not raw_len:
                        break
                    payload_len = struct.unpack("!H", raw_len)[0]
                elif payload_len == 127:
                    raw_len = _recv_exact(8)
                    if not raw_len:
                        break
                    payload_len = struct.unpack("!Q", raw_len)[0]
                is_masked = (b2 & 0x80) != 0
                mask = _recv_exact(4) if is_masked else b""
                if is_masked and not mask:
                    break
                payload = _recv_exact(payload_len) if payload_len > 0 else b""
                if payload_len > 0 and payload is None:
                    break
                if opcode == 9:  # Ping
                    try:
                        sock.sendall(make_pong_frame(payload))
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            with _CLIENTS_LOCK:
                _WS_CLIENTS.pop(sock, None)
            try:
                sock.close()
            except Exception:
                pass


def make_server(host: str = "127.0.0.1", port: int = 8501) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), Handler)


def serve(host: str = "127.0.0.1", port: int = 8501) -> None:
    start_watcher()
    server = make_server(host, port)
    print(f"Dashboard running at http://{host}:{port}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Dashboard stopped.")


def start_in_background(host: str = "127.0.0.1", port: int = 8501) -> ThreadingHTTPServer:
    start_watcher()
    server = make_server(host, port)
    threading.Thread(target=server.serve_forever, daemon=True, name="dashboard").start()
    return server
