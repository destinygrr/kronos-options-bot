"""
Paper trader — live loop that runs during market hours.
Every 60 seconds:
  1. Fetch latest bars (history + today's intraday) for all enabled instruments.
  2. Run Kronos forecast → signal → option recommendation.
  3. Log simulated trade to SQLite (no real orders placed).
  4. Send desktop notification on new signal.
  5. Mark open positions to market — exit if SL or target hit.
     Also fires a Telegram alert if unrealised net P&L crosses ₹1,000.
  6. Square off all positions by 15:15 IST.
Run:
    python -m src.paper_trader
    python -m src.paper_trader --symbols NIFTY BANKNIFTY
"""
from __future__ import annotations
import argparse
import json
import logging
import time
from datetime import datetime, time as dtime
import pandas as pd
from src.broker.base import BrokerInterface
from src.costs import trade_result
from src.data_fetcher import DataFetcher
from src.data_cleaner import clean, is_expiry_day
from src.forecaster import KronosForecaster
from src.signal_engine import SignalEngine
from src.options_mapper import OptionsMapper
from src.utils import get_broker, load_config, now_ist, is_market_open, is_event_day
from src.db import init_db, get_conn
from src.telegram_alerts import (
    send_entry_alert,
    send_exit_alert,
    send_eod_summary,
    send_mtm_alert,
)
logger = logging.getLogger(__name__)
LOOP_INTERVAL_S  = 60      # Check every 60 seconds
SL_PCT           = 0.20    # Exit if LTP drops 20% below entry
TARGET_PCT       = 0.40    # Exit if LTP rises 40% above entry
MTM_ALERT_RS     = 1000.0  # Fire Telegram alert when net P&L crosses ₹1,000
def notify(title: str, message: str) -> None:
    try:
        from plyer import notification
        notification.notify(title=title, message=message, timeout=10)
    except Exception:
        pass
