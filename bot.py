import os
import time
import threading
import ccxt
import pandas as pd
import requests
import yfinance as yf
from flask import Flask

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID", "891639178")
TG_BASE = "https://api." + "telegram.org/bot"
RENDER_URL = os.environ.get("RENDER_EXTERNAL_URL", "")

# Настройки депозита и безопасного риска
DEPOSIT_USD = 50.0
RISK_PERCENT = 4.0  # $2.00 риска на одну сделку

CRYPTO_SYMBOLS = ["BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "BNB/USDT"]
FOREX_SYMBOLS = {
    "EUR/USD": "EURUSD=X",
    "GBP/USD": "GBPUSD=X",
    "USD/JPY": "JPY=X",
}

INTRADAY_TF = ["15m", "1h"]
SWING_TF = ["4h", "1d"]

SESSION_DURATION = 2 * 60 * 60
session_end_time = time.time() + SESSION_DURATION

def get_exchange():
    candidates = [
        ("Kraken", ccxt.kraken({"enableRateLimit": True})),
        ("KuCoin", ccxt.kucoin({"enableRateLimit": True})),
        ("Gate.io", ccxt.gate({"enableRateLimit": True})),
    ]
    for name, ex in candidates:
        try:
            bars = ex.fetch_ohlcv("BTC/USDT", timeframe="15m", limit=5)
            if bars and len(bars) > 0:
                return ex
        except Exception:
            pass
    return ccxt.kraken({"enableRateLimit": True})

exchange = get_exchange()
sent_signals = set()

app = Flask(__name__)

@app.route("/")
def health_check():
    mins_left = max(0, int((session_end_time - time.time()) / 60))
    return (
        f"<h2>ALFA SIGNAL 2.0 Active</h2>"
        f"<p>Crypto: {exchange.name} | Forex: Yahoo Finance</p>"
        f"<p>Session time left: {mins_left} min</p>",
        200,
    )

def get_keyboard():
    return {
        "keyboard": [
            [{"text": "⚡ Скан дня (15m / 1h)"}, {"text": "📅 Суточный скан (4h / 1d)"}],
            [{"text": "⏳ Продлить сессию (+2ч)"}, {"text": "ℹ️ Статус"}],
        ],
        "resize_keyboard": True,
    }

def send_telegram(text, chat_id=CHAT_ID, with_menu=False):
    if not TELEGRAM_TOKEN:
        return
    url = f"{TG_BASE}{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if with_menu:
        payload["reply_markup"] = get_keyboard()
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        print(f"Ошибка отправки в Telegram: {e}")

def calculate_indicators(df):
    df["EMA_50"] = df["close"].ewm(span=50, adjust=False).mean()
    df["EMA_200"] = df["close"].ewm(span=200, adjust=False).mean()

    delta = df["close"].diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rs = gain / loss
    df["RSI"] = 100 - (100 / (1 + rs))

    high_low = df["high"] - df["low"]
    high_close = (df["high"] - df["close"].shift()).abs()
    low_close = (df["low"] - df["close"].shift()).abs()
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    df["ATR"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    return df

def fetch_crypto_df(symbol, timeframe, limit=250):
    bars = exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
    df = pd.DataFrame(bars, columns=["timestamp", "open", "high", "low", "close", "volume"])
    return calculate_indicators(df)

def fetch_forex_df(yf_ticker, timeframe):
    # Для 4h берем 60 дней по 1h и склеиваем в 4h свечи; для 1d берем 1 год
    if timeframe == "15m":
        raw = yf.download(yf_ticker, period="5d", interval="15m", progress=False)
    elif timeframe == "1h":
        raw = yf.download(yf_ticker, period="30d", interval="1h", progress=False)
    elif timeframe == "4h":
        raw = yf.download(yf_ticker, period="60d", interval="1h", progress=False)
    else:  # 1d
        raw = yf.download(yf_ticker, period="1y", interval="1d", progress=False)

    if raw.empty:
        raise ValueError("Пустые данные Yahoo Finance")

    if isinstance(raw.columns, pd.MultiIndex):
        raw.columns = raw.columns.get_level_values(0)

    df = raw.rename(columns={"Open": "open", "High": "high", "Low": "low", "Close": "close"})[["open", "high", "low", "close"]].dropna()

    if timeframe == "4h":
        df = df.resample("4h").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()

    df = df.reset_index()
    df["timestamp"] = df.iloc[:, 0].astype(str)
    return calculate_indicators(df)

def calc_position_advice(symbol, price, sl, is_forex=False):
    risk_usd = round(DEPOSIT_USD * (RISK_PERCENT / 100.0), 2)
    stop_dist = abs(price - sl)
    if stop_dist == 0:
        return ""
    if is_forex:
        # Оценка для микролота 0.01 (1000 единиц базовой валюты)
        if "JPY" in symbol:
            loss_per_micro = (stop_dist / price) * 1000
        else:
            loss_per_micro = stop_dist * 1000
        rec_lots = max(0.01, round((risk_usd / loss_per_micro) * 0.01, 2))
        return f"💼 Объем под ${int(DEPOSIT_USD)}: <b>{rec_lots} лота</b> (риск ~${risk_usd})"
    else:
        pos_size_usd = round((risk_usd / (stop_dist / price)), 1)
        pos_size_usd = min(pos_size_usd, DEPOSIT_USD * 5)  # не выше 5x плеча
        return f"💼 Позиция под ${int(DEPOSIT_USD)}: <b>~${pos_size_usd}</b> (риск ~${risk_usd})"

def build_snapshot(tf_fast, tf_slow, title):
    lines = [f"📊 <b>{title}</b>\n", "<b>🪙 Криптовалюты:</b>"]
    for symbol in CRYPTO_SYMBOLS:
        try:
            df1 = fetch_crypto_df(symbol, tf_fast, limit=210)
            last1 = df1.iloc[-1]
            price = last1["close"]
            rsi1 = round(last1["RSI"], 1)
            trend = "📈" if price > last1["EMA_200"] else "📉"

            df2 = fetch_crypto_df(symbol, tf_slow, limit=210)
            rsi2 = round(df2.iloc[-1]["RSI"], 1)
            lines.append(f"• <b>{symbol}</b>: <code>{price}</code> {trend} | RSI {tf_fast}: <b>{rsi1}</b> | {tf_slow}: <b>{rsi2}</b>")
        except Exception:
            lines.append(f"• <b>{symbol}</b>: ошибка загрузки")
        time.sleep(0.2)

    lines.append("\n<b>💱 Валюты (Forex):</b>")
    for name, ticker in FOREX_SYMBOLS.items():
        try:
            df1 = fetch_forex_df(ticker, tf_fast)
            last1 = df1.iloc[-1]
            price = round(float(last1["close"]), 5 if "JPY" not in name else 3)
            rsi1 = round(float(last1["RSI"]), 1)
            trend = "📈" if last1["close"] > last1["EMA_200"] else "📉"

            df2 = fetch_forex_df(ticker, tf_slow)
            rsi2 = round(float(df2.iloc[-1]["RSI"]), 1)
            lines.append(f"• <b>{name}</b>: <code>{price}</code> {trend} | RSI {tf_fast}: <b>{rsi1}</b> | {tf_slow}: <b>{rsi2}</b>")
        except Exception:
            lines.append(f"• <b>{name}</b>: рынок закрыт или нет данных")
    return "\n".join(lines)

def check_signal_on_df(symbol, tf, df, is_forex=False):
    if len(df) < 50:
        return
    last_closed = df.iloc[-2]
    candle_time = last_closed["timestamp"]
    signal_key = f"{symbol}_{tf}_{candle_time}"
    if signal_key in sent_signals:
        return

    price = float(last_closed["close"])
    rsi = float(last_closed["RSI"])
    ema50 = float(last_closed["EMA_50"])
    ema200 = float(last_closed["EMA_200"])
    atr = float(last_closed["ATR"])

    decimals = 5 if (is_forex and "JPY" not in symbol) else (3 if "JPY" in symbol else 4)
    tf_labels = {"15m": "⚡ Быстрый (15m)", "1h": "🌊 Часовой (1h)", "4h": "⏳ Среднесрок (4h)", "1d": "📅 Суточный (1d)"}
    mode_name = tf_labels.get(tf, tf)

    if price > ema200 and ema50 > ema200 and rsi < 33:
        sl = round(price - (atr * 1.5), decimals)
        tp = round(price + (atr * 2.5), decimals)
        advice = calc_position_advice(symbol, price, sl, is_forex)
        msg = (
            f"🟢 <b>СИГНАЛ НА РОСТ (LONG)</b>\n"
            f"Актив: <b>{symbol}</b> | {mode_name}\n"
            f"Цена входа: <code>{round(price, decimals)}</code>\n"
            f"RSI: {round(rsi, 1)} (откат в восходящем тренде)\n"
            f"🛑 Стоп-лосс: <code>{sl}</code>\n"
            f"🎯 Тейк-профит: <code>{tp}</code>\n"
            f"{advice}"
        )
        send_telegram(msg, with_menu=True)
        sent_signals.add(signal_key)

    elif price < ema200 and ema50 < ema200 and rsi > 67:
        sl = round(price + (atr * 1.5), decimals)
        tp = round(price - (atr * 2.5), decimals)
        advice = calc_position_advice(symbol, price, sl, is_forex)
        msg = (
            f"🔴 <b>СИГНАЛ НА ПАДЕНИЕ (SHORT)</b>\n"
            f"Актив: <b>{symbol}</b> | {mode_name}\n"
            f"Цена входа: <code>{round(price, decimals)}</code>\n"
            f"RSI: {round(rsi, 1)} (отскок в нисходящем тренде)\n"
            f"🛑 Стоп-лосс: <code>{sl}</code>\n"
            f"🎯 Тейк-профит: <code>{tp}</code>\n"
            f"{advice}"
        )
        send_telegram(msg, with_menu=True)
        sent_signals.add(signal_key)

def keep_session_alive():
    while True:
        time.sleep(600)
        if time.time() < session_end_time and RENDER_URL:
            try:
                requests.get(RENDER_URL, timeout=10)
            except Exception:
                pass

def listen_commands():
    global session_end_time
    offset = 0
    while True:
        if not TELEGRAM_TOKEN:
            time.sleep(10)
            continue
        try:
            url = f"{TG_BASE}{TELEGRAM_TOKEN}/getUpdates"
            resp = requests.get(url, params={"offset": offset, "timeout": 20}, timeout=25).json()
            for update in resp.get("result", []):
                offset = update["update_id"] + 1
                msg = update.get("message", {})
                text = msg.get("text", "")
                sender_id = str(msg.get("chat", {}).get("id", ""))

                if sender_id != str(CHAT_ID):
                    continue

                if text in ["/start", "/status", "ℹ️ Статус"]:
                    session_end_time = max(session_end_time, time.time() + 1800)
                    mins_left = max(0, int((session_end_time - time.time()) / 60))
