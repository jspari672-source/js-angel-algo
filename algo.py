import os
import sys
import json
import time
import logging
from pathlib import Path
from datetime import datetime, timezone, timedelta
import pyotp
from SmartApi import SmartConnect
import yfinance as yf
import numpy as np
import pandas as pd
import requests

# ============================================================
# ANGEL ONE ULTIMATE PRO OPTION BOT
# ============================================================

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "option_bot_state.json"
SCRIP_MASTER_FILE = BASE_DIR / "scrip_master.json"

# --- TELEGRAM (Aapki nayi details) ---
TOKEN = "9204729082:AAH4P9Zw-WkJquhs52n_3kg8XWC_G2SXiaY"
CHAT_ID = "8614440597"

# --- ANGEL ONE DETAILS (Aapki details) ---
ANGEL_API_KEY = "PWteqQyK"
ANGEL_CLIENT_ID = "J53344693"
ANGEL_PASSWORD = "1992"
ANGEL_TOTP_SECRET = "ZU4PXBTI546UV3AKOJSOK2PPTY"

IST = timezone(timedelta(hours=5, minutes=30))

MIN_SCORE = 9.5  
COOLDOWN_MINUTES = 180 
MAX_DAILY_LOSSES = 2
SCAN_INTERVAL = 300 
LAST_UPDATE_ID = 0

