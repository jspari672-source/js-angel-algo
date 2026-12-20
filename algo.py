import os
import json
import time
import requests
import pandas as pd
import numpy as np
import ccxt
from datetime import datetime, timezone

# ================= CONFIGURATION =================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or "9204729082:AAH4P9Zw-WkJquhs52n_3kg8XWC_G2SXiaY"
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID") or "8614440597"

STATE_FILE = "allen_bot_state.json"
TIMEFRAME = "15m"
HTF_TIMEFRAME = "1h"
COOLDOWN_MINUTES = 60

RISK_REWARD_T1 = 1.0  # Breakeven / Partial Profit
RISK_REWARD_T2 = 2.0  # Main Target (1:2 RR)
RISK_REWARD_T3 = 3.0  # Runner Target (1:3 RR)

# CoinDCX & CoinSwitch ke saare popular USDT coins
# Auto-load ke saath-saath fallback list bhi rakhi hai
MAX_COINS_TO_SCAN = 120          # Top 120 high-volume coins (timeout se bachne ke liye)
MIN_24H_VOLUME_USDT = 1_000_000  # Low-volume / dead coins skip karne ke liye

exchange = ccxt.kucoin({"enableRateLimit": True})


# ================= FETCH ALL COINDCX / COINSWITCH COINS =================
def get_coindcx_coinswitch_symbols():
    """
    CoinDCX public API se saare active USDT pairs fetch karta hai
    (lagbhag wahi saare coins CoinSwitch par bhi available hote hain),
    phir KuCoin par available high-volume pairs ko filter karke return karta hai.
    """
    coindcx_bases = set()
    try:
        resp = requests.get("https://api.coindcx.com/exchange/v1/markets_details", timeout=10)
        if resp.status_code == 200:
            for item in resp.json():
                if item.get("base_currency_short_name") == "USDT" and item.get("status") == "active":
                    target = item.get("target_currency_short_name")
                    if target:
                        coindcx_bases.add(target.upper())
        print(f"CoinDCX active USDT coins found: {len(coindcx_bases)}")
    except Exception as e:
        print(f"CoinDCX API fetch failed, using KuCoin top list: {e}")

    # KuCoin markets aur 24h volume fetch karo
    exchange.load_markets()
    tickers = exchange.fetch_tickers()

    selected = []
    for sym, t in tickers.items():
        if not sym.endswith("/USDT"):
            continue
        base = sym.split("/")[0].upper()
        # Stablecoins / leveraged tokens skip karo
        if base in {"USDC", "FDUSD", "TUSD", "DAI", "BUSD", "USDD"} or base.endswith(("UP", "DOWN", "3L", "3S", "5L", "5S")):
            continue
        # Agar CoinDCX list mil gayi ho toh sirf wahi coins lo
        if coindcx_bases and base not in coindcx_bases:
            continue
        vol = t.get("quoteVolume") or 0
        if vol >= MIN_24H_VOLUME_USDT:
            selected.append((sym, vol))

    # Highest volume ke hisaab se sort karke top coins return karo
    selected.sort(key=lambda x: x[1], reverse=True)
    symbols = [s for s, _ in selected[:MAX_COINS_TO_SCAN]]

    # Safety fallback agar API down ho
    if not symbols:
        symbols = [
            "BTC/USDT", "ETH/USDT", "SOL/USDT", "BNB/USDT", "XRP/USDT",
            "ADA/USDT", "DOT/USDT", "NEAR/USDT", "UNI/USDT", "LTC/USDT",
            "ETC/USDT", "FLOW/USDT", "MINA/USDT", "NEO/USDT", "SUI/USDT",
            "DOGE/USDT", "SHIB/USDT", "AVAX/USDT", "LINK/USDT", "ATOM/USDT",
            "MATIC/USDT", "ARB/USDT", "OP/USDT", "APT/USDT", "INJ/USDT",
            "RUNE/USDT", "AAVE/USDT", "CRV/USDT", "SUSHI/USDT", "COMP/USDT",
            "GRT/USDT", "SAND/USDT", "MANA/USDT", "EOS/USDT", "ZEC/USDT",
            "KAVA/USDT", "ZIL/USDT", "LRC/USDT", "EGLD/USDT", "THETA/USDT"
        ]
    print(f"Total coins selected for scanning: {len(symbols)}")
    return symbols


# ================= STATE & TELEGRAM =================
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {"last_signals": {}}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def send_telegram(message):
    if not TELEGRAM_BOT_TOKEN or "YOUR_" in TELEGRAM_BOT_TOKEN:
        print(message)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "HTML"}
    try:
        r = requests.post(url, json=payload, timeout=10)
        print(f"Telegram status: {r.status_code} | {r.text}")
    except Exception as e:
        print(f"Telegram error: {e}")


