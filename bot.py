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
RENDER_URL = os.environ.get("RENDER_EXTERNAL_URL", "")

SYMBOLS = ["BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "BNB/USDT"]
TIMEFRAMES = ["15m", "1h"]

SESSION_DURATION = 2 * 60 * 60
session_end_time = time.time() + SESSION_DURATION

def get_exchange():
    # Перебираем биржи, которые гарантированно отдают свечи с серверов США (Render Oregon)
    candidates = [
        ("Kraken", ccxt.kraken({"enableRateLimit": True})),
        ("KuCoin", ccxt.kucoin({"enableRateLimit": True})),
        ("Gate.io", ccxt.gateio({"enableRateLimit": True})),
        ("OKX", ccxt.okx({"enableRateLimit": True})),
    ]
    for name, ex in candidates:
        try:
            bars = ex.fetch_ohlcv("BTC/USDT", timeframe="15m", limit=5)
            if bars and len(bars) > 0:
                print(f"Успешно подключено к {name}")
                return ex
        except Exception as e:
            print(f"{name} недоступен: {e}")
    return ccxt.kraken({"enableRateLimit": True})

exchange = get_exchange()
sent_signals = set()

app = Flask(__name__)

@app.route("/")
def health_check():
    mins_left = max(0, int((session_end_time - time.time()) / 60))
    return (
        f"<h2>Trading Bot Active</h2>"
        f"<p>Exchange: {exchange.name}</p>"
        f"<p>Session time left: {mins_left} min</p>",
        200,
    )

def get_keyboard():
    return {
        "keyboard": [
            [{"text": "📊 Скан рынка сейчас"}],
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

def fetch_df(symbol, timeframe, limit=250):
    bars = exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
    df = pd.DataFrame(bars, columns=["timestamp", "open", "high", "low", "close", "volume"])
    return calculate_indicators(df)

def get_market_snapshot():
    lines = [f"📊 <b>Текущий срез рынка ({exchange.name}):</b>\n"]
    for symbol in SYMBOLS:
        try:
            df_15 = fetch_df(symbol, "15m", limit=210)
            last_15 = df_15.iloc[-1]
            price = last_15["close"]
            rsi_15 = round(last_15["RSI"], 1)
            trend = "📈 Рост" if price > last_15["EMA_200"] else "📉 Падение"

            df_1h = fetch_df(symbol, "1h", limit=100)
            rsi_1h = round(df_1h.iloc[-1]["RSI"], 1)

            lines.append(
                f"• <b>{symbol}</b>: <code>{price}</code> | {trend}\n"
                f"  RSI 15m: <b>{rsi_15}</b> | RSI 1h: <b>{rsi_1h}</b>"
            )
        except Exception as e:
            lines.append(f"• <b>{symbol}</b>: нет пары на {exchange.name}")
            print(f"Ошибка скана {symbol}: {e}")
        time.sleep(0.3)
    return "\n".join(lines)

def keep_session_alive():
    while True:
        time.sleep(600)
        if time.time() < session_end_time and RENDER_URL:
            try:
                requests.get(RENDER_URL, timeout=10)
            except Exception as e:
                print(f"Ошибка self-ping: {e}")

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
                    send_telegram(
                        f"✅ <b>Трейдинг-бот на связи!</b>\n"
                        f"Биржа: <b>{exchange.name}</b>\n"
                        f"До авто-сна сервера: <b>{mins_left} мин.</b>",
                        chat_id=sender_id,
                        with_menu=True,
                    )
                elif text in ["/scan", "📊 Скан рынка сейчас"]:
                    send_telegram("⏳ Сканирую графики...", chat_id=sender_id)
                    snapshot = get_market_snapshot()
                    send_telegram(snapshot, chat_id=sender_id, with_menu=True)
                elif text == "⏳ Продлить сессию (+2ч)":
                    session_end_time = time.time() + SESSION_DURATION
                    send_telegram(
                        "🔋 <b>Сессия продлена на 2 часа!</b>\nБот продолжит присылать сигналы.",
                        chat_id=sender_id,
                        with_menu=True,
                    )
        except Exception as e:
            print(f"Ошибка polling: {e}")
            time.sleep(5)

def analyze_market():
    send_telegram(
        f"🚀 <b>Торговая сессия запущена (на 2 часа)!</b>\n"
        f"Биржа данных: <b>{exchange.name}</b>\n"
        f"Бот сканирует рынок (15m / 1h).",
        with_menu=True,
    )
    while True:
        for symbol in SYMBOLS:
            for tf in TIMEFRAMES:
                try:
                    df = fetch_df(symbol, tf, limit=250)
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
                        send_telegram(msg, with_menu=True)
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
                        send_telegram(msg, with_menu=True)
                        sent_signals.add(signal_key)

                except Exception as e:
                    print(f"Ошибка анализа {symbol} {tf}: {e}")
                time.sleep(1)

        time.sleep(60)

if __name__ == "__main__":
    threading.Thread(target=keep_session_alive, daemon=True).start()
    threading.Thread(target=listen_commands, daemon=True).start()
    threading.Thread(target=analyze_market, daemon=True).start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
