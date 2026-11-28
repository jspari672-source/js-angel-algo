import os
import json
import time
import datetime as dt
import pandas as pd
import requests
import pyotp
from SmartApi import SmartConnect

# ================= CONFIGURATION =================
CFG = {
    "api_key": os.environ["ANGEL_API_KEY"],
    "client_id": os.environ["ANGEL_CLIENT_ID"],
    "pin": os.environ["ANGEL_PIN"],
    "totp_secret": os.environ["ANGEL_TOTP"],
    "telegram_token": "9204729082:AAH4P9Zw-WkJquhs52n_3kg8XWC_G2SXiaY",
    "telegram_chat_id": "8614440597",
    "sl_pct": 0.15,        # 15% Option Stop-Loss
    "target_pct": 0.30,    # 30% Option Target
    "state_file": "angel_state_v2.json",
}

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

def now_ist():
    return dt.datetime.now(IST).replace(tzinfo=None)

def is_market_open():
    n = now_ist()
    if n.weekday() >= 5:  # Saturday / Sunday
        return False
    t = n.hour * 60 + n.minute
    return (9 * 60 + 15) <= t <= (15 * 60 + 25)

def notify(msg):
    print(f"[{now_ist():%d-%b %I:%M %p}] {msg}\n")
    try:
        requests.post(
            f"https://api.telegram.org/bot{CFG['telegram_token']}/sendMessage",
            data={"chat_id": CFG["telegram_chat_id"], "text": msg},
            timeout=10,
        )
    except Exception as e:
        print("Telegram error:", e)

def load_state():
    default = {"active_trade": None, "last_signal": None, "hb": 0, "init": False}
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

def get_nearest_option(api, nifty_ltp, opt_type):
    atm_strike = round(nifty_ltp / 50) * 50
    url = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
    instruments = requests.get(url, timeout=20).json()
    df = pd.DataFrame(instruments)

    nifty_opts = df[(df["name"] == "NIFTY") & (df["instrumenttype"] == "OPTIDX")].copy()
    nifty_opts["expiry_dt"] = pd.to_datetime(nifty_opts["expiry"], format="%d%b%Y", errors="coerce")
    today = pd.Timestamp(now_ist().date())
    nearest_expiry = nifty_opts[nifty_opts["expiry_dt"] >= today]["expiry_dt"].min()

    current_opts = nifty_opts[nifty_opts["expiry_dt"] == nearest_expiry]
    strike_val = float(atm_strike * 100)
    match = current_opts[
        (current_opts["strike"].astype(float) == strike_val)
        & (current_opts["symbol"].str.endswith(opt_type))
    ]

    if match.empty:
        return None

    row = match.iloc[0]
    time.sleep(1)
    ltp_res = api.ltpData("NFO", row["symbol"], row["token"])
    opt_ltp = float(ltp_res["data"]["ltp"])
    return {
        "symbol": row["symbol"],
        "token": row["token"],
        "strike": atm_strike,
        "type": opt_type,
        "ltp": opt_ltp,
    }

def check_ema_signal(api):
    abhi = now_ist()
    to_date = abhi.strftime("%Y-%m-%d %H:%M")
    from_date = (abhi - dt.timedelta(days=4)).strftime("%Y-%m-%d 09:15")

    res = api.getCandleData({
        "exchange": "NSE",
        "symboltoken": "99926000",
        "interval": "FIVE_MINUTE",
        "fromdate": from_date,
        "todate": to_date,
    })

    if not res.get("status") or not res.get("data"):
        return None

    df = pd.DataFrame(res["data"], columns=["Time", "Open", "High", "Low", "Close", "Volume"])
    df["EMA_9"] = df["Close"].ewm(span=9, adjust=False).mean()
    df["EMA_21"] = df["Close"].ewm(span=21, adjust=False).mean()

    latest = df.iloc[-1]
    ema9 = round(float(latest["EMA_9"]), 2)
    ema21 = round(float(latest["EMA_21"]), 2)
    sig = "BUY CALL" if ema9 > ema21 else "BUY PUT"
    return {"signal": sig, "ema9": ema9, "ema21": ema21}