# ================= DATA & INDICATORS =================
def fetch_ohlcv(symbol, timeframe=TIMEFRAME, limit=150):
    bars = exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
    df = pd.DataFrame(bars, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df["ema9"] = df["close"].ewm(span=9, adjust=False).mean()
    df["ema15"] = df["close"].ewm(span=15, adjust=False).mean()
    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()
    df["vol_ma20"] = df["volume"].rolling(20).mean()

    typical_price = (df["high"] + df["low"] + df["close"]) / 3
    df["vwap"] = (typical_price * df["volume"]).rolling(96, min_periods=1).sum() / df["volume"].rolling(96, min_periods=1).sum()

    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - df["close"].shift()).abs(),
        (df["low"] - df["close"].shift()).abs()
    ], axis=1).max(axis=1)
    df["atr"] = tr.rolling(14).mean()
    return df


def get_poc_level(df, lookback=60, bins=20):
    recent = df.iloc[-lookback:]
    hist, bin_edges = np.histogram(recent["close"], bins=bins, weights=recent["volume"])
    max_idx = np.argmax(hist)
    return (bin_edges[max_idx] + bin_edges[max_idx + 1]) / 2


# ================= PATTERN DETECTION =================
def candle_metrics(c):
    body = abs(c["close"] - c["open"])
    rng = max(c["high"] - c["low"], 1e-9)
    upper_wick = c["high"] - max(c["open"], c["close"])
    lower_wick = min(c["open"], c["close"]) - c["low"]
    return body, rng, upper_wick, lower_wick


def detect_bullish_setup(df):
    c1, c2, c3 = df.iloc[-4], df.iloc[-3], df.iloc[-2]
    b1, r1, _, _ = candle_metrics(c1)
    b2, r2, uw2, lw2 = candle_metrics(c2)
    b3, r3, _, _ = candle_metrics(c3)

    bull_confirm = c3["close"] > c3["open"] and c3["close"] > c2["high"]

    if lw2 >= 2 * b2 and uw2 <= 0.35 * r2 and bull_confirm:
        return "Hammer / Bullish Pin Bar", min(c2["low"], c3["low"])

    if c1["close"] < c1["open"] and c2["close"] > c2["open"]:
        if c2["open"] <= c1["close"] and c2["close"] >= c1["open"] and c3["close"] > c2["open"]:
            return "Bullish Engulfing", min(c1["low"], c2["low"])

    if c1["close"] < c1["open"] and b1 > 0.5 * r1 and b2 < 0.35 * r2:
        if c3["close"] > c3["open"] and c3["close"] > (c1["open"] + c1["close"]) / 2:
            return "Morning Star", min(c1["low"], c2["low"], c3["low"])

    if c1["close"] < c1["open"] and c3["close"] > c1["open"] and b3 > 0.5 * r3:
        return "Strong Bullish Confirmation (Above Open)", min(c1["low"], c2["low"])

    return None, None


def detect_bearish_setup(df):
    c1, c2, c3 = df.iloc[-4], df.iloc[-3], df.iloc[-2]
    b1, r1, _, _ = candle_metrics(c1)
    b2, r2, uw2, lw2 = candle_metrics(c2)

    bear_confirm = c3["close"] < c3["open"] and c3["close"] < c2["low"]

    if uw2 >= 2 * b2 and lw2 <= 0.35 * r2 and bear_confirm:
        return "Shooting Star / Bearish Pin Bar", max(c2["high"], c3["high"])

    if c1["close"] > c1["open"] and c2["close"] < c2["open"]:
        if c2["open"] >= c1["close"] and c2["close"] <= c1["open"] and bear_confirm:
            return "Bearish Engulfing", max(c1["high"], c2["high"])

    if c1["close"] > c1["open"] and b1 > 0.5 * r1 and b2 < 0.35 * r2:
        if c3["close"] < c3["open"] and c3["close"] < (c1["open"] + c1["close"]) / 2:
            return "Evening Star", max(c1["high"], c2["high"], c3["high"])

    return None, None


def detect_order_block_zone(df, side):
    recent = df.iloc[-25:-2]
    if side == "BUY":
        for i in range(len(recent) - 3, 2, -1):
            c = recent.iloc[i]
            nxt = recent.iloc[i + 1]
            if c["close"] < c["open"] and (nxt["close"] - nxt["open"]) > 1.5 * recent["atr"].iloc[i]:
                return c["low"], c["high"]
    else:
        for i in range(len(recent) - 3, 2, -1):
            c = recent.iloc[i]
            nxt = recent.iloc[i + 1]
            if c["close"] > c["open"] and (nxt["open"] - nxt["close"]) > 1.5 * recent["atr"].iloc[i]:
                return c["low"], c["high"]
    return None, None


