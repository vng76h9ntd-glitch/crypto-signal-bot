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

DEPOSIT_USD = 50.0
RISK_PERCENT = 4.0
CRYPTO_SYMBOLS = ["BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "BNB/USDT"]
FOREX_SYMBOLS = {"EUR/USD": "EURUSD=X", "GBP/USD": "GBPUSD=X", "USD/JPY": "JPY=X"}
INTRADAY_TF = ["15m", "1h"]
SWING_TF = ["4h", "1d"]

SESSION_DURATION = 2 * 60 * 60
session_end_time = time.time() + SESSION_DURATION

def get_exchange():
    for ex in [ccxt.kraken({"enableRateLimit": True}), ccxt.kucoin({"enableRateLimit": True})]:
        try:
            if ex.fetch_ohlcv("BTC/USDT", timeframe="15m", limit=5):
                return ex
        except Exception:
            pass
    return ccxt.kraken({"enableRateLimit": True})

exchange = get_exchange()
sent_signals = set()
app = Flask(__name__)

@app.route("/")
def health_check():
    mins = max(0, int((session_end_time - time.time()) / 60))
    return f"<h2>ALFA SIGNAL 2.0</h2><p>{exchange.name} | Left: {mins} min</p>", 200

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
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if with_menu:
        payload["reply_markup"] = get_keyboard()
    try:
        requests.post(f"{TG_BASE}{TELEGRAM_TOKEN}/sendMessage", json=payload, timeout=10)
    except Exception as e:
        print(f"TG Error: {e}")

def add_indicators(df):
    df["EMA_50"] = df["close"].ewm(span=50, adjust=False).mean()
    df["EMA_200"] = df["close"].ewm(span=200, adjust=False).mean()
    delta = df["close"].diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    df["RSI"] = 100 - (100 / (1 + (gain / loss)))
    tr = pd.concat([df["high"] - df["low"], (df["high"] - df["close"].shift()).abs(), (df["low"] - df["close"].shift()).abs()], axis=1).max(axis=1)
    df["ATR"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    return df

def get_crypto(symbol, tf, limit=250):
    bars = exchange.fetch_ohlcv(symbol, timeframe=tf, limit=limit)
    return add_indicators(pd.DataFrame(bars, columns=["timestamp", "open", "high", "low", "close", "volume"]))

def get_forex(ticker, tf):
    cfg = {"15m": ("5d", "15m"), "1h": ("30d", "1h"), "4h": ("60d", "1h"), "1d": ("1y", "1d")}
    period, interval = cfg.get(tf, ("1y", "1d"))
    raw = yf.download(ticker, period=period, interval=interval, progress=False)
    if raw.empty:
        raise ValueError("Empty")
    if isinstance(raw.columns, pd.MultiIndex):
        raw.columns = raw.columns.get_level_values(0)
    df = raw.rename(columns={"Open": "open", "High": "high", "Low": "low", "Close": "close"})[["open", "high", "low", "close"]].dropna()
    if tf == "4h":
        df = df.resample("4h").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    df = df.reset_index()
    df["timestamp"] = df.iloc[:, 0].astype(str)
    return add_indicators(df)

def calc_risk(symbol, price, sl, is_forex):
    risk = round(DEPOSIT_USD * (RISK_PERCENT / 100.0), 2)
    dist = abs(price - sl)
    if dist == 0:
        return ""
    dep = int(DEPOSIT_USD)
    if is_forex:
        loss_micro = ((dist / price) * 1000) if "JPY" in symbol else (dist * 1000)
        lots = max(0.01, round((risk / loss_micro) * 0.01, 2))
        return f"💼 Объем под {dep} USD: <b>{lots} лота</b> (риск ~{risk} USD)"
    pos = min(round((risk / (dist / price)), 1), DEPOSIT_USD * 5)
    return f"💼 Позиция под {dep} USD: <b>~{pos} USD</b> (риск ~{risk} USD)"

def make_snapshot(tf1, tf2, title):
    lines = [f"📊 <b>{title}</b>\n", "<b>🪙 Криптовалюты:</b>"]
    for sym in CRYPTO_SYMBOLS:
        try:
            d1 = get_crypto(sym, tf1, 210).iloc[-1]
            r2 = round(get_crypto(sym, tf2, 210).iloc[-1]["RSI"], 1)
            tr = "📈" if d1["close"] > d1["EMA_200"] else "📉"
            lines.append(f"• <b>{sym}</b>: <code>{d1['close']}</code> {tr} | RSI {tf1}: <b>{round(d1['RSI'], 1)}</b> | {tf2}: <b>{r2}</b>")
        except Exception:
            lines.append(f"• <b>{sym}</b>: ошибка загрузки")
        time.sleep(0.2)
    lines.append("\n<b>💱 Валюты (Forex):</b>")
    for name, tick in FOREX_SYMBOLS.items():
        try:
            d1 = get_forex(tick, tf1).iloc[-1]
            r2 = round(float(get_forex(tick, tf2).iloc[-1]["RSI"]), 1)
            dec = 5 if "JPY" not in name else 3
            tr = "📈" if d1["close"] > d1["EMA_200"] else "📉"
            lines.append(f"• <b>{name}</b>: <code>{round(float(d1['close']), dec)}</code> {tr} | RSI {tf1}: <b>{round(float(d1['RSI']), 1)}</b> | {tf2}: <b>{r2}</b>")
        except Exception:
            lines.append(f"• <b>{name}</b>: рынок закрыт/нет данных")
    return "\n".join(lines)

def check_signal(sym, tf, df, is_forex):
    if len(df) < 50:
        return
    c = df.iloc[-2]
    key = f"{sym}_{tf}_{c['timestamp']}"
    if key in sent_signals:
        return
    p, rsi, e50, e200, atr = float(c["close"]), float(c["RSI"]), float(c["EMA_50"]), float(c["EMA_200"]), float(c["ATR"])
    dec = 5 if (is_forex and "JPY" not in sym) else (3 if "JPY" in sym else 4)
    lbl = {"15m": "⚡ Быстрый (15m)", "1h": "🌊 Часовой (1h)", "4h": "⏳ Среднесрок (4h)", "1d": "📅 Суточный (1d)"}.get(tf, tf)
    if p > e200 and e50 > e200 and rsi < 33:
        sl, tp = round(p - atr * 1.5, dec), round(p + atr * 2.5, dec)
        send_telegram(f"🟢 <b>СИГНАЛ LONG</b> | <b>{sym}</b> ({lbl})\nВход: <code>{round(p, dec)}</code> | RSI: {round(rsi, 1)}\n🛑 SL: <code>{sl}</code> | 🎯 TP: <code>{tp}</code>\n{calc_risk(sym, p, sl, is_forex)}", with_menu=True)
        sent_signals.add(key)
    elif p < e200 and e50 < e200 and rsi > 67:
        sl, tp = round(p + atr * 1.5, dec), round(p - atr * 2.5, dec)
        send_telegram(f"🔴 <b>СИГНАЛ SHORT</b> | <b>{sym}</b> ({lbl})\nВход: <code>{round(p, dec)}</code> | RSI: {round(rsi, 1)}\n🛑 SL: <code>{sl}</code> | 🎯 TP: <code>{tp}</code>\n{calc_risk(sym, p, sl, is_forex)}", with_menu=True)
        sent_signals.add(key)

def keep_alive():
    while True:
        time.sleep(600)
        if time.time() < session_end_time and RENDER_URL:
            try:
                requests.get(RENDER_URL, timeout=10)
            except Exception:
                pass

def listen():
    global session_end_time
    offset = 0
    while True:
        if not TELEGRAM_TOKEN:
            time.sleep(10)
            continue
        try:
            resp = requests.get(f"{TG_BASE}{TELEGRAM_TOKEN}/getUpdates", params={"offset": offset, "timeout": 20}, timeout=25).json()
            for upd in resp.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message", {})
                txt, cid = msg.get("text", ""), str(msg.get("chat", {}).get("id", ""))
                if cid != str(CHAT_ID):
                    continue
                if txt in ["/start", "/status", "ℹ️ Статус"]:
                    session_end_time = max(session_end_time, time.time() + 1800)
                    mins = max(0, int((session_end_time - time.time()) / 60))
                    send_telegram(f"✅ <b>ALFA SIGNAL 2.0 активен!</b>\nБиржа: <b>{exchange.name}</b> + Forex\nДепозит: <b>{int(DEPOSIT_USD)} USD</b> | До сна: <b>{mins} мин.</b>", cid, True)
                elif txt in ["/scan", "⚡ Скан дня (15m / 1h)"]:
                    send_telegram("⏳ Сканирую 15m и 1h...", cid)
                    send_telegram(make_snapshot("15m", "1h", "Срез внутри дня (15m / 1h)"), cid, True)
                elif txt in ["/daily", "📅 Суточный скан (4h / 1d)"]:
                    send_telegram("⏳ Сканирую 4h и 1d...", cid)
                    for s in CRYPTO_SYMBOLS:
                        for t in SWING_TF:
                            try:
                                check_signal(s, t, get_crypto(s, t, 250), False)
                            except Exception:
                                pass
                    for n, tk in FOREX_SYMBOLS.items():
                        for t in SWING_TF:
                            try:
                                check_signal(n, t, get_forex(tk, t), True)
                            except Exception:
                                pass
                    send_telegram(make_snapshot("4h", "1d", "Суточный срез (4h / 1d)"), cid, True)
                elif txt == "⏳ Продлить сессию (+2ч)":
                    session_end_time = time.time() + SESSION_DURATION
                    send_telegram("🔋 <b>Сессия продлена на 2 часа!</b>", cid, True)
        except Exception as e:
            print(f"Poll err: {e}")
            time.sleep(5)

def loop():
    send_telegram("🚀 <b>ALFA SIGNAL 2.0 запущен (2 часа)!</b>\nКрипта + Forex (EUR/USD, GBP/USD, USD/JPY), суточные графики и расчет под <b>50 USD</b>.", with_menu=True)
    while True:
        for s in CRYPTO_SYMBOLS:
            for t in INTRADAY_TF:
                try:
                    check_signal(s, t, get_crypto(s, t, 250), False)
                except Exception:
                    pass
                time.sleep(0.5)
        for n, tk in FOREX_SYMBOLS.items():
            for t in INTRADAY_TF:
                try:
                    check_signal(n, t, get_forex(tk, t), True)
                except Exception:
                    pass
                time.sleep(0.5)
        time.sleep(90)

if __name__ == "__main__":
    threading.Thread(target=keep_alive, daemon=True).start()