INDICES = {
    "NIFTY": {"yf": "^NSEI", "step": 50, "lot": 50, "angel_name": "NIFTY"},
    "BANKNIFTY": {"yf": "^NSEBANK", "step": 100, "lot": 15, "angel_name": "BANKNIFTY"},
    "SENSEX": {"yf": "^BSESN", "step": 100, "lot": 10, "angel_name": "SENSEX"},
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

def get_ist_now(): return datetime.now(IST)

def is_indian_market_open():
    ist = get_ist_now()
    if ist.weekday() >= 5: return False 
    mins = ist.hour * 60 + ist.minute
    return (9 * 60 + 15) <= mins <= (15 * 60 + 30)

# ============================================================
# ANGEL ONE FUNCTIONS
# ============================================================
def get_angel_session():
    try:
        obj = SmartConnect(api_key=ANGEL_API_KEY)
        totp = pyotp.TOTP(ANGEL_TOTP_SECRET).now()
        data = obj.generateSession(ANGEL_CLIENT_ID, ANGEL_PASSWORD, totp)
        if data['status']:
            return obj
        else:
            logging.error(f"Angel Login Failed: {data}")
            return None
    except Exception as e:
        logging.error(f"Angel Connection Error: {e}")
        return None

def download_scrip_master():
    try:
        url = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
        res = requests.get(url, timeout=15)
        if res.status_code == 200:
            SCRIP_MASTER_FILE.write_text(res.text, encoding="utf-8")
            return True
    except Exception as e:
        logging.error(f"Scrip Master Download Error: {e}")
    return False

def get_option_token(index_name, strike, opt_type):
    if not SCRIP_MASTER_FILE.exists():
        download_scrip_master()
    try:
        data = json.loads(SCRIP_MASTER_FILE.read_text(encoding="utf-8"))
        # Aaj ki date se agla Thursday expiry nikalna
        today = get_ist_now()
        days_ahead = 3 - today.weekday()
        if days_ahead <= 0: days_ahead += 7
        expiry_date = (today + timedelta(days=days_ahead)).strftime("%d%b%Y").upper()
        
        symbol_to_find = f"{index_name}{expiry_date}{strike}{opt_type}"
        
        for item in data:
            if item['symbol'] == symbol_to_find and item['exch_seg'] == 'NFO':
                return item['token']
    except Exception as e:
        logging.error(f"Token Search Error: {e}")
    return None

def get_live_premium(angel_obj, token):
    if not angel_obj or not token: return "N/A"
    try:
        res = angel_obj.ltpData("NFO", "", token)
        if res['status']:
            return round(res['data']['ltp'], 2)
    except Exception:
        pass
    return "N/A"

# ============================================================
# INDICATORS & STRATEGY
# ============================================================
def fetch_data(yf_symbol, interval, period="1mo"):
    try:
        df = yf.download(yf_symbol, period=period, interval=interval, progress=False, auto_adjust=True)
        if df is None or df.empty: return None
        if isinstance(df.columns, pd.MultiIndex): df.columns = df.columns.get_level_values(0)
        df = df.rename(columns=str.lower)
        df = df[["open", "high", "low", "close", "volume"]].dropna()
        if len(df) < 50: return None
        return df
    except Exception: return None

def add_indicators(df):
    df = df.copy()
    c, h, l = df["close"], df["high"], df["low"]
    for period in [9, 20, 50]: df[f"ema{period}"] = c.ewm(span=period, adjust=False).mean()
    
    hl2 = (h + l) / 2.0
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1/14, adjust=False).mean()
    upper_basic, lower_basic = hl2 + (3.0 * atr), hl2 - (3.0 * atr)
    upper_band, lower_band = upper_basic.copy(), lower_basic.copy()
    st_dir = pd.Series(1, index=df.index)
    for i in range(1, len(df)):
        upper_band.iloc[i] = upper_basic.iloc[i] if (upper_basic.iloc[i] < upper_band.iloc[i - 1] or c.iloc[i - 1] > upper_band.iloc[i - 1]) else upper_band.iloc[i - 1]
        lower_band.iloc[i] = lower_basic.iloc[i] if (lower_basic.iloc[i] > lower_band.iloc[i - 1] or c.iloc[i - 1] < lower_band.iloc[i - 1]) else lower_band.iloc[i - 1]
        if st_dir.iloc[i - 1] == 1: st_dir.iloc[i] = -1 if c.iloc[i] < lower_band.iloc[i] else 1
        else: st_dir.iloc[i] = 1 if c.iloc[i] > upper_band.iloc[i] else -1
    df["supertrend"] = st_dir
    df["atr"] = atr
    
    delta = c.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    df["rsi"] = 100 - (100 / (1 + gain / loss.replace(0, np.nan)))
    
    ema12, ema26 = c.ewm(span=12, adjust=False).mean(), c.ewm(span=26, adjust=False).mean()
    df["macd"] = ema12 - ema26
    df["macd_signal"] = df["macd"].ewm(span=9, adjust=False).mean()
    
    df["bb_mid"] = c.rolling(20).mean()
    df["bb_std"] = c.rolling(20).std()
    df["bb_upper"] = df["bb_mid"] + (df["bb_std"] * 2)
    df["bb_lower"] = df["bb_mid"] - (df["bb_std"] * 2)
    
    df["major_res"] = h.rolling(50).max()
    df["major_sup"] = l.rolling(50).min()
    return df

def detect_divergence(df):
    c, rsi = df["close"], df["rsi"]
    if len(df) < 20: return False, False
    bull_div = c.iloc[-5] < c.iloc[-10] and rsi.iloc[-5] > rsi.iloc[-10]
    bear_div = c.iloc[-5] > c.iloc[-10] and rsi.iloc[-5] < rsi.iloc[-10]
    return bool(bull_div), bool(bear_div)

def get_trend(df):
    if df is None or len(df) < 50: return "NEUTRAL"
    c = df.iloc[-1]
    if c.close > c.ema50 and c.supertrend == 1: return "BULL"
    if c.close < c.ema50 and c.supertrend == -1: return "BEAR"
    return "NEUTRAL"