def track_active_trade(api, state):
    trade = state.get("active_trade")
    if not trade:
        return

    try:
        ltp_res = api.ltpData("NFO", trade["symbol"], trade["token"])
        curr_ltp = round(float(ltp_res["data"]["ltp"]), 1)
    except Exception as e:
        print("Option LTP error:", e)
        return

    if curr_ltp >= trade["target"]:
        notify(
            f"🎯 TARGET HIT! | {trade['symbol']}\n"
            f"Entry: ₹{trade['entry']} -> Exit: ₹{curr_ltp} (+{int(CFG['target_pct']*100)}%)\n"
            f"✅ Profit book karein!"
        )
        state["active_trade"] = None
    elif curr_ltp <= trade["sl"]:
        notify(
            f"🛑 STOP-LOSS HIT! | {trade['symbol']}\n"
            f"Entry: ₹{trade['entry']} -> Exit: ₹{curr_ltp} (-{int(CFG['sl_pct']*100)}%)\n"
            f"⚠️ Position turant band karein!"
        )
        state["active_trade"] = None
    elif now_ist().hour == 15 and now_ist().minute >= 15:
        notify(
            f"⏰ INTRADAY TIME EXIT (3:15 PM) | {trade['symbol']}\n"
            f"Entry: ₹{trade['entry']} -> Current: ₹{curr_ltp}\n"
            f"📌 Market close se pehle exit karein."
        )
        state["active_trade"] = None

def main():
    state = load_state()
    now_ts = time.time()

    if not state["init"]:
        state["init"] = True
        notify("🚀 JS Angel One Pro Bot (Live NFO Options + 9/21 EMA) Setup Complete!")

    if not is_market_open():
        print("Market abhi band hai (Mon-Fri 9:15 AM - 3:25 PM IST chalega).")
        save_state(state)
        return

    api = login_angel()

    # 1. Pehle chal rahe trade ka SL/Target track karein
    track_active_trade(api, state)

    # 2. Naya signal check karein
    nifty_ltp = float(api.ltpData("NSE", "Nifty 50", "99926000")["data"]["ltp"])
    time.sleep(1)
    ema_info = check_ema_signal(api)

    if ema_info and ema_info["signal"] != state["last_signal"] and state["active_trade"] is None:
        opt_type = "CE" if ema_info["signal"] == "BUY CALL" else "PE"
        opt = get_nearest_option(api, nifty_ltp, opt_type)

        if opt:
            buy_price = round(opt["ltp"], 1)
            sl_price = round(opt["ltp"] * (1 - CFG["sl_pct"]), 1)
            target_price = round(opt["ltp"] * (1 + CFG["target_pct"]), 1)

            state["last_signal"] = ema_info["signal"]
            state["active_trade"] = {
                "symbol": opt["symbol"],
                "token": opt["token"],
                "entry": buy_price,
                "sl": sl_price,
                "target": target_price,
                "time": str(now_ist()),
            }

            msg = (
                f"🔔 JS ALGO LIVE OPTION SIGNAL\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"⚡ Signal: {ema_info['signal']}\n"
                f"📌 Option: {opt['symbol']}\n"
                f"🟢 BUY PRICE: ₹{buy_price}\n"
                f"🛑 STOP-LOSS: ₹{sl_price} (-15%)\n"
                f"🎯 TARGET: ₹{target_price} (+30%)\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"📊 Nifty Spot: {nifty_ltp}\n"
                f"📈 9 EMA: {ema_info['ema9']} | 21 EMA: {ema_info['ema21']}"
            )
            notify(msg)

    if now_ts - state["hb"] > 3 * 3600:
        state["hb"] = now_ts
        active_sym = state["active_trade"]["symbol"] if state["active_trade"] else "None"
        notify(f"✅ Angel One Bot Active ({now_ist():%I:%M %p}) | Open Option: {active_sym}")

    save_state(state)

if __name__ == "__main__":
    main()
