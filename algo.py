import os
import json
import time
import datetime as dt
import numpy as np
import pandas as pd
import requests
import pyotp
from SmartApi import SmartConnect

# ==============================================================================
# JS ANGEL ONE PRO OPTIONS BOT v3 (SMART BALANCED + ₹6–₹10 LOW-PREMIUM ENGINE)
# Indices: NIFTY & BANKNIFTY | EMA 9/15 + SR Channel + MACD + Fixed Supertrend
# Auto ₹6–₹10 Strike Finder | ₹6 -> ₹10 / ₹12 / ₹15 Point Targets | Auto Trail SL
# ==============================================================================
CFG = {
    "api_key": os.environ["ANGEL_API_KEY"],
    "client_id": os.environ["ANGEL_CLIENT_ID"],
    "pin": os.environ["ANGEL_PIN"],
    "totp_secret": os.environ["ANGEL_TOTP"],
    "telegram_token": os.getenv("TELEGRAM_TOKEN", "9204729082:AAH4P9Zw-WkJquhs52n_3kg8XWC_G2SXiaY").strip(),
    "telegram_chat_id": os.getenv("TELEGRAM_CHAT_ID", "8614440597").strip(),
    "min_premium": 5.5,          # Minimum ₹5.5 premium
    "max_premium": 10.5,         # Maximum ₹10.5 premium (₹6 se ₹10 sweet spot)
    "fallback_max_prem": 18.0,   # Agar week ke start mein ₹10 se kam na mile toh max ₹18
    "min_adx": 16.5,             # Sideways market block (Theta decay se bachav)
    "cooldown_minutes": 30,      # Same index par 30 min cooldown
    "state_file": "angel_state_v2.json",
}

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

INDICES = {
    "NIFTY": {
        "spot_name": "Nifty 50",
        "token": "99926000",
        "step": 50,
        "lot_size": 75,
    },
    "BANKNIFTY": {
        "spot_name": "Nifty Bank",
        "token": "99926009",
        "step": 100,
        "lot_size": 30,
    },
}


def now_ist():
    return dt.datetime.now(IST).replace(tzinfo=None)


def is_market_open():
    n = now_ist()
    if n.weekday() >= 5:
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
    default = {"active_trade": None, "cooldowns": {}, "hb": 0, "init": False}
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


def login_angel():
    api = SmartConnect(api_key=CFG["api_key"])
    totp = pyotp.TOTP(CFG["totp_secret"]).now()
    session = api.generateSession(CFG["client_id"], CFG["pin"], totp)
    if not session.get("status"):
        raise RuntimeError(f"Angel One Login Failed: {session.get('message')}")
    return api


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
# SMART BALANCED INDEX SIGNAL SCANNER (5-MIN & 15-MIN)
# ==============================================================================
def analyze_index(api, idx_name, meta):
    abhi = now_ist()
    to_date = abhi.strftime("%Y-%m-%d %H:%M")
    from_date = (abhi - dt.timedelta(days=5)).strftime("%Y-%m-%d 09:15")

    res = api.getCandleData({
        "exchange": "NSE",
        "symboltoken": meta["token"],
        "interval": "FIVE_MINUTE",
        "fromdate": from_date,
        "todate": to_date,
    })

    if not res.get("status") or not res.get("data"):
        return None

    df = pd.DataFrame(res["data"], columns=["Time", "Open", "High", "Low", "Close", "Volume"])
    for col in ["Open", "High", "Low", "Close"]:
        df[col] = df[col].astype(float)

    if len(df) < 60:
        return None

    df = add_indicators(df)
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

    # Sideways market mein sasta option Theta decay se galega, isliye ADX filter zaroori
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

    return {
        "index": idx_name,
        "signal": side,
        "opt_type": "CE" if side == "BUY CALL" else "PE",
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
        "step": meta["step"],
    }