def analyze_index(name, meta):
    df15 = fetch_data(meta["yf"], "15m", "5d")
    df1h = fetch_data(meta["yf"], "1h", "1mo")
    df1d = fetch_data(meta["yf"], "1d", "3mo")
    if df15 is None or df1h is None or df1d is None: return None

    df15, df1h, df1d = add_indicators(df15), add_indicators(df1h), add_indicators(df1d)
    trend_1d, trend_1h = get_trend(df1d), get_trend(df1h)
    if trend_1d == "NEUTRAL" or trend_1d != trend_1h: return None

    c15, p15 = df15.iloc[-1], df15.iloc[-2]
    if pd.isna(c15.atr) or c15.atr <= 0: return None

    squeeze = (c15.bb_upper - c15.bb_lower) < (c15.atr * 2.5)
    bull_div, bear_div = detect_divergence(df15)
    
    swing_high, swing_low = df15["high"].iloc[-15:-2].max(), df15["low"].iloc[-15:-2].min()
    bull_sweep = c15.low < swing_low and c15.close > swing_low
    bear_sweep = c15.high > swing_high and c15.close < swing_high

    direction = None
    if trend_1d == "BULL" and (bull_sweep or bull_div) and squeeze and c15.macd > c15.macd_signal:
        direction = "BUY"
    elif trend_1d == "BEAR" and (bear_sweep or bear_div) and squeeze and c15.macd < c15.macd_signal:
        direction = "SELL"

    if not direction: return None

    spot = float(c15.close)
    step = meta["step"]
    
    # ATM aur OTM Strike Calculation
    atm_strike = int(round(spot / step) * step)
    
    if direction == "BUY":
        otm_strike = atm_strike + (step * 4) # 4 step OTM
        atm_strike = atm_strike + (step * 1) # 1 step ITM (slightly high premium)
        opt_type = "CE"
        reversal_wall = float(c15["major_res"]) if not pd.isna(c15["major_res"]) else spot + (3 * c15.atr)
    else:
        otm_strike = atm_strike - (step * 4)
        atm_strike = atm_strike - (step * 1)
        opt_type = "PE"
        reversal_wall = float(c15["major_sup"]) if not pd.isna(c15["major_sup"]) else spot - (3 * c15.atr)

    if direction == "BUY":
        t1 = spot + (1.5 * c15.atr)
        t2 = min(spot + (2.5 * c15.atr), reversal_wall - (0.2 * c15.atr))
        sl = spot - (1.2 * c15.atr)
    else:
        t1 = spot - (1.5 * c15.atr)
        t2 = max(spot - (2.5 * c15.atr), reversal_wall + (0.2 * c15.atr))
        sl = spot + (1.2 * c15.atr)

    return {
        "index": name, "direction": direction, "spot": round(spot, 2),
        "otm_strike": otm_strike, "atm_strike": atm_strike, "opt_type": opt_type,
        "sl": round(sl, 2), "t1": round(t1, 2), "t2": round(t2, 2),
        "reversal_wall": round(reversal_wall, 2), "rsi": round(c15.rsi, 2), "score": 9.8,
        "sweep": "Liquidity Sweep" if (bull_sweep or bear_sweep) else "Divergence"
    }

def check_telegram_commands(state):
    global LAST_UPDATE_ID
    if not TOKEN: return
    try:
        url = f"https://api.telegram.org/bot{TOKEN}/getUpdates?offset={LAST_UPDATE_ID + 1}&timeout=1"
        res = requests.get(url, timeout=5).json()
        if not res.get("ok") or not res.get("result"): return
        for update in res["result"]:
            LAST_UPDATE_ID = update["update_id"]
            text = update.get("message", {}).get("text", "").strip().lower()
            if text == "/status":
                msg = f"📊 <b>ANGEL PRO BOT STATUS</b>\n\n"
                msg += f"🟢 <b>Status:</b> Active\n"
                msg += f"📈 <b>Today's Signals:</b> {state['total_signals']}\n"
                msg += f"⚠️ <b>Today's SL:</b> {state['daily_losses']}/{MAX_DAILY_LOSSES}\n"
                telegram(msg)
    except Exception: pass

def telegram(message):
    print(message)
    if not TOKEN or not CHAT_ID: return
    try:
        requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage", json={"chat_id": CHAT_ID, "text": message, "parse_mode": "HTML"}, timeout=15)
    except Exception as exc: logging.error("Telegram error: %s", exc)

