"""Run-once scheduler: `python run.py daemon`.

Every trading day, in IST:
    08:55  re-authenticate with INDMoney / active broker (`python run.py login`)
    09:00  refresh the F&O universe
    09:20  scan + select movers (live snapshot at 09:20:05)
    09:20  paper-trade the movers' ATM options, refreshing every minute
    15:00  force-exit, write the day's summary, sleep until tomorrow

Tokens renew themselves when INDMONEY_MPIN + INDMONEY_TOTP_SECRET are set (see auth.py). .env is
re-read on every attempt, so any change you make while it runs is picked up.
"""

from __future__ import annotations

import csv
import logging
import time as _time
from datetime import date, datetime, time, timedelta
from logging.handlers import RotatingFileHandler

import auth
import run
from settings import ROOT, load_settings
from strategy import IST, MARKET_OPEN

log = logging.getLogger("scanner")

LOGIN_AT = time(8, 55)             # 08:55 AM IST daily re-authentication
UNIVERSE_AT = time(9, 0)
SCAN_AT = time(9, 20, 5)           # default 5m live-snapshot time; overridden per TIMEFRAME
SCAN_RETRY_UNTIL = time(11, 0)     # late scans fall back to historical candles
RETRY_PAUSE = 60                   # seconds between retries


def scan_time_for(timeframe_minutes: int) -> time:
    """Return the IST scan time (5s after the 09:15 opening candle closes)."""
    return (datetime.combine(date.today(), MARKET_OPEN) + timedelta(minutes=timeframe_minutes, seconds=5)).time()


def now_ist() -> datetime:
    return datetime.now(IST)


def setup_logging() -> None:
    (ROOT / "data").mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    for handler in (logging.StreamHandler(),
                    RotatingFileHandler(ROOT / "data" / "scanner.log",
                                        maxBytes=1_000_000, backupCount=3, encoding="utf-8")):
        handler.setFormatter(fmt)
        log.addHandler(handler)
    log.setLevel(logging.INFO)


# ----------------------------------------------------------------------- calendar
def load_holidays() -> set[date]:
    path = ROOT / "holidays.txt"
    days: set[date] = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.split("#")[0].strip()
            if line:
                try:
                    days.add(date.fromisoformat(line))
                except ValueError:
                    log.warning("holidays.txt: ignoring bad line %r", line)
    return days


def is_trading_day(day: date, holidays: set[date]) -> bool:
    return day.weekday() < 5 and day not in holidays


# ------------------------------------------------------------------------ helpers
def sleep_until(target: datetime) -> None:
    """Sleep in short slices so Ctrl+C works and PC sleep/wake doesn't confuse us."""
    while True:
        remaining = (target - now_ist()).total_seconds()
        if remaining <= 0:
            return
        _time.sleep(min(remaining, 30))


def at(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, tzinfo=IST)


def attempt(label: str, fn, until: time, run_once_if_past: bool = False):
    """Run fn(cfg) until it succeeds or `until` passes. Settings are re-read each
    try (so a fixed .env/token is picked up). Returns (ok, result)."""
    first_try = True
    while first_try or now_ist().time() < until:
        if not (now_ist().time() < until):
            if not (first_try and run_once_if_past):
                break
        first_try = False
        try:
            return True, fn(load_settings())
        except run.NoMarketData:
            raise
        except (Exception, SystemExit) as err:           # SystemExit: run.py's friendly stops
            log.error("%s failed: %s - retrying in %ds", label, err, RETRY_PAUSE)
            if "401" in str(err) or "403" in str(err) or "unauthorized" in str(err).lower():
                s = load_settings()
                bname = "ICICI Direct" if (s and s.active_broker in ("icici", "icicidirect")) else "INDMoney"
                log.error("Authentication problem detected (401 Unauthorized). Attempting to login again with %s...", bname)
                try:
                    if s:
                        auth.ensure_login(s, interactive=False, force_refresh=True)
                        log.info("Successfully logged in again with %s.", bname)
                except Exception as login_err:
                    log.error("Re-login failed: %s", login_err)
            _time.sleep(RETRY_PAUSE)
    log.error("%s: gave up (retry window closed)", label)
    return False, None


def write_summary(day: date, positions: list) -> None:
    path = ROOT / "data" / "daily_summary.csv"
    path.parent.mkdir(exist_ok=True)
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        if new:
            writer.writerow(["date", "trades", "wins", "losses", "net_pnl"])
        writer.writerow([day.isoformat(), len(positions),
                         sum(p.pnl > 0 for p in positions),
                         sum(p.pnl < 0 for p in positions),
                         round(sum(p.pnl for p in positions), 2)])


