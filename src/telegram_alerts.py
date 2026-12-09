import requests
import os
from datetime import datetime
import pytz                                        # ← CHANGE 1: Added for IST
from dotenv import load_dotenv

load_dotenv()

# ← CHANGE 1: IST timezone helper — fixes UTC showing in GitHub Actions
IST_TZ = pytz.timezone('Asia/Kolkata')

def _now_ist():
    return datetime.now(IST_TZ).strftime("%d-%b-%Y | %I:%M %p IST")

def send_message(text):
    token   = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("[Telegram] Credentials missing — skipping alert")
        return
    url     = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id"   : chat_id,
        "text"      : text,
        "parse_mode": "HTML"
    }
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        print(f"[Telegram] Failed to send message: {e}")

# ← CHANGE 2: Added spot_price=0.0 parameter
def send_entry_alert(symbol, strike, option_type, entry_price, lot_size, signal, sl, target, capital_used, expiry, spot_price=0.0):
    now              = _now_ist()                  # ← CHANGE 1: was datetime.now().strftime(...)
    points_to_sl     = round(entry_price - sl, 2)
    points_to_target = round(target - entry_price, 2)
    spot_str         = f"₹{spot_price:,.2f}" if spot_price > 0 else "N/A"  # ← CHANGE 2
    text = (
        f"🟢 <b>TRADE ENTERED — KRONOS BOT</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 Symbol        : {symbol} {strike} {option_type}\n"
        f"📅 Date/Time     : {now}\n"
        f"📊 Signal        : {signal}\n"
        f"📦 Expiry        : {expiry}\n"
        f"🏦 Nifty Spot    : {spot_str}\n"           # ← CHANGE 2: spot price line added
        f"💰 Entry Price   : ₹{entry_price}\n"
        f"📦 Lot Size      : {lot_size} qty\n"
        f"💵 Capital Used  : ₹{capital_used}\n"
        f"🛑 Stop Loss     : ₹{sl} ({points_to_sl} pts below entry)\n"
        f"🎯 Target        : ₹{target} ({points_to_target} pts above entry)\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ PAPER TRADE — No real money"
    )
    send_message(text)

# ← CHANGE 2: Added spot_price=0.0 parameter
def send_exit_alert(symbol, strike, option_type, entry_price, exit_price, lot_size, exit_reason, charges, expiry, spot_price=0.0):
    now       = _now_ist()                         # ← CHANGE 1: was datetime.now().strftime(...)
    points    = round(exit_price - entry_price, 2)
    gross_pnl = round(points * lot_size, 2)
    net_pnl   = round(gross_pnl - charges, 2)
    spot_str  = f"₹{spot_price:,.2f}" if spot_price > 0 else "N/A"  # ← CHANGE 2
    if exit_reason == "TARGET_HIT":
        reason_str = "✅ TARGET HIT"
        emoji      = "🟢"
    elif exit_reason == "SL_HIT":
        reason_str = "❌ STOP LOSS HIT"
        emoji      = "🔴"
    elif exit_reason == "TRAILING_SL_HIT":         # ← CHANGE 3: new trailing SL reason
        reason_str = "🔒 TRAILING SL HIT (₹1,000 locked)"
        emoji      = "🟠"
    else:
        reason_str = "⏰ 15:15 SQUARE-OFF"
        emoji      = "🟡"
    sign = "+" if points >= 0 else ""
    text = (
        f"{emoji} <b>TRADE CLOSED — KRONOS BOT</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 Symbol        : {symbol} {strike} {option_type}\n"
        f"📅 Exit Time     : {now}\n"
        f"📦 Expiry        : {expiry}\n"
        f"📊 Exit Reason   : {reason_str}\n"
        f"🏦 Nifty Spot    : {spot_str}\n"           # ← CHANGE 2: spot price line added
        f"💰 Entry Price   : ₹{entry_price}\n"
        f"💰 Exit Price    : ₹{exit_price}\n"
        f"📍 Points        : {sign}{points} pts\n"
        f"💹 Gross P&L     : {sign}₹{gross_pnl}\n"
        f"💸 Charges       : -₹{charges}\n"
        f"{'✅' if net_pnl >= 0 else '❌'} Net P&L       : {sign}₹{net_pnl}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ PAPER TRADE — No real money"
    )
    send_message(text)

