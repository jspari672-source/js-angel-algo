import os
import json
import time
import datetime as dt
import numpy as np
import pandas as pd
import yfinance as yf
import requests

# ==============================================================================
# JS OPTIONS PRO BOT v5 (PURE LIVE MARKET SCANNER - NO ANGEL LOGIN REQUIRED)
# Indices: NIFTY & BANKNIFTY | EMA 9/15 + SR Channel + MACD + Fixed Supertrend
# Auto ₹6–₹10 Strike Finder | ₹6 -> ₹10 / ₹12 / ₹15 Targets | Risk Management
# ==============================================================================
CFG = {
    "telegram_token": os.getenv("TELEGRAM_TOKEN", "9204729082:AAH4P9Zw-WkJquhs52n_3kg8XWC_G2SXiaY").strip(),
    "telegram_chat_id": os.getenv("TELEGRAM_CHAT_ID", "8614440597").strip(),
    "min_adx": 16.5,             # Sideways market block (Theta decay se bachav)
    "cooldown_minutes": 30,      # Same index par 30 min cooldown
    "state_file": "angel_state_v2.json",
}

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

INDICES = {
    "NIFTY": {
        "spot_name": "Nifty 50",
        "yf_ticker": "^NSEI",
        "step": 50,
        "lot_size": 75,
        "otm_steps": 6,   # ₹6–₹10 premium zone (~300 pts OTM)
    },
    "BANKNIFTY": {
        "spot_name": "Nifty Bank",
        "yf_ticker": "^NSEBANK",
        "step": 100,
        "lot_size": 30,
        "otm_steps": 7,   # ₹6–₹10 premium zone (~700 pts OTM)
    },
}


def now_ist():
    return dt.datetime.now(IST).replace(tzinfo=None)


def is_market_open():
    n = now_ist()
    if n.weekday() >= 5:  # Saturday / Sunday band
        return False
    t = n.hour * 60 + n.minute
    return (9 * 60 + 18) <= t <= (15 * 60 + 25)


def notify(msg):
    print(f"[{now_ist():%d-%b %I:%M %p}] {msg}\n")
    try:
        requests.post(
            f"https://api.telegram.org/bot{CFG['telegram_token']}/sendMessage",
            json={"chat_id": CFG["telegram_chat_id"], "text": msg, "parse_mode": "HTML"},
            timeout=12,
        )
    except Exception as e:
        print("Telegram error:", e)


def load_state():
    default = {"cooldowns": {}, "hb": 0, "init": False}
    if os.path.exists(CFG["state_file"]):
        try:
            with open(CFG["state_file"]) as f:
                return {**default, **json.load(f)}
        except Exception:
            pass
    return default


def save_state(state):
    with open(CFG["state_file"], "w") as f:
        json.dump(state, f, indent=2)


# ==============================================================================
# INDICATORS: EMA 9/15/50 + MACD + RSI + ADX + FIXED SUPERTREND
# ==============================================================================
def add_indicators(df):
    c, h, l = df["Close"], df["High"], df["Low"]

    df["ema9"] = c.ewm(span=9, adjust=False).mean()
    df["ema15"] = c.ewm(span=15, adjust=False).mean()
    df["ema50"] = c.ewm(span=50, adjust=False).mean()

    ema12 = c.ewm(span=12, adjust=False).mean()
    ema26 = c.ewm(span=26, adjust=False).mean()
    df["macd_hist"] = (ema12 - ema26) - (ema12 - ema26).ewm(span=9, adjust=False).mean()

    delta = c.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    df["rsi"] = 100 - (100 / (1 + gain / loss.replace(0, 1e-9)))

    tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1/14, adjust=False).mean()

    up = h.diff()
    dn = -l.diff()
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    pdi = 100 * pd.Series(pdm, index=df.index).ewm(alpha=1/14, adjust=False).mean() / df["atr"].replace(0, 1e-9)
    mdi = 100 * pd.Series(mdm, index=df.index).ewm(alpha=1/14, adjust=False).mean() / df["atr"].replace(0, 1e-9)
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, 1e-9)
    df["adx"] = dx.ewm(alpha=1/14, adjust=False).mean()

    # Fixed Supertrend (10, 3)
    atr10 = tr.ewm(alpha=1/10, adjust=False).mean()
    hl2 = (h + l) / 2.0
    ub = (hl2 + 3.0 * atr10).values.copy()
    lb = (hl2 - 3.0 * atr10).values.copy()
    close_vals = c.values
    st_dir = np.ones(len(df), dtype=int)

    for i in range(1, len(df)):
        if close_vals[i - 1] > lb[i - 1]:
            lb[i] = max(lb[i], lb[i - 1])
        if close_vals[i - 1] < ub[i - 1]:
            ub[i] = min(ub[i], ub[i - 1])

        if close_vals[i] > ub[i - 1]:
            st_dir[i] = 1
        elif close_vals[i] < lb[i - 1]:
            st_dir[i] = -1
        else:
            st_dir[i] = st_dir[i - 1]

    df["supertrend"] = st_dir
    return df