# ==============================================================================
# ₹6 SE ₹10 LOW-PREMIUM OPTION STRIKE FINDER + POINT TARGET CALCULATOR
# ==============================================================================
def find_low_premium_option(api, idx_name, spot_ltp, opt_type, step):
    url = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
    instruments = requests.get(url, timeout=25).json()
    df = pd.DataFrame(instruments)

    opts = df[(df["name"] == idx_name) & (df["instrumenttype"] == "OPTIDX")].copy()
    opts["expiry_dt"] = pd.to_datetime(opts["expiry"], format="%d%b%Y", errors="coerce")
    today = pd.Timestamp(now_ist().date())
    nearest_expiry = opts[opts["expiry_dt"] >= today]["expiry_dt"].min()

    current_opts = opts[
        (opts["expiry_dt"] == nearest_expiry)
        & (opts["symbol"].str.endswith(opt_type))
    ].copy()
    current_opts["strike_real"] = current_opts["strike"].astype(float) / 100.0

    atm = round(spot_ltp / step) * step
    # CE ke liye ATM se upar ke 16 strikes, PE ke liye ATM se neeche ke 16 strikes check karein
    if opt_type == "CE":
        candidate_strikes = [atm + (i * step) for i in range(1, 17)]
    else:
        candidate_strikes = [atm - (i * step) for i in range(1, 17)]

    best_pick = None
    fallback_pick = None

    for st_price in candidate_strikes:
        match = current_opts[current_opts["strike_real"] == float(st_price)]
        if match.empty:
            continue
        row = match.iloc[0]
        try:
            time.sleep(0.35)
            ltp_res = api.ltpData("NFO", row["symbol"], row["token"])
            ltp = float(ltp_res["data"]["ltp"])
        except Exception:
            continue

        if ltp <= 1.5:
            break  # Bahut zyada far OTM ho gaya, aage check karne ki zaroorat nahi

        # Primary Target: ₹5.5 se ₹10.5 ke beech ka exact strike (₹6–₹10 sweet spot)
        if CFG["min_premium"] <= ltp <= CFG["max_premium"]:
            best_pick = {
                "symbol": row["symbol"],
                "token": row["token"],
                "strike": int(st_price),
                "type": opt_type,
                "ltp": round(ltp, 2),
                "expiry": nearest_expiry.strftime("%d-%b-%Y"),
            }
            # Agar ₹6.0 se ₹8.5 ke beech mil gaya toh best hai, turant lock karein
            if 6.0 <= ltp <= 8.5:
                break

        # Fallback: Agar ₹10 ke andar koi strike nahi bacha toh ₹18 tak sabse sasta strike
        elif CFG["max_premium"] < ltp <= CFG["fallback_max_prem"]:
            fallback_pick = {
                "symbol": row["symbol"],
                "token": row["token"],
                "strike": int(st_price),
                "type": opt_type,
                "ltp": round(ltp, 2),
                "expiry": nearest_expiry.strftime("%d-%b-%Y"),
            }

    return best_pick if best_pick else fallback_pick


# ==============================================================================
# REALISTIC POINT TARGETS (e.g. ₹6 -> ₹10 / ₹12 / ₹15) + ANTI-HUNT PREMIUM SL
# ==============================================================================
def calc_option_levels(entry):
    if entry <= 10.5:
        # ₹6–₹10 Hero-Zero / Momentum Scalping Targets
        sl = round(max(1.5, entry - 2.5), 1)       # ₹6 -> ₹3.5 SL
        t1 = round(entry + 4.0, 1)                 # ₹6 -> ₹10.0 (+4 pts / +66%)
        t2 = round(entry + 6.0, 1)                 # ₹6 -> ₹12.0 (+6 pts / +100% Double)
        t3 = round(entry + 9.0, 1)                 # ₹6 -> ₹15.0 (+9 pts / +150% Jackpot)
    else:
        # ₹10.5–₹18 Low-Premium Momentum Targets
        sl = round(entry * 0.65, 1)                # -35% SL
        t1 = round(entry + 5.0, 1)                 # +5 pts
        t2 = round(entry + 8.5, 1)                 # +8.5 pts
        t3 = round(entry + 13.0, 1)                # +13 pts
    return sl, t1, t2, t3