class PaperTrader:
    def __init__(
        self,
        broker: BrokerInterface,
        symbols: list[str],
        config_path: str = "config.yaml",
        db_path: str = "data/kronos_options.db",
    ):
        self.broker     = broker
        self.symbols    = symbols
        self.cfg        = load_config(config_path)
        self.db_path    = db_path
        self.fetcher    = DataFetcher(broker, config_path)
        self.forecaster = KronosForecaster(config_path, db_path)
        self.signal_eng = SignalEngine(config_path, db_path)
        self.mapper     = OptionsMapper(broker, config_path, db_path)
        init_db(db_path)
        pt_cfg = self.cfg.get("paper_trading", {})
        self.max_open  = pt_cfg.get("max_open_positions", 3)
        self.lots      = pt_cfg.get("lots", 1)
        self.notify_on = pt_cfg.get("notify_on_signal", True)
        tc = self.cfg.get("trading", {})
        sq_h, sq_m = [int(x) for x in tc.get("square_off_time", "15:15").split(":")]
        self.sq_off_time    = dtime(sq_h, sq_m)
        self.no_trade_until = dtime(9, 15 + tc.get("no_trade_open_mins", 5))
        self._open_positions: dict[str, dict] = {}
        self._expiry_cache:   dict[str, tuple] = {}
        # ── VWAP: cache for Nifty Futures instrument key ───────────────
        self._nifty_futures_key: str | None = None
        self._abandon_stale_rows()
    def _abandon_stale_rows(self) -> None:
        with get_conn(self.db_path) as conn:
            n = conn.execute(
                "UPDATE paper_trades SET status='ABANDONED', exit_reason='RESTART' WHERE status='OPEN'"
            ).rowcount
        if n:
            logger.warning("Marked %d OPEN paper trade(s) from a previous run as ABANDONED.", n)
    # ── CHANGE 2: New helper — fetch Nifty spot price ─────────────────
    def _get_spot_price(self, symbol: str) -> float:
        """Fetch current index spot price using correct Upstox index keys.
        Returns 0.0 if unavailable."""
        _INDEX_KEYS = {
            "NIFTY"    : "NSE_INDEX|Nifty 50",
            "BANKNIFTY": "NSE_INDEX|Nifty Bank",
            "SENSEX"   : "BSE_INDEX|SENSEX",
        }
        try:
            inst_key = _INDEX_KEYS.get(symbol)
            if not inst_key:
                return 0.0
            quote = self.broker.get_live_quote(inst_key)
            return float(quote["ltp"]) if quote.get("ltp") else 0.0
        except Exception:
            return 0.0
    # ── VWAP helpers ───────────────────────────────────────────────────
    def _get_nifty_futures_key_cached(self) -> str:
        """Fetch Nifty Futures instrument key once per session and cache it.
        Auto-refreshes on next bot restart after monthly rollover."""
        if self._nifty_futures_key is None:
            self._nifty_futures_key = self.broker.get_nifty_futures_key()
        return self._nifty_futures_key

    def _calculate_vwap(self, df: pd.DataFrame) -> float:
        """Anchor VWAP from 9:15 AM today using the given DataFrame.
        df must have IST tz-aware DatetimeIndex and columns: high, low, close, volume.
        Raises ValueError if no volume data is available."""
        today = df.index[-1].date()
        today_df = df[df.index.date == today].copy()
        if today_df.empty or today_df["volume"].sum() == 0:
            raise ValueError("No volume data available for VWAP calculation.")
        tp = (today_df["high"] + today_df["low"] + today_df["close"]) / 3
        return float((tp * today_df["volume"]).sum() / today_df["volume"].sum())

    def _vwap_layers_pass(self, symbol: str, signal: dict, forecast: dict) -> bool:
        """Two-layer VWAP filter using Nifty Futures bars (index has zero volume).
        Layer 1 — Kronos sample path endpoints vs Futures VWAP:
            CE: at least 65% of 20 endpoints must be above VWAP.
            PE: at most 35% of 20 endpoints must be above VWAP.
        Layer 2 — Last closed 5-min and 15-min futures candle vs VWAP:
            CE: both candles must close above VWAP.
            PE: both candles must close below VWAP.
        Returns True (allow trade) on any data error so bot never hard-stops."""
        option_type = "CE" if signal["signal"] in ("BULLISH", "STRONG_BULLISH") else "PE"
        try:
            futures_key = self._get_nifty_futures_key_cached()

            # Fetch Nifty Futures 1-min bars — used for VWAP + candle closes
            fut_1m = self.broker.get_intraday_candles(futures_key, "1minute")
            if fut_1m.empty or fut_1m["volume"].sum() == 0:
                logger.warning("%s: VWAP filter: no futures bars — allowing trade.", symbol)
                return True

            vwap = self._calculate_vwap(fut_1m)

            # ── Layer 1: Kronos endpoints vs VWAP ─────────────────────
            endpoints       = forecast["sample_paths"][:, -1]
            prob_above_vwap = float((endpoints > vwap).mean())
            if option_type == "CE":
                layer1_pass = prob_above_vwap >= 0.65
            else:
                layer1_pass = prob_above_vwap <= 0.35
            logger.info(
                "%s: VWAP Layer 1: vwap=%.2f prob_above=%.2f option=%s pass=%s",
                symbol, vwap, prob_above_vwap, option_type, layer1_pass,
            )
            if not layer1_pass:
                return False

            # ── Layer 2: last closed 5-min and 15-min candle vs VWAP ──
            # Resample 1-min futures to 5-min and 15-min using pandas
            def _resample(df: pd.DataFrame, rule: str) -> pd.DataFrame:
                return (
                    df.resample(rule, closed="left", label="left")
                    .agg({"open": "first", "high": "max",
                          "low": "min", "close": "last", "volume": "sum"})
                    .dropna(subset=["close"])
                )

            fut_5m  = _resample(fut_1m, "5min")
            fut_15m = _resample(fut_1m, "15min")

            if len(fut_5m) < 2 or len(fut_15m) < 2:
                logger.warning(
                    "%s: VWAP Layer 2: not enough resampled bars — allowing trade.", symbol
                )
                return True

            # iloc[-2] = last fully CLOSED candle (iloc[-1] is still forming)
            last_5m_close  = float(fut_5m["close"].iloc[-2])
            last_15m_close = float(fut_15m["close"].iloc[-2])

            if option_type == "CE":
                layer2_pass = (last_5m_close > vwap) and (last_15m_close > vwap)
            else:
                layer2_pass = (last_5m_close < vwap) and (last_15m_close < vwap)

            logger.info(
                "%s: VWAP Layer 2: 5m_close=%.2f 15m_close=%.2f vwap=%.2f pass=%s",
                symbol, last_5m_close, last_15m_close, vwap, layer2_pass,
            )
            if not layer2_pass:
                return False

            return True

        except Exception as e:
            logger.warning("%s: VWAP filter error (%s) — allowing trade.", symbol, e)
            return True

    # ── Main loop ──────────────────────────────────────────────────────
    def run(self) -> None:
        logger.info("Paper trader started for: %s", self.symbols)
        while True:
            now = now_ist()
            if not is_market_open(now):
                logger.debug("Market closed. Sleeping 60s.")
                time.sleep(60)
                continue
            try:
                self._tick(now)
            except Exception as e:
                logger.error("Tick error: %s", e, exc_info=True)
            logger.debug("Sleeping %ds until next check.", LOOP_INTERVAL_S)
            time.sleep(LOOP_INTERVAL_S)
    def _tick(self, now: datetime) -> None:
        t = now.time()
        if t >= self.sq_off_time:
            self._square_off_all(now)
            return
        self._mark_to_market(now)
        if t < self.no_trade_until:
            logger.debug("Waiting for market to settle (before %s).", self.no_trade_until)
            return
        if self.cfg["trading"].get("skip_event_days", True) and is_event_day(now.date(), self.cfg):
            logger.info("Event day — no new trades today.")
            return
        for symbol in self.symbols:
            if len(self._open_positions) >= self.max_open:
                break
            if symbol in self._open_positions:
                continue
            expiries = self._expiries(symbol, now)
            if (self.cfg["trading"].get("skip_expiry_day", True)
                    and is_expiry_day(now.date(), symbol, self.cfg, expiries)):
                logger.info("Skipping %s — expiry day.", symbol)
                continue
            self._process_symbol(symbol, now)
    def _expiries(self, symbol: str, now: datetime) -> list[str]:
        cached = self._expiry_cache.get(symbol)
        if cached and cached[0] == now.date():
            return cached[1]
        inst_key = self.cfg["instruments"][symbol]["upstox_key"]
        try:
            expiries = self.broker.get_expiries(inst_key)
        except Exception as e:
            logger.error("%s: could not fetch expiries: %s", symbol, e)
            expiries = []
        if expiries:
            self._expiry_cache[symbol] = (now.date(), expiries)
        return expiries
    def _process_symbol(self, symbol: str, now: datetime) -> None:
        lookback = self.cfg["kronos"]["lookback"]
        try:
            df_raw = self.fetcher.fetch_latest_bars(symbol, n_bars=lookback + 50)
            df     = clean(df_raw, symbol=symbol)
            if len(df) < 20:
                logger.warning("%s: not enough bars (%d).", symbol, len(df))
                return
            if df.index[-1].date() != now.date():
                logger.warning("%s: no bars from today yet.", symbol)
                return
            forecast = self.forecaster.forecast(symbol, df)
            signal   = self.signal_eng.generate(forecast)
            if signal["signal"] == "NEUTRAL":
                logger.info("%s: NEUTRAL — no trade.", symbol)
                return
            today_str = now.strftime("%Y-%m-%d")
            expiry = next((e for e in self._expiries(symbol, now) if e >= today_str), None)
            if not expiry:
                logger.warning("%s: no valid expiry found.", symbol)
                return
            inst_key = self.cfg["instruments"][symbol]["upstox_key"]
            try:
                chain = self.broker.get_option_chain(inst_key, expiry)
            except Exception:
                chain = pd.DataFrame()
            if chain.empty:
                logger.warning("%s: empty option chain for %s.", symbol, expiry)
                return
            signal["symbol"] = symbol
            rec = self.mapper.map(signal, expiry=expiry, option_chain=chain)
            if rec.get("strategy") == "NO_TRADE":
                return
            missing = [f"{l['strike']}{l['option_type']}" for l in rec["legs"] if not l.get("ltp")]
            if missing:
                logger.warning("%s: no LTP for %s — no trade.", symbol, ", ".join(missing))
                return
            # ── VWAP filter (2-layer) — must pass before opening position ──
            if not self._vwap_layers_pass(symbol, signal, forecast):
                logger.info("%s: VWAP filter blocked trade — skipping.", symbol)
                return
            self._open_paper_position(symbol, rec, signal, now)
        except Exception as e:
            logger.error("Error processing %s: %s", symbol, e, exc_info=True)
    # ── Position management ────────────────────────────────────────────
    @staticmethod
    def _net_premium(legs: list[dict], prices: list[float]) -> float:
        return sum(p if l["action"] == "BUY" else -p for l, p in zip(legs, prices))
    def _open_paper_position(self, symbol: str, rec: dict, signal: dict, now: datetime) -> None:
        legs          = rec.get("legs", [])
        entry_premium = self._net_premium(legs, [l["ltp"] for l in legs])
        legs_json     = json.dumps(legs)
        with get_conn(self.db_path) as conn:
            trade_id = conn.execute(
                """INSERT INTO paper_trades
                   (symbol, strategy, entry_time, status, legs, entry_total_premium)
                   VALUES (?,?,?,?,?,?)""",
                (symbol, rec["strategy"], now.isoformat(), "OPEN", legs_json, entry_premium),
            ).lastrowid
        self._open_positions[symbol] = {
            **rec,
            "trade_id":               trade_id,
            "entry_time":             now.isoformat(),
            "entry_premium":          entry_premium,
            "signal":                 signal["signal"],
            "confidence":             signal["confidence"],
            "mtm_alert_1000_sent":    False,
            # ── CHANGE 1: Trailing SL flags ───────────────────────────
            "trailing_sl_activated":  False,   # becomes True when ₹1,000 hit
            "trailing_sl_price":      None,    # set to entry_price when activated
        }
        msg = (f"{rec['strategy']} | confidence={signal['confidence']:.2f} | "
               f"max_loss=₹{rec.get('max_loss_rs', 0):.0f}")
        logger.info("PAPER TRADE OPEN: %s %s", symbol, msg)
        if self.notify_on:
            notify(f"New Signal: {symbol}", msg)
        # ── Telegram Entry Alert ───────────────────────────────────────
        try:
            inst        = self.cfg["instruments"][symbol]
            lot_size    = inst.get("lot_size", 65)
            leg0        = legs[0]
            ep          = leg0["ltp"]
            sl          = round(ep * (1 - SL_PCT), 2)
            target      = round(ep * (1 + TARGET_PCT), 2)
            capital     = round(ep * lot_size, 2)
            spot_price  = self._get_spot_price(symbol)
            send_entry_alert(
                symbol       = symbol,
                strike       = leg0["strike"],
                option_type  = leg0["option_type"],
                entry_price  = ep,
                lot_size     = lot_size,
                signal       = signal["signal"],
                sl           = sl,
                target       = target,
                capital_used = capital,
                expiry       = rec.get("expiry", ""),
                spot_price   = spot_price,
            )
        except Exception as e:
            logger.warning("Telegram entry alert failed: %s", e)
    def _square_off_all(self, now: datetime) -> None:
        if not self._open_positions:
            return
        logger.info("Squaring off %d position(s) at %s.",
                    len(self._open_positions), now.strftime("%H:%M"))
        for symbol in list(self._open_positions.keys()):
            self._close_position(symbol, now, reason="SQUARE_OFF")
        # ── Telegram EOD Summary ───────────────────────────────────────
        try:
            today_str = now.strftime("%Y-%m-%d")
            with get_conn(self.db_path) as conn:
                rows = conn.execute(
                    """SELECT symbol, strategy,
                              entry_total_premium, exit_total_premium,
                              raw_pnl_rs, charges_rs, net_pnl_rs
                       FROM paper_trades
                       WHERE status='CLOSED'
                         AND date(entry_time)=?""",
                    (today_str,)
                ).fetchall()
            trades_summary = []
            for r in rows:
                entry_p = r[2] or 0
                exit_p  = r[3] or 0
                points  = round(exit_p - entry_p, 2)
                trades_summary.append({
                    "symbol"   : f"{r[0]} {r[1]}",
                    "points"   : points,
                    "gross_pnl": round(r[4] or 0, 2),
                    "charges"  : round(r[5] or 0, 2),
                    "net_pnl"  : round(r[6] or 0, 2),
                })
            if trades_summary:
                send_eod_summary(trades_summary)
        except Exception as e:
            logger.warning("Telegram EOD summary failed: %s", e)
    def _result(self, symbol: str, pos: dict, exit_prices: list[float]) -> dict:
        inst   = self.cfg["instruments"][symbol]
        priced = [
            {"action": l["action"], "lots": l.get("lots", 1),
             "entry_price": l["ltp"], "exit_price": p}
            for l, p in zip(pos["legs"], exit_prices)
        ]
        return trade_result(priced, inst["lot_size"], self.cfg, inst.get("exchange", "NSE"))
    def _close_position(self, symbol: str, now: datetime, reason: str = "SIGNAL_EXIT") -> dict:
        pos = self._open_positions.pop(symbol, None)
        if not pos:
            return {}
        exit_prices  = self._fetch_leg_ltps(symbol, pos["legs"], pos["expiry"])
        exit_premium = self._net_premium(pos["legs"], exit_prices)
        res          = self._result(symbol, pos, exit_prices)
        logger.info("PAPER TRADE CLOSE: %s %s | exit_prem=%.2f | net_pnl=₹%.0f | reason=%s",
                    symbol, pos["strategy"], exit_premium, res["net_pnl_rs"], reason)
        with get_conn(self.db_path) as conn:
            conn.execute(
                """UPDATE paper_trades SET
                   exit_time=?, status='CLOSED', exit_total_premium=?,
                   raw_pnl_rs=?, charges_rs=?, net_pnl_rs=?, exit_reason=?
                   WHERE id=?""",
                (now.isoformat(), exit_premium, res["raw_pnl_rs"], res["charges_rs"],
                 res["net_pnl_rs"], reason, pos["trade_id"]),
            )
        # ── Telegram Exit Alert ────────────────────────────────────────
        try:
            inst        = self.cfg["instruments"][symbol]
            lot_size    = inst.get("lot_size", 65)
            leg0        = pos["legs"][0]
            spot_price  = self._get_spot_price(symbol)
            send_exit_alert(
                symbol      = symbol,
                strike      = leg0["strike"],
                option_type = leg0["option_type"],
                entry_price = leg0["ltp"],
                exit_price  = exit_prices[0],
                lot_size    = lot_size,
                exit_reason = reason,
                charges     = round(res["charges_rs"], 2),
                expiry      = pos.get("expiry", ""),
                spot_price  = spot_price,
            )
        except Exception as e:
            logger.warning("Telegram exit alert failed: %s", e)
        return res
    def _fetch_leg_ltps(self, symbol: str, legs: list[dict], expiry: str) -> list[float]:
        inst_key = self.cfg["instruments"][symbol]["upstox_key"]
        try:
            chain = self.broker.get_option_chain(inst_key, expiry)
        except Exception:
            chain = pd.DataFrame()
        prices = []
        for leg in legs:
            col = f"{leg['option_type']}_ltp"
            ltp = None
            if not chain.empty and col in chain.columns:
                row = chain[chain["strike"] == leg["strike"]]
                if not row.empty and pd.notna(row[col].iloc[0]) and float(row[col].iloc[0]) > 0:
                    ltp = float(row[col].iloc[0])
            if ltp is None:
                logger.warning("%s: no live price for %s%s — using entry price",
                               symbol, leg["strike"], leg["option_type"])
                ltp = leg["ltp"]
            prices.append(ltp)
        return prices
    # ── Mark to market: SL/Target exit + ₹1,000 profit alert ─────────
    def _mark_to_market(self, now: datetime) -> None:
        for symbol in list(self._open_positions.keys()):
            pos = self._open_positions.get(symbol)
            if not pos:
                continue
            try:
                prices  = self._fetch_leg_ltps(symbol, pos["legs"], pos["expiry"])
                res     = self._result(symbol, pos, prices)
                net_pnl = res["net_pnl_rs"]
                logger.info("MTM %s %s: unrealised net P&L = ₹%.0f (after costs)",
                            symbol, pos["strategy"], net_pnl)
                # ── ₹1,000+ Profit Alert + Trailing SL activation ─────
                if (
                    net_pnl >= MTM_ALERT_RS
                    and not pos.get("mtm_alert_1000_sent", False)
                ):
                    try:
                        inst       = self.cfg["instruments"][symbol]
                        lot_size   = inst.get("lot_size", 65)
                        leg0       = pos["legs"][0]
                        spot_price = self._get_spot_price(symbol)
                        send_mtm_alert(
                            symbol      = symbol,
                            strike      = leg0["strike"],
                            option_type = leg0["option_type"],
                            entry_price = leg0["ltp"],
                            current_ltp = prices[0],
                            lot_size    = lot_size,
                            net_pnl_rs  = round(net_pnl, 2),
                            charges     = round(res["charges_rs"], 2),
                            expiry      = pos.get("expiry", ""),
                            spot_price  = spot_price,
                        )
                        self._open_positions[symbol]["mtm_alert_1000_sent"] = True
                        # ── CHANGE 1: Activate trailing SL at entry price
                        entry_price = pos["legs"][0]["ltp"]
                        self._open_positions[symbol]["trailing_sl_activated"] = True
                        self._open_positions[symbol]["trailing_sl_price"]     = entry_price
                        logger.info(
                            "%s: ₹1,000+ hit — trailing SL activated at entry ₹%.2f",
                            symbol, entry_price
                        )
                    except Exception as e:
                        logger.warning("Telegram MTM alert failed: %s", e)
                # ── SL / Target exit (single-leg BUY only) ────────────
                if len(pos["legs"]) == 1:
                    entry_price  = pos["legs"][0]["ltp"]
                    current_ltp  = prices[0]
                    target_price = round(entry_price * (1 + TARGET_PCT), 2)
                    # ── CHANGE 1: Use trailing SL if activated, else fixed SL
                    if pos.get("trailing_sl_activated", False):
                        sl_price   = pos["trailing_sl_price"]
                        sl_reason  = "TRAILING_SL_HIT"
                    else:
                        sl_price   = round(entry_price * (1 - SL_PCT), 2)
                        sl_reason  = "SL_HIT"
                    if current_ltp <= sl_price:
                        logger.info("%s: %s — LTP %.2f ≤ SL %.2f — closing.",
                                    symbol, sl_reason, current_ltp, sl_price)
                        self._close_position(symbol, now, reason=sl_reason)
                    elif current_ltp >= target_price:
                        logger.info("%s: TARGET HIT — LTP %.2f ≥ Target %.2f — closing.",
                                    symbol, current_ltp, target_price)
                        self._close_position(symbol, now, reason="TARGET_HIT")
            except Exception as e:
                logger.debug("MTM failed for %s: %s", symbol, e)
# ── CLI entry point ────────────────────────────────────────────────────
def main():
    from src.utils import setup_logging
    setup_logging("paper_trader")
    parser = argparse.ArgumentParser(description="Kronos Options Paper Trader")
    parser.add_argument("--symbols", nargs="+", default=["NIFTY", "BANKNIFTY", "SENSEX"])
    args    = parser.parse_args()
    broker  = get_broker()
    enabled = [s for s in args.symbols
               if load_config()["instruments"].get(s, {}).get("enabled", False)]
    if not enabled:
        logger.error("No enabled symbols found in config.")
        return
    trader = PaperTrader(broker=broker, symbols=enabled)
    trader.run()
if __name__ == "__main__":
    main()