# ==============================================================================
# LIVE NSE INDEX SCANNER (NIFTY & BANKNIFTY)
# ==============================================================================
def analyze_index(idx_name, meta):
    try:
        df = yf.download(meta["yf_ticker"], period="5d", interval="5m", progress=False)
        if df is None or df.empty:
            return None
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        df = df[["Open", "High", "Low", "Close"]].dropna()
    except Exception as e:
        print(f"{idx_name} fetch error:", e)
        return None

    if len(df) < 60:
        return None

    df = add_indicators(df.copy())
    curr = df.iloc[-2]          # Last closed 5m candle
    recent_3 = df.iloc[-4:-1]   # 3-Candle Catch-Up window
    sr_zone = df.iloc[-12:-2]   # SR Channel (10)

    res_top = float(sr_zone["High"].max())
    sup_bot = float(sr_zone["Low"].min())
    swing_low = float(df["Low"].iloc[-15:-2].min())
    swing_high = float(df["High"].iloc[-15:-2].max())

    price = float(curr["Close"])
    ema9, ema15, ema50 = float(curr["ema9"]), float(curr["ema15"]), float(curr["ema50"])
    rsi = float(curr["rsi"]) if not pd.isna(curr["rsi"]) else 50.0
    adx = float(curr["adx"]) if not pd.isna(curr["adx"]) else 15.0
    atr = float(curr["atr"]) if not pd.isna(curr["atr"]) else 20.0
    st = int(curr["supertrend"])
    macd_h = float(curr["macd_hist"]) if not pd.isna(curr["macd_hist"]) else 0.0

    # Sideways market block (Theta decay se bachav)
    if adx < CFG["min_adx"]:
        return None

    bull_cross = (recent_3["ema9"] <= recent_3["ema15"]).any() and (ema9 > ema15)
    bear_cross = (recent_3["ema9"] >= recent_3["ema15"]).any() and (ema9 < ema15)
    res_break = price > res_top
    sup_break = price < sup_bot

    side = None
    triggers = []
    score = 0

    # SMART BALANCED BUY CALL (CE)
    if (ema9 > ema15) and (bull_cross or res_break) and (macd_h > 0) and (46 <= rsi <= 76):
        if (st == 1) or (price > ema50):
            side = "BUY CALL"
            if res_break:
                triggers.append("SR Breakout 🚀")
            if bull_cross:
                triggers.append("EMA 9/15 Bullish Cross ⚡")
            spot_sl = round(min(swing_low, sup_bot) - (0.5 * atr), 1)
            spot_t1 = round(price + (1.5 * atr), 1)
            spot_t2 = round(price + (2.5 * atr), 1)
            score = int(min(100, 75 + (adx - 16) + (8 if st == 1 and price > ema50 else 0)))

    # SMART BALANCED BUY PUT (PE)
    elif (ema9 < ema15) and (bear_cross or sup_break) and (macd_h < 0) and (24 <= rsi <= 54):
        if (st == -1) or (price < ema50):
            side = "BUY PUT"
            if sup_break:
                triggers.append("SR Breakdown 📉")
            if bear_cross:
                triggers.append("EMA 9/15 Bearish Cross ⚡")
            spot_sl = round(max(swing_high, res_top) + (0.5 * atr), 1)
            spot_t1 = round(price - (1.5 * atr), 1)
            spot_t2 = round(price - (2.5 * atr), 1)
            score = int(min(100, 75 + (adx - 16) + (8 if st == -1 and price < ema50 else 0)))

    if not side:
        return None

    opt_type = "CE" if side == "BUY CALL" else "PE"
    step = meta["step"]
    atm = round(price / step) * step
    offset = meta["otm_steps"] * step
    strike_price = int(atm + offset) if opt_type == "CE" else int(atm - offset)

    return {
        "index": idx_name,
        "signal": side,
        "opt_type": opt_type,
        "strike_symbol": f"{idx_name} {strike_price} {opt_type}",
        "spot": round(price, 1),
        "spot_sl": spot_sl,
        "spot_t1": spot_t1,
        "spot_t2": spot_t2,
        "ema9": round(ema9, 1),
        "ema15": round(ema15, 1),
        "adx": round(adx, 1),
        "rsi": round(rsi, 1),
        "score": score,
        "triggers": " + ".join(triggers),
        "lot_size": meta["lot_size"],
    }


