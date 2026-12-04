import os
import json
import time
import datetime as dt
import numpy as np
import pandas as pd
import yfinance as yf
import requests
import pyotp

try:
    from SmartApi import SmartConnect
except Exception:
    SmartConnect = None

# ==============================================================================
# JS OPTIONS PRO BOT v4 (HYBRID AUTO-FALLBACK + ₹6–₹10 LOW-PREMIUM ENGINE)
# Indices: NIFTY & BANKNIFTY | EMA 9/15 + SR Channel + MACD + Fixed Supertrend
# Auto ₹6–₹10 Strike Finder | ₹6 -> ₹10 / ₹12 / ₹15 Targets | Zero Crash Guarantee
# ==============================================================================
CFG = {
    "api_key": os.getenv("ANGEL_API_KEY", "").strip(),
    "client_id": os.getenv("ANGEL_CLIENT_ID", "").strip(),
    "pin": os.getenv("ANGEL_PIN", "").strip(),
    "totp_secret": os.getenv("ANGEL_TOTP", "").strip(),
    "telegram_token": os.getenv("TELEGRAM_TOKEN", "9204729082:AAH4P9Zw-WkJquhs52n_3kg8XWC_G2SXiaY").strip(),
    "telegram_chat_id": os.getenv("TELEGRAM_CHAT_ID", "8614440597").strip(),
    "min_premium": 5.5,
    "max_premium": 10.5,
    "fallback_max_prem": 18.0,
    "min_adx": 16.5,
    "cooldown_minutes": 30,
    "state_file": "angel_state_v2.json",
}

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