# ---------------------------------------------------------------------- one day
def process_day(day: date) -> None:
    # 08:55 AM IST: Re-authenticate before market opens
    if now_ist().time() < LOGIN_AT:
        sleep_until(at(day, LOGIN_AT))

    log.info("%s: 08:55 IST - performing daily re-authentication (running login)...", day)
    cfg = load_settings()
    bname = "ICICI Direct" if (cfg and cfg.active_broker in ("icici", "icicidirect")) else "INDMoney"
    try:
        if cfg:
            run.cmd_login(cfg)
            log.info("%s: 08:55 IST %s daily re-authentication completed successfully.", day, bname)
    except Exception as err:
        log.error("%s: 08:55 IST re-authentication error: %s", day, err)

    sleep_until(at(day, UNIVERSE_AT))

    cfg = load_settings()
    log.info("%s: refreshing universe", day)
    uni_path = run.DATA / "universe.csv"
    fresh_today = False
    if uni_path.exists():
        try:
            mtime = datetime.fromtimestamp(uni_path.stat().st_mtime, IST).date()
            if mtime == day:
                with uni_path.open(encoding="utf-8") as fh:
                    rows = list(csv.DictReader(fh))
                    if not any(r.get("symbol") in ("BAJAJ", "NAM") or r.get("security_id") in ("74928", "115385") for r in rows):
                        fresh_today = True
        except Exception:
            pass

    attempt("universe", run.cmd_universe, until=time(9, 15) if fresh_today else SCAN_RETRY_UNTIL,
            run_once_if_past=not fresh_today)

    scan_at = scan_time_for(cfg.timeframe_minutes) if cfg else SCAN_AT
    log.info("%s: waiting until %s (%s TF) to scan", day, scan_at.strftime("%H:%M:%S"),
             cfg.timeframe_label if cfg else "5m")
    sleep_until(at(day, scan_at))
    if not run.load_movers():
        log.info("%s: scanning", day)
        try:
            ok, _ = attempt("scan", lambda c: run.cmd_scan(c, use_history=False), SCAN_RETRY_UNTIL)
        except run.NoMarketData as err:
            log.warning("%s: skipping day - %s", day, err)
            return
        if not ok:
            return

    if not run.load_movers():
        log.info("%s: no qualifying movers today - nothing to trade", day)
        return

    log.info("%s: %s trading (10s status check and 30s signal refresh until %s)", day, cfg.trading_mode, cfg.force_exit)
    ok, positions = attempt("trade", lambda c: run.cmd_trade(c, watch=True), cfg.force_exit)
    if ok:
        write_summary(day, positions)
        log.info("%s: done. Net P&L Rs %s", day, f"{sum(p.pnl for p in positions):,.0f}")


# ------------------------------------------------------------------------ forever
def run_forever() -> None:
    setup_logging()
    log.info("Scheduler started (paper only). Press Ctrl+C to stop.")
    cfg = load_settings()

    bname = "ICICI Direct" if cfg.active_broker in ("icici", "icicidirect") else "INDMoney"
    uid = cfg.icici_user_id if cfg.active_broker in ("icici", "icicidirect") else cfg.indmoney_client_id

    # Check for login access immediately on startup
    log.info("Checking %s login access...", bname)
    try:
        token, expiry, profile = auth.ensure_login(cfg, interactive=True)
        log.info("[✓] %s login access verified! (ID: %s, Expires: %s)",
                 bname, uid, expiry.strftime("%Y-%m-%d %H:%M:%S %Z") if expiry else "N/A")
    except Exception as err:
        log.error("%s login access check failed: %s", bname, err)
        if "401" in str(err) or "unauth" in str(err).lower():
            log.error("Authentication returned 401 Unauthorized for %s. Check .env or run `python run.py login`.", bname)

    finished: date | None = None
    try:
        while True:
            cfg, now = load_settings(), now_ist()
            today = now.date()
            day_over = now >= at(today, cfg.force_exit) + timedelta(minutes=2)

            if finished == today or day_over or not is_trading_day(today, load_holidays()):
                nxt = at(today + timedelta(days=1), LOGIN_AT)
                why = "already done" if finished == today else \
                    "market closed for today" if day_over else "weekend/holiday"
                log.info("%s - sleeping until %s", why, nxt.strftime("%a %d %b %H:%M"))
                sleep_until(nxt)
                continue

            try:
                process_day(today)
            except Exception:                    # never let one bad day kill the scheduler
                log.exception("unexpected error on %s", today)
            finished = today
    except KeyboardInterrupt:
        log.info("Stopped by user.")