# ==============================================================================
# LIVE TRADE TRACKER WITH AUTO TRAILING STOP-LOSS (T1 HIT -> SL AT COST)
# ==============================================================================
def track_active_trade(api, state):
    trade = state.get("active_trade")
    if not trade:
        return

    try:
        ltp_res = api.ltpData("NFO", trade["symbol"], trade["token"])
        curr_ltp = round(float(ltp_res["data"]["ltp"]), 2)
    except Exception as e:
        print("Option LTP error:", e)
        return

    entry = trade["entry"]
    pts_gain = round(curr_ltp - entry, 2)

    # Target 3 (Jackpot) Hit
    if curr_ltp >= trade["t3"]:
        notify(
            f"🏆 <b>JACKPOT TARGET 3 HIT! | {trade['symbol']}</b>\n"
            f"Entry: ₹{entry} ➡️ Exit: <b>₹{curr_ltp}</b> (+{pts_gain} pts 🔥)\n"
            f"✅ Poora profit book karke position close karein!"
        )
        state["active_trade"] = None

    # Target 2 (Double) Hit
    elif curr_ltp >= trade["t2"] and not trade.get("t2_done"):
        trade["t2_done"] = True
        trade["sl"] = trade["t1"]  # SL ko T1 par trail kar dein
        notify(
            f"🚀 <b>TARGET 2 (100%+) HIT! | {trade['symbol']}</b>\n"
            f"Entry: ₹{entry} ➡️ Current: <b>₹{curr_ltp}</b> (+{pts_gain} pts)\n"
            f"🛡️ <b>Trailing SL ab ₹{trade['sl']} (Target 1)</b> par lock kar diya gaya hai!"
        )

    # Target 1 (₹6 -> ₹10) Hit -> SL Move to Entry Cost
    elif curr_ltp >= trade["t1"] and not trade.get("t1_done"):
        trade["t1_done"] = True
        trade["sl"] = entry  # Risk-Free Trade!
        notify(
            f"🎯 <b>TARGET 1 HIT! | {trade['symbol']}</b>\n"
            f"Entry: ₹{entry} ➡️ Current: <b>₹{curr_ltp}</b> (+{pts_gain} pts ✅)\n"
            f"📌 <b>50% Quantity Book Karein</b> aur bacha hua SL <b>Entry (₹{entry})</b> par lagayein (Ab Zero Loss Risk!)."
        )

    # Stop-Loss Hit
    elif curr_ltp <= trade["sl"]:
        status_label = "TRAILING SL (SAFE EXIT)" if trade.get("t1_done") else "STOP-LOSS HIT"
        notify(
            f"🛑 <b>{status_label} | {trade['symbol']}</b>\n"
            f"Entry: ₹{entry} ➡️ Exit: <b>₹{curr_ltp}</b> ({pts_gain} pts)\n"
            f"⚠️ Discipline follow karein — capital safe hai, agle setup ka wait karein."
        )
        state["active_trade"] = None

    # Intraday 3:15 PM Auto Exit
    elif now_ist().hour == 15 and now_ist().minute >= 15:
        notify(
            f"⏰ <b>INTRADAY TIME EXIT (3:15 PM) | {trade['symbol']}</b>\n"
            f"Entry: ₹{entry} ➡️ Current: <b>₹{curr_ltp}</b> ({pts_gain} pts)\n"
            f"📌 Overnight Theta decay se bachne ke liye abhi exit karein."
        )
        state["active_trade"] = None