# ← CHANGE 2: Added spot_price=0.0 parameter
def send_mtm_alert(symbol, strike, option_type, entry_price, current_ltp, lot_size, net_pnl_rs, charges, expiry, spot_price=0.0):
    now         = _now_ist()                       # ← CHANGE 1: was datetime.now().strftime(...)
    points      = round(current_ltp - entry_price, 2)
    gross_pnl   = round(points * lot_size, 2)
    spot_str    = f"₹{spot_price:,.2f}" if spot_price > 0 else "N/A"  # ← CHANGE 2
    sign        = "+" if points >= 0 else ""
    text = (
        f"💰 <b>PROFIT ALERT — KRONOS BOT</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 Symbol        : {symbol} {strike} {option_type}\n"
        f"📅 Time          : {now}\n"
        f"📦 Expiry        : {expiry}\n"
        f"🏦 Nifty Spot    : {spot_str}\n"           # ← CHANGE 2: spot price line added
        f"─────────────────────────\n"
        f"💰 Entry Price   : ₹{entry_price}\n"
        f"📈 Current LTP   : ₹{current_ltp}\n"
        f"📍 Points Gained : {sign}{points} pts\n"
        f"💹 Gross P&L     : {sign}₹{gross_pnl}\n"
        f"💸 Charges       : -₹{charges}\n"
        f"✅ Net P&L       : +₹{net_pnl_rs}\n"
        f"─────────────────────────\n"
        f"🔒 SL now locked at entry — Trade still OPEN\n"  # ← CHANGE 3: updated text
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ PAPER TRADE — No real money"
    )
    send_message(text)

def send_eod_summary(trades: list):
    today         = datetime.now(IST_TZ).strftime("%d-%b-%Y")  # ← CHANGE 1: IST fix
    total         = len(trades)
    winners       = [t for t in trades if t["net_pnl"] >= 0]
    losers        = [t for t in trades if t["net_pnl"] < 0]
    win_rate      = round((len(winners) / total * 100), 1) if total > 0 else 0
    gross_pnl     = round(sum(t["gross_pnl"] for t in trades), 2)
    total_charges = round(sum(t["charges"]   for t in trades), 2)
    net_pnl       = round(sum(t["net_pnl"]   for t in trades), 2)
    total_points  = round(sum(t["points"]    for t in trades), 2)
    best          = max(trades, key=lambda t: t["net_pnl"]) if trades else None
    worst         = min(trades, key=lambda t: t["net_pnl"]) if trades else None
    sign          = "+" if net_pnl      >= 0 else ""
    pts_sign      = "+" if total_points >= 0 else ""
    text = (
        f"📊 <b>EOD SUMMARY — KRONOS BOT</b>\n"
        f"📅 Date: {today}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📈 Total Trades  : {total}\n"
        f"✅ Winners       : {len(winners)}\n"
        f"❌ Losers        : {len(losers)}\n"
        f"🎯 Win Rate      : {win_rate}%\n"
        f"📍 Total Points  : {pts_sign}{total_points} pts\n"
        f"─────────────────────────\n"
        f"💰 Gross P&L     : {sign}₹{gross_pnl}\n"
        f"💸 Total Charges : -₹{total_charges}\n"
        f"{'✅' if net_pnl >= 0 else '❌'} Net P&L       : {sign}₹{net_pnl}\n"
        f"─────────────────────────\n"
    )
    if best:
        text += f"🏆 Best Trade    : {best['symbol']} {sign}₹{best['net_pnl']}\n"
    if worst:
        text += f"💀 Worst Trade   : {worst['symbol']} ₹{worst['net_pnl']}\n"
    text += (
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ PAPER TRADE — No real money"
    )
    send_message(text)

def send_test_alert():
    now  = _now_ist()                              # ← CHANGE 1: was datetime.now().strftime(...)
    text = (
        f"✅ <b>KRONOS BOT — TEST ALERT</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📅 Time          : {now}\n"
        f"🔗 Connection    : SUCCESSFUL\n"
        f"📱 Telegram      : WORKING ✅\n"
        f"🤖 Bot           : READY\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ PAPER TRADE — No real money"
    )
    send_message(text)
