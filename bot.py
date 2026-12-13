import os
import time
import threading
import ccxt
import pandas as pd
import requests
from flask import Flask

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID", "891639178")
TG_BASE = "https://api." + "telegram.org/bot"

SYMBOLS = ["BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "BNB/USDT"]
TIMEFRAMES = ["15m", "1h"]

def get_exchange():
    try:
        ex = ccxt.binance({"enableRateLimit": True})
        ex.fetch_ticker("BTC/USDT")
        print("Подключено к Binance")
        return ex
    except Exception:
        print("Переключаемся на Bybit...")
        return ccxt.bybit({"enableRateLimit": True})

exchange = get_exchange()
sent_signals = set()

app = Flask(__name__)

@app.route("/")
def health_check():
    return "Trading Bot is alive!", 200

def send_telegram(text, chat_id=CHAT_ID):
    if not TELEGRAM_TOKEN:
        print("Ошибка: не задан TELEGRAM_TOKEN")
        return
    url = f"{TG_BASE}{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        print(f"Ошибка отправки в Telegram: {e}")

def calculate_indicators(df):
    # EMA 50 и EMA 200
    df["EMA_50"] = df["close"].ewm(span=50, adjust=False).mean()
    df["EMA_200"] = df["close"].ewm(span=200, adjust=False).mean()

    # RSI 14
    delta = df["close"].diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    rs = gain / loss
    df["RSI"] = 100 - (100 / (1 + rs))

    # ATR 14
    high_low = df["high"] - df["low"]
    high_close = (df["high"] - df["close"].shift()).abs()
    low_close = (df["low"] - df["close"].shift()).abs()
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    df["ATR"] = tr.ewm(alpha=1/14, adjust=False).mean()
    return df

def listen_commands():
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
                if sender_id == str(CHAT_ID) and text in ["/start", "/status"]:
                    send_telegram(
                        f"✅ <b>Трейдинг-бот активен!</b>\n"
                        f"Биржа данных: <b>{exchange.name}</b>\n"
                        f"Монеты: {', '.join(SYMBOLS)}\n"
                        f"Таймфреймы: 15m и 1h",
                        chat_id=sender_id
                    )
        except Exception as e:
            print(f"Ошибка polling: {e}")
            time.sleep(5)

def analyze_market():
    send_telegram("🚀 <b>Бот запущен и начал сканирование рынка (15m / 1h).</b>")
    while True:
        for symbol in SYMBOLS:
            for tf in TIMEFRAMES:
                try:
                    bars = exchange.fetch_ohlcv(symbol, timeframe=tf, limit=250)
                    df = pd.DataFrame(bars, columns=["timestamp", "open", "high", "low", "close", "volume"])
                    df = calculate_indicators(df)

                    last_closed = df.iloc[-2]
                    candle_time = last_closed["timestamp"]
                    signal_key = f"{symbol}_{tf}_{candle_time}"

                    if signal_key in sent_signals:
                        continue

                    price = last_closed["close"]
                    rsi = last_closed["RSI"]
                    ema50 = last_closed["EMA_50"]
                    ema200 = last_closed["EMA_200"]
                    atr = last_closed["ATR"]

                    mode_name = "⚡ Быстрый (15m)" if tf == "15m" else "🌊 Спокойный (1h)"

                    if price > ema200 and ema50 > ema200 and rsi < 32:
                        sl = round(price - (atr * 1.5), 4)
                        tp = round(price + (atr * 2.5), 4)
                        msg = (
                            f"🟢 <b>СИГНАЛ НА РОСТ (LONG)</b>\n"
                            f"Актив: <b>{symbol}</b> | {mode_name}\n"
                            f"Цена входа: <code>{price}</code>\n"
                            f"RSI: {round(rsi, 1)} (откат в восходящем тренде)\n"
                            f"🛑 Стоп-лосс: <code>{sl}</code>\n"
                            f"🎯 Тейк-профит: <code>{tp}</code>"
                        )
                        send_telegram(msg)
                        sent_signals.add(signal_key)

                    elif price < ema200 and ema50 < ema200 and rsi > 68:
                        sl = round(price + (atr * 1.5), 4)
                        tp = round(price - (atr * 2.5), 4)
                        msg = (
                            f"🔴 <b>СИГНАЛ НА ПАДЕНИЕ (SHORT)</b>\n"
                            f"Актив: <b>{symbol}</b> | {mode_name}\n"
                            f"Цена входа: <code>{price}</code>\n"
                            f"RSI: {round(rsi, 1)} (отскок в нисходящем тренде)\n"
                            f"🛑 Стоп-лосс: <code>{sl}</code>\n"
                            f"🎯 Тейк-профит: <code>{tp}</code>"
                        )
                        send_telegram(msg)
                        sent_signals.add(signal_key)

                except Exception as e:
                    print(f"Ошибка анализа {symbol} {tf}: {e}")
                time.sleep(1)

        time.sleep(60)

if __name__ == "__main__":
    threading.Thread(target=listen_commands, daemon=True).start()
    threading.Thread(target=analyze_market, daemon=True).start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