# ==============================================================================
# MAIN BOT EXECUTION
# ==============================================================================
def main():
    state = load_state()
    now_ts = time.time()

    if not state["init"]:
        state["init"] = True
        notify("🚀 <b>JS Angel One Options Pro v3 Active!</b> (₹6–₹10 Low-Premium + Smart Balanced + Risk Engine)")

    if not is_market_open():
        print("Market abhi band hai (Mon-Fri 9:18 AM - 3:25 PM IST chalega).")
        save_state(state)
        return

    api = login_angel()

    # 1. Active Option Trade ko track karein
    track_active_trade(api, state)

    # 2. Agar koi trade active nahi hai toh NIFTY aur BANKNIFTY scan karein
    if state["active_trade"] is None:
        best_setup = None
        for idx_name, meta in INDICES.items():
            if (now_ts - state.get("cooldowns", {}).get(idx_name, 0)) < (CFG["cooldown_minutes"] * 60):
                continue
            setup = analyze_index(api, idx_name, meta)
            if setup and (best_setup is None or setup["score"] > best_setup["score"]):
                best_setup = setup
            time.sleep(0.5)

        if best_setup:
            opt = find_low_premium_option(
                api, best_setup["index"], best_setup["spot"], best_setup["opt_type"], best_setup["step"]
            )
            if opt:
                entry = opt["ltp"]
                sl, t1, t2, t3 = calc_option_levels(entry)
                lot_qty = best_setup["lot_size"]
                capital_1lot = round(entry * lot_qty, 0)
                max_loss_1lot = round((entry - sl) * lot_qty, 0)
                t1_profit_1lot = round((t1 - entry) * lot_qty, 0)
                t2_profit_1lot = round((t2 - entry) * lot_qty, 0)

                state["active_trade"] = {
                    "symbol": opt["symbol"],
                    "token": opt["token"],
                    "entry": entry,
                    "sl": sl,
                    "t1": t1,
                    "t2": t2,
                    "t3": t3,
                    "t1_done": False,
                    "t2_done": False,
                    "time": str(now_ist()),
                }
                state.setdefault("cooldowns", {})[best_setup["index"]] = now_ts

                msg = (
                    f"🔥 <b>JS OPTIONS PRO SIGNAL: {best_setup['index']} ({best_setup['signal']})</b>\n"
                    f"⭐ <b>Setup Score:</b> {best_setup['score']}/100 | <b>Expiry:</b> {opt['expiry']}\n"
                    f"⚡ <b>Trigger:</b> {best_setup['triggers']}\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"📌 <b>Option Strike:</b> <b>{opt['symbol']}</b>\n"
                    f"🟢 <b>BUY ENTRY:</b> <b>₹{entry}</b>\n"
                    f"🛑 <b>Anti-Hunt SL:</b> <b>₹{sl}</b> (-{round(entry - sl, 1)} pts)\n"
                    f"🎯 <b>Target 1:</b> <b>₹{t1}</b> (+{round(t1 - entry, 1)} pts)\n"
                    f"🎯 <b>Target 2:</b> <b>₹{t2}</b> (+{round(t2 - entry, 1)} pts 🚀)\n"
                    f"🏆 <b>Target 3:</b> <b>₹{t3}</b> (+{round(t3 - entry, 1)} pts 🔥)\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"📊 <b>Index Spot:</b> {best_setup['spot']} (SL: {best_setup['spot_sl']} | T1: {best_setup['spot_t1']})\n"
                    f"📈 <b>Tech:</b> EMA9 {best_setup['ema9']} | EMA15 {best_setup['ema15']} | ADX {best_setup['adx']} | RSI {best_setup['rsi']}\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🛡️ <b>RISK MANAGEMENT (1 Lot = {lot_qty} Qty):</b>\n"
                    f"• <b>1 Lot Capital:</b> ~₹{int(capital_1lot)} | <b>Max Risk:</b> ₹{int(max_loss_1lot)}\n"
                    f"• <b>Expected Profit:</b> T1: +₹{int(t1_profit_1lot)} | T2: +₹{int(t2_profit_1lot)}\n"
                    f"• <b>Pro Rule:</b> ₹{t1} (T1) aate hi 50% book karein & SL ₹{entry} (Cost) par lagayein. Saste option ko 45 min se zyada hold na karein (Theta Decay)."
                )
                notify(msg)

    if now_ts - state["hb"] > 3 * 3600:
        state["hb"] = now_ts
        active_sym = state["active_trade"]["symbol"] if state["active_trade"] else "Scanning (₹6–₹10 Setup)"
        notify(f"✅ <b>Angel One Options Pro Active</b> ({now_ist():%I:%M %p}) | Status: {active_sym}")

    save_state(state)


if __name__ == "__main__":
    main()