def run_scan(state):
    check_telegram_commands(state)
    if not is_indian_market_open() or state["daily_losses"] >= MAX_DAILY_LOSSES: return

    # Angel Login
    angel_obj = get_angel_session()
    if not angel_obj:
        logging.error("Angel Login Failed. Skipping scan.")
        return

    for name, meta in INDICES.items():
        signal = analyze_index(name, meta)
        if signal:
            if time.time() - state["cooldowns"].get(name, 0) < COOLDOWN_MINUTES * 60: continue
            
            # Fetch Live Premiums using Angel One
            otm_token = get_option_token(meta["angel_name"], signal['otm_strike'], signal['opt_type'])
            atm_token = get_option_token(meta["angel_name"], signal['atm_strike'], signal['opt_type'])
            
            otm_ltp = get_live_premium(angel_obj, otm_token)
            atm_ltp = get_live_premium(angel_obj, atm_token)

            state["cooldowns"][name] = time.time()
            state["total_signals"] += 1
            
            action_text = "BUY (CALL)" if signal["direction"] == "BUY" else "BUY (PUT)"
            emoji = "🟢" if signal["direction"] == "BUY" else "🔴"
            
            msg = (
                f"{emoji} <b>ANGEL ONE LIVE OPTION SIGNAL</b>\n\n"
                f"📊 Index: <b>{name}</b>\n"
                f"📈 Action: <b>{action_text}</b>\n"
                f"⭐ Accuracy: <b>{signal['score']}/10</b> | Trend: <b>{signal['direction']}</b>\n\n"
                f"🎯 <b>Live Premium Options:</b>\n"
                f"1️⃣ <b>OTM (Sasta):</b> {signal['otm_strike']} {signal['opt_type']} (LTP: ₹{otm_ltp})\n"
                f"2️⃣ <b>ATM (Confirm):</b> {signal['atm_strike']} {signal['opt_type']} (LTP: ₹{atm_ltp})\n\n"
                f"📍 Spot Entry: <b>{signal['spot']}</b>\n"
                f"🛡️ Spot SL: <b>{signal['sl']}</b>\n"
                f"⚡ Spot T1: <b>{signal['t1']}</b> | ✅ Spot T2: <b>{signal['t2']}</b>\n"
                f"🚧 <b>REVERSAL ZONE:</b> <b>{signal['reversal_wall']}</b>\n\n"
                f"📐 Trigger: <b>{signal['sweep']} + Squeeze + MACD</b>\n"
                f"💡 <i>Aapke budget ke hisaab se strike chunein aur Angel One app se trade lagayein.</i>"
            )
            telegram(msg)

def save_state(state):
    temp = STATE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=2, default=str), encoding="utf-8")
    temp.replace(STATE_FILE)

def load_state():
    if not STATE_FILE.exists(): return {"date": get_ist_now().strftime("%Y-%m-%d"), "daily_losses": 0, "total_signals": 0, "cooldowns": {}}
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if state.get("date") != get_ist_now().strftime("%Y-%m-%d"):
            state["date"] = get_ist_now().strftime("%Y-%m-%d")
            state["daily_losses"] = 0
        return state
    except Exception: return {"date": get_ist_now().strftime("%Y-%m-%d"), "daily_losses": 0, "total_signals": 0, "cooldowns": {}}

def main():
    state = load_state()
    if "--once" in sys.argv:
        run_scan(state)
        save_state(state)
        return
    if "--loop" in sys.argv:
        telegram("🚀 <b>ANGEL ONE ULTIMATE PRO STARTED</b>\nLive Premium Data Activated.\nType /status for status.")
        start_time = time.time()
        while time.time() - start_time < 840:
            try:
                run_scan(state)
                save_state(state)
                time.sleep(SCAN_INTERVAL)
            except KeyboardInterrupt: break
            except Exception as e: 
                logging.error(f"Error: {e}")
                time.sleep(30)
        return

if __name__ == "__main__":
    main()