INDICES = {
    "NIFTY": {
        "spot_name": "Nifty 50",
        "angel_token": "99926000",
        "yf_ticker": "^NSEI",
        "step": 50,
        "lot_size": 75,
        "otm_steps": 6,   # ₹6–₹10 premium zone (~300 pts OTM)
    },
    "BANKNIFTY": {
        "spot_name": "Nifty Bank",
        "angel_token": "99926009",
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


# Safe Angel One Login (TOTP galat hone par crash nahi karega, auto-fallback lega)
def try_login_angel():
    if not (SmartConnect and CFG["api_key"] and CFG["client_id"] and CFG["pin"] and CFG["totp_secret"]):
        return None
    try:
        totp = pyotp.TOTP(CFG["totp_secret"].replace(" ", "")).now()
        api = SmartConnect(api_key=CFG["api_key"])
        session = api.generateSession(CFG["client_id"], CFG["pin"], totp)
        if session and session.get("status"):
            print("Angel One Login Success!")
            return api
    except Exception as e:
        print(f"Angel One Login Skipped (Using Live Market Feed): {e}")
    return None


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


def fetch_candles(api, meta):
    # 1. Pehle Angel One se data try karein
    if api:
        try:
            abhi = now_ist()
            res = api.getCandleData({
                "exchange": "NSE",
                "symboltoken": meta["angel_token"],
                "interval": "FIVE_MINUTE",
                "fromdate": (abhi - dt.timedelta(days=5)).strftime("%Y-%m-%d 09:15"),
                "todate": abhi.strftime("%Y-%m-%d %H:%M"),
            })
            if res.get("status") and res.get("data"):
                df = pd.DataFrame(res["data"], columns=["Time", "Open", "High", "Low", "Close", "Volume"])
                for col in ["Open", "High", "Low", "Close"]:
                    df[col] = df[col].astype(float)
                if len(df) >= 60:
                    return df
        except Exception:
            pass

    # 2. Fallback: Live Yahoo Finance NSE Data
    try:
        df = yf.download(meta["yf_ticker"], period="5d", interval="5m", progress=False)
        if df is not None and not df.empty:
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            df = df[["Open", "High", "Low", "Close"]].dropna()
            if len(df) >= 60:
                return df
    except Exception as e:
        print("Market feed error:", e)
    return None


def analyze_index(api, idx_name, meta):
    df = fetch_candles(api, meta)
    if df is None or len(df) < 60:
        return None

    df = add_indicators(df.copy())
    curr = df.iloc[-2]
    recent_3 = df.iloc[-4:-1]
    sr_zone = df.iloc[-12:-2]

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

    if adx < CFG["min_adx"]:
        return None

    bull_cross = (recent_3["ema9"] <= recent_3["ema15"]).any() and (ema9 > ema15)
    bear_cross = (recent_3["ema9"] >= recent_3["ema15"]).any() and (ema9 < ema15)
    res_break = price > res_top
    sup_break = price < sup_bot

    side = None
    triggers = []
    score = 0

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
        "otm_steps": meta["otm_steps"],
    }


def find_low_premium_option(api, setup):
    idx_name = setup["index"]
    spot_ltp = setup["spot"]
    opt_type = setup["opt_type"]
    step = setup["step"]
    atm = round(spot_ltp / step) * step

    # 1. Agar Angel One login active hai toh exact live premium scan karein
    if api:
        try:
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

            strikes = [atm + (i * step) for i in range(1, 17)] if opt_type == "CE" else [atm - (i * step) for i in range(1, 17)]
            best_pick, fallback_pick = None, None

            for st_price in strikes:
                match = current_opts[current_opts["strike_real"] == float(st_price)]
                if match.empty:
                    continue
                row = match.iloc[0]
                time.sleep(0.3)
                ltp = float(api.ltpData("NFO", row["symbol"], row["token"])["data"]["ltp"])
                if ltp <= 1.5:
                    break
                if CFG["min_premium"] <= ltp <= CFG["max_premium"]:
                    best_pick = {
                        "symbol": row["symbol"],
                        "token": row["token"],
                        "ltp": round(ltp, 1),
                        "expiry": nearest_expiry.strftime("%d-%b-%Y"),
                        "live": True,
                    }
                    if 6.0 <= ltp <= 8.5:
                        break
                elif CFG["max_premium"] < ltp <= CFG["fallback_max_prem"]:
                    fallback_pick = {
                        "symbol": row["symbol"],
                        "token": row["token"],
                        "ltp": round(ltp, 1),
                        "expiry": nearest_expiry.strftime("%d-%b-%Y"),
                        "live": True,
                    }
            if best_pick or fallback_pick:
                return best_pick if best_pick else fallback_pick
        except Exception as e:
            print("Option chain scan fallback:", e)

    # 2. Smart Strike Calculator (₹6–₹10 OTM Zone) jab Angel One offline ho
    offset = setup["otm_steps"] * step
    target_strike = int(atm + offset) if opt_type == "CE" else int(atm - offset)
    return {
        "symbol": f"{idx_name} {target_strike} {opt_type} (₹6–₹10 Zone)",
        "token": None,
        "ltp": 7.5,  # ₹6 se ₹10 sweet spot reference
        "expiry": "Current Weekly Expiry",
        "live": False,
    }


def calc_option_levels(entry):
    if entry <= 10.5:
        sl = round(max(1.5, entry - 2.5), 1)
        t1 = round(entry + 4.0, 1)
        t2 = round(entry + 6.0, 1)
        t3 = round(entry + 9.0, 1)
    else:
        sl = round(entry * 0.65, 1)
        t1 = round(entry + 5.0, 1)
        t2 = round(entry + 8.5, 1)
        t3 = round(entry + 13.0, 1)
    return sl, t1, t2, t3


def track_active_trade(api, state):
    trade = state.get("active_trade")
    if not trade:
        return

    if now_ist().hour == 15 and now_ist().minute >= 15:
        notify(f"⏰ <b>INTRADAY TIME EXIT (3:15 PM) | {trade['symbol']}</b>\n📌 Market close se pehle position exit karein.")
        state["active_trade"] = None
        return

    if not (api and trade.get("token")):
        return

    try:
        curr_ltp = round(float(api.ltpData("NFO", trade["symbol"], trade["token"])["data"]["ltp"]), 1)
    except Exception:
        return

    entry = trade["entry"]
    pts_gain = round(curr_ltp - entry, 1)

    if curr_ltp >= trade["t3"]:
        notify(f"🏆 <b>JACKPOT TARGET 3 HIT! | {trade['symbol']}</b>\nEntry: ₹{entry} ➡️ Exit: <b>₹{curr_ltp}</b> (+{pts_gain} pts 🔥)")
        state["active_trade"] = None
    elif curr_ltp >= trade["t2"] and not trade.get("t2_done"):
        trade["t2_done"] = True
        trade["sl"] = trade["t1"]
        notify(f"🚀 <b>TARGET 2 HIT! | {trade['symbol']}</b>\nCurrent: <b>₹{curr_ltp}</b> | Trailing SL ab <b>₹{trade['sl']}</b> par lock!")
    elif curr_ltp >= trade["t1"] and not trade.get("t1_done"):
        trade["t1_done"] = True
        trade["sl"] = entry
        notify(f"🎯 <b>TARGET 1 HIT! | {trade['symbol']}</b>\nCurrent: <b>₹{curr_ltp}</b> | 50% book karein & SL <b>Entry (₹{entry})</b> par lagayein!")
    elif curr_ltp <= trade["sl"]:
        notify(f"🛑 <b>SL HIT | {trade['symbol']}</b>\nEntry: ₹{entry} ➡️ Exit: <b>₹{curr_ltp}</b> ({pts_gain} pts)")
        state["active_trade"] = None


def main():
    state = load_state()
    now_ts = time.time()

    if not state["init"]:
        state["init"] = True
        notify("🚀 <b>JS Options Pro Bot v4 Active!</b> (₹6–₹10 Low-Premium + Smart Balanced + Risk Engine)")

    if not is_market_open():
        print("Market abhi band hai (Mon-Fri 9:18 AM - 3:25 PM IST chalega).")
        save_state(state)
        return

    api = try_login_angel()
    track_active_trade(api, state)

    if state["active_trade"] is None:
        best_setup = None
        for idx_name, meta in INDICES.items():
            if (now_ts - state.get("cooldowns", {}).get(idx_name, 0)) < (CFG["cooldown_minutes"] * 60):
                continue
            setup = analyze_index(api, idx_name, meta)
            if setup and (best_setup is None or setup["score"] > best_setup["score"]):
                best_setup = setup
            time.sleep(0.3)

        if best_setup:
            opt = find_low_premium_option(api, best_setup)
            if opt:
                entry = opt["ltp"]
                sl, t1, t2, t3 = calc_option_levels(entry)
                lot_qty = best_setup["lot_size"]
                cap_1lot = int(round(entry * lot_qty, 0))
                risk_1lot = int(round((entry - sl) * lot_qty, 0))
                t1_prof = int(round((t1 - entry) * lot_qty, 0))
                t2_prof = int(round((t2 - entry) * lot_qty, 0))

                if opt.get("live"):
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
                    }
                state.setdefault("cooldowns", {})[best_setup["index"]] = now_ts

                prem_note = f"₹{entry}" if opt.get("live") else "₹6.0 – ₹10.0 ke beech wala strike lein"
                msg = (
                    f"🔥 <b>JS OPTIONS PRO SIGNAL: {best_setup['index']} ({best_setup['signal']})</b>\n"
                    f"⭐ <b>Setup Score:</b> {best_setup['score']}/100 | <b>Expiry:</b> {opt['expiry']}\n"
                    f"⚡ <b>Trigger:</b> {best_setup['triggers']}\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"📌 <b>Option Strike:</b> <b>{opt['symbol']}</b>\n"
                    f"🟢 <b>BUY ENTRY:</b> <b>{prem_note}</b>\n"
                    f"🛑 <b>Anti-Hunt SL:</b> <b>₹{sl}</b> (-2.5 pts)\n"
                    f"🎯 <b>Target 1:</b> <b>₹{t1}</b> (+4.0 pts | e.g. ₹6 ➡️ ₹10)\n"
                    f"🎯 <b>Target 2:</b> <b>₹{t2}</b> (+6.0 pts | e.g. ₹6 ➡️ ₹12 🚀)\n"
                    f"🏆 <b>Target 3:</b> <b>₹{t3}</b> (+9.0 pts | e.g. ₹6 ➡️ ₹15 🔥)\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"📊 <b>Index Spot:</b> {best_setup['spot']} (Spot SL: {best_setup['spot_sl']} | Spot T1: {best_setup['spot_t1']})\n"
                    f"📈 <b>Tech:</b> EMA9 {best_setup['ema9']} | EMA15 {best_setup['ema15']} | ADX {best_setup['adx']} | RSI {best_setup['rsi']}\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🛡️ <b>RISK MANAGEMENT (1 Lot = {lot_qty} Qty):</b>\n"
                    f"• <b>1 Lot Capital:</b> ~₹{cap_1lot} | <b>Max Risk:</b> ~₹{risk_1lot}\n"
                    f"• <b>Expected Profit:</b> T1: +₹{t1_prof} | T2: +₹{t2_prof}\n"
                    f"• <b>Pro Rule:</b> T1 (+4 pts) aate hi 50% book karein & SL Entry (Cost) par lagayein. Saste option ko 45 min se zyada hold na karein."
                )
                notify(msg)

    if now_ts - state["hb"] > 3 * 3600:
        state["hb"] = now_ts
        notify(f"✅ <b>JS Options Pro Bot Active</b> ({now_ist():%I:%M %p IST}) | Scanning Nifty & BankNifty (₹6–₹10 Setup)")

    save_state(state)


if __name__ == "__main__":
    main()