# ================= SCANNER =================
def scan_symbol(symbol, state):
    now = time.time()
    if (now - state["last_signals"].get(symbol, 0)) < COOLDOWN_MINUTES * 60:
        return False

    df = fetch_ohlcv(symbol, TIMEFRAME, limit=150)
    htf = fetch_ohlcv(symbol, HTF_TIMEFRAME, limit=100)

    c = df.iloc[-2]
    price = c["close"]
    atr = c["atr"]
    if pd.isna(atr) or atr == 0:
        return False

    ema_bull = c["ema9"] > c["ema15"] and htf.iloc[-2]["close"] > htf.iloc[-2]["ema50"]
    ema_bear = c["ema9"] < c["ema15"] and htf.iloc[-2]["close"] < htf.iloc[-2]["ema50"]
    above_vwap = price > c["vwap"]
    below_vwap = price < c["vwap"]
    high_vol = c["volume"] > c["vol_ma20"]
    poc = get_poc_level(df)

    # ---------- BUY ----------
    pattern, sl_anchor = detect_bullish_setup(df)
    if pattern and ema_bull and above_vwap and high_vol:
        ob_low, ob_high = detect_order_block_zone(df, "BUY")
        sl = sl_anchor - (0.3 * atr)
        risk = price - sl
        if risk > 0:
            ob_txt = f"{ob_low:.6g} - {ob_high:.6g}" if ob_low else "Support Zone"
            msg = (
                f"🟢 <b>BUY SIGNAL (COINDCX / COINSWITCH)</b>\n"
                f"<b>Pair:</b> {symbol} ({TIMEFRAME})\n"
                f"<b>Setup:</b> {pattern}\n"
                f"<b>Trend:</b> 9 EMA > 15 EMA | Above VWAP | HTF Bullish\n"
                f"<b>Key Zone:</b> OB {ob_txt} | POC: {poc:.6g}\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"📍 <b>Entry:</b> {price:.6g}\n"
                f"🛑 <b>Stop Loss:</b> {sl:.6g}\n"
                f"🎯 <b>T1 (1R - Move SL to BE):</b> {price + risk * RISK_REWARD_T1:.6g}\n"
                f"🎯 <b>T2 (1:2 RR):</b> {price + risk * RISK_REWARD_T2:.6g}\n"
                f"🎯 <b>T3 (1:3 RR):</b> {price + risk * RISK_REWARD_T3:.6g}\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"⚠️ <i>Risk only 1-2% capital per trade.</i>"
            )
            send_telegram(msg)
            state["last_signals"][symbol] = now
            return True

    # ---------- SELL ----------
    pattern, sl_anchor = detect_bearish_setup(df)
    if pattern and ema_bear and below_vwap and high_vol:
        ob_low, ob_high = detect_order_block_zone(df, "SELL")
        sl = sl_anchor + (0.3 * atr)
        risk = sl - price
        if risk > 0:
            ob_txt = f"{ob_low:.6g} - {ob_high:.6g}" if ob_low else "Resistance Zone"
            msg = (
                f"🔴 <b>SELL SIGNAL (COINDCX / COINSWITCH)</b>\n"
                f"<b>Pair:</b> {symbol} ({TIMEFRAME})\n"
                f"<b>Setup:</b> {pattern}\n"
                f"<b>Trend:</b> 9 EMA < 15 EMA | Below VWAP | HTF Bearish\n"
                f"<b>Key Zone:</b> OB {ob_txt} | POC: {poc:.6g}\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"📍 <b>Entry:</b> {price:.6g}\n"
                f"🛑 <b>Stop Loss:</b> {sl:.6g}\n"
                f"🎯 <b>T1 (1R - Move SL to BE):</b> {price - risk * RISK_REWARD_T1:.6g}\n"
                f"🎯 <b>T2 (1:2 RR):</b> {price - risk * RISK_REWARD_T2:.6g}\n"
                f"🎯 <b>T3 (1:3 RR):</b> {price - risk * RISK_REWARD_T3:.6g}\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"⚠️ <i>Risk only 1-2% capital per trade.</i>"
            )
            send_telegram(msg)
            state["last_signals"][symbol] = now
            return True

    return False


def main():
    print(f"[{datetime.now(timezone.utc)}] Fetching CoinDCX/CoinSwitch coin list...")
    symbols = get_coindcx_coinswitch_symbols()
    state = load_state()
    signals_sent = 0
    for sym in symbols:
        try:
            if scan_symbol(sym, state):
                signals_sent += 1
        except Exception as e:
            print(f"Error scanning {sym}: {e}")
    save_state(state)

    if signals_sent == 0:
        send_telegram(f"✅ <b>Allen Bot Active</b>\nScanned {len(symbols)} coins.\nNo signal matched right now.")


if __name__ == "__main__":
    main()