def main():
    state = load_state()
    now_ts = time.time()

    if not state["init"]:
        state["init"] = True
        notify("🚀 <b>JS Options Pro Bot v5 Active!</b> (Nifty & BankNifty | ₹6–₹10 Setup + Risk Engine)")

    if not is_market_open():
        print("Market abhi band hai (Mon-Fri 9:18 AM - 3:25 PM IST chalega).")
        save_state(state)
        return

    best_setup = None
    for idx_name, meta in INDICES.items():
        if (now_ts - state.get("cooldowns", {}).get(idx_name, 0)) < (CFG["cooldown_minutes"] * 60):
            continue
        setup = analyze_index(idx_name, meta)
        if setup and (best_setup is None or setup["score"] > best_setup["score"]):
            best_setup = setup
        time.sleep(0.3)

    if best_setup:
        state.setdefault("cooldowns", {})[best_setup["index"]] = now_ts
        lot_qty = best_setup["lot_size"]

        # ₹6–₹10 Low-Premium Reference Math (e.g. ₹6 Entry)
        ref_entry = 6.0
        ref_sl = 3.5       # -2.5 pts
        ref_t1 = 10.0      # +4.0 pts (+66%)
        ref_t2 = 12.0      # +6.0 pts (+100% Double)
        ref_t3 = 15.0      # +9.0 pts (+150% Jackpot)

        cap_1lot = int(ref_entry * lot_qty)
        risk_1lot = int((ref_entry - ref_sl) * lot_qty)
        t1_prof = int((ref_t1 - ref_entry) * lot_qty)
        t2_prof = int((ref_t2 - ref_entry) * lot_qty)

        msg = (
            f"🔥 <b>JS OPTIONS PRO SIGNAL: {best_setup['index']} ({best_setup['signal']})</b>\n"
            f"⭐ <b>Setup Score:</b> {best_setup['score']}/100\n"
            f"⚡ <b>Trigger:</b> {best_setup['triggers']}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📌 <b>Suggested Strike:</b> <b>{best_setup['strike_symbol']}</b> (ya ₹6–₹10 wala strike)\n"
            f"🟢 <b>BUY ENTRY:</b> <b>₹6.0 – ₹10.0</b>\n"
            f"🛑 <b>Anti-Hunt SL:</b> <b>-2.5 Points</b> (e.g. ₹6 ➡️ ₹3.5)\n"
            f"🎯 <b>Target 1:</b> <b>+4.0 Points</b> (e.g. ₹6 ➡️ <b>₹10.0</b>)\n"
            f"🎯 <b>Target 2:</b> <b>+6.0 Points</b> (e.g. ₹6 ➡️ <b>₹12.0</b> 🚀)\n"
            f"🏆 <b>Target 3:</b> <b>+9.0 Points</b> (e.g. ₹6 ➡️ <b>₹15.0</b> 🔥)\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📊 <b>Index Spot:</b> {best_setup['spot']} (Spot SL: {best_setup['spot_sl']} | Spot T1: {best_setup['spot_t1']})\n"
            f"📈 <b>Tech:</b> EMA9 {best_setup['ema9']} | EMA15 {best_setup['ema15']} | ADX {best_setup['adx']} | RSI {best_setup['rsi']}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🛡️ <b>RISK MANAGEMENT (1 Lot = {lot_qty} Qty @ ₹6):</b>\n"
            f"• <b>1 Lot Capital:</b> ~₹{cap_1lot} | <b>Max Risk:</b> ~₹{risk_1lot}\n"
            f"• <b>Expected Profit:</b> T1: +₹{t1_prof} | T2: +₹{t2_prof}\n"
            f"• <b>Pro Rule:</b> ₹10 (T1) hit hote hi 50% book karein & SL Entry (Cost) par lagayein. Saste option ko 45 min se zyada hold na karein."
        )
        notify(msg)

    if now_ts - state["hb"] > 3 * 3600:
        state["hb"] = now_ts
        notify(f"✅ <b>JS Options Pro Bot Active</b> ({now_ist():%I:%M %p IST}) | Scanning Nifty & BankNifty (₹6–₹10 Setup)")

    save_state(state)


if __name__ == "__main__":
    main()
