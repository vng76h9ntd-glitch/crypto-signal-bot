import os
import json
import base64
import time
import threading
import ccxt
import pandas as pd
import requests
from flask import Flask

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_REPO = "vng76h9ntd-glitch/crypto-signal-bot"
CHAT_ID = os.environ.get("CHAT_ID", "891639178")
TG_BASE = "https://api." + "telegram.org/bot"
GH_BASE = ".".join(["https://api", "github", "com/repos/"])
RENDER_URL = os.environ.get("RENDER_EXTERNAL_URL", "")

START_DEPOSIT = 50.0
CRYPTO_SYMBOLS = ["BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "BNB/USDT"]
FOREX_SYMBOLS = {"EUR/USD": "EURUSD=X", "GBP/USD": "GBPUSD=X", "USD/JPY": "JPY=X"}
COMMODITY_SYMBOLS = {"XAU/USD (Золото)": "GC=F", "WTI (Нефть)": "CL=F"}
INTRADAY_TF = ["15m", "1h"]
SWING_TF = ["4h", "1d"]

SESSION_DURATION = 2 * 60 * 60
session_end_time = time.time() + SESSION_DURATION

exchange = ccxt.kraken({"enableRateLimit": True})
sent_signals = set()
pending_offers = {}

def load_portfolio():
    if not GITHUB_TOKEN:
        return START_DEPOSIT, [], []
    try:
        headers = {"Authorization": f"token {GITHUB_TOKEN}"}
        r = requests.get(f"{GH_BASE}{GITHUB_REPO}/contents/portfolio.json", headers=headers, timeout=10)
        if r.status_code == 200:
            raw = base64.b64decode(r.json()["content"]).decode("utf-8")
            data = json.loads(raw)
            return float(data.get("balance", START_DEPOSIT)), data.get("active", []), data.get("closed", [])
    except Exception:
        pass
    return START_DEPOSIT, [], []

def save_portfolio():
    if not GITHUB_TOKEN:
        return
    try:
        headers = {"Authorization": f"token {GITHUB_TOKEN}"}
        url = f"{GH_BASE}{GITHUB_REPO}/contents/portfolio.json"
        sha = None
        r = requests.get(url, headers=headers, timeout=10)
        if r.status_code == 200:
            sha = r.json().get("sha")
        content = json.dumps({"balance": virtual_balance, "active": active_trades, "closed": closed_trades}, ensure_ascii=False, indent=2)
        payload = {"message": "Update portfolio", "content": base64.b64encode(content.encode("utf-8")).decode("utf-8")}
        if sha:
            payload["sha"] = sha
        requests.put(url, headers=headers, json=payload, timeout=10)
    except Exception:
        pass

virtual_balance, active_trades, closed_trades = load_portfolio()
app = Flask(__name__)

@app.route("/")
def health_check():
    mins = max(0, int((session_end_time - time.time()) / 60))
    return f"<h2>ALFA SIGNAL 4.0</h2><p>Balance: {round(virtual_balance, 2)} USD | Left: {mins} min</p>", 200

def get_keyboard():
    return {
        "keyboard": [
            [{"text": "⚡ Скан дня (15m / 1h)"}, {"text": "📅 Суточный скан (4h / 1d)"}],
            [{"text": "📈 Мой портфель"}, {"text": "⏳ Продлить (+2ч)"}, {"text": "ℹ️ Статус"}],
        ],
        "resize_keyboard": True,
    }
def send_telegram(text, chat_id=CHAT_ID, with_menu=False, inline_btn=None):
    if not TELEGRAM_TOKEN:
        return
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if inline_btn:
        payload["reply_markup"] = {"inline_keyboard": [[inline_btn]]}
    elif with_menu:
        payload["reply_markup"] = get_keyboard()
    try:
        requests.post(f"{TG_BASE}{TELEGRAM_TOKEN}/sendMessage", json=payload, timeout=10)
    except Exception:
        pass

def add_indicators(df):
    df["EMA_50"] = df["close"].ewm(span=50, adjust=False).mean()
    df["EMA_200"] = df["close"].ewm(span=200, adjust=False).mean()
    delta = df["close"].diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    df["RSI"] = 100 - (100 / (1 + (gain / loss)))
    tr = pd.concat([df["high"] - df["low"], (df["high"] - df["close"].shift()).abs(), (df["low"] - df["close"].shift()).abs()], axis=1).max(axis=1)
    df["ATR"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    sma20 = df["close"].rolling(20).mean()
    std20 = df["close"].rolling(20).std()
    df["BB_UPPER"] = sma20 + (2 * std20)
    df["BB_LOWER"] = sma20 - (2 * std20)
    macd = df["close"].ewm(span=12, adjust=False).mean() - df["close"].ewm(span=26, adjust=False).mean()
    df["MACD_HIST"] = macd - macd.ewm(span=9, adjust=False).mean()
    return df

def get_crypto(symbol, tf, limit=220):
    bars = exchange.fetch_ohlcv(symbol, timeframe=tf, limit=limit)
    return add_indicators(pd.DataFrame(bars, columns=["timestamp", "open", "high", "low", "close", "volume"]))

def get_yahoo(ticker, tf):
    cfg = {"15m": ("5d", "15m"), "1h": ("1mo", "1h"), "4h": ("3mo", "1h"), "1d": ("1y", "1d")}
    rng, iv = cfg.get(tf, ("1y", "1d"))
    host = ".".join(["https://query1", "finance", "yahoo", "com"])
    url = f"{host}/v8/finance/chart/{ticker}?range={rng}&interval={iv}"
    res = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10).json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    df = pd.DataFrame({"timestamp": res["timestamp"], "open": q["open"], "high": q["high"], "low": q["low"], "close": q["close"]}).dropna()
    if tf == "4h":
        df["dt"] = pd.to_datetime(df["timestamp"], unit="s")
        df = df.set_index("dt").resample("4h").agg({"timestamp": "first", "open": "first", "high": "max", "low": "min", "close": "last"}).dropna().reset_index(drop=True)
    return add_indicators(df)

def calc_risk(symbol, price, sl, asset_type, risk_pct):
    risk = round(virtual_balance * (risk_pct / 100.0), 2)
    dist = abs(price - sl)
    if dist == 0:
        return "", risk
    bal = round(virtual_balance, 1)
    if asset_type == "forex":
        loss_micro = ((dist / price) * 1000) if "JPY" in symbol else (dist * 1000)
        lots = max(0.01, round((risk / loss_micro) * 0.01, 2))
        return f"💼 Объем под {bal} USD: <b>{lots} лота</b> (риск ~{risk} USD)", risk
    pos = min(round((risk / (dist / price)), 1), virtual_balance * 5)
    return f"💼 Позиция под {bal} USD: <b>~{pos} USD</b> (риск ~{risk} USD)", risk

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
    for grp_title, grp_dict, is_fx in [("💱 Валюты (Forex):", FOREX_SYMBOLS, True), ("🥇 Сырье (Commodities):", COMMODITY_SYMBOLS, False)]:
        lines.append(f"\n<b>{grp_title}</b>")
        for name, tick in grp_dict.items():
            try:
                d1 = get_yahoo(tick, tf1).iloc[-1]
                r2 = round(float(get_yahoo(tick, tf2).iloc[-1]["RSI"]), 1)
                dec = (5 if "JPY" not in name else 3) if is_fx else 2
                tr = "📈" if d1["close"] > d1["EMA_200"] else "📉"
                lines.append(f"• <b>{name}</b>: <code>{round(float(d1['close']), dec)}</code> {tr} | RSI {tf1}: <b>{round(float(d1['RSI']), 1)}</b> | {tf2}: <b>{r2}</b>")
            except Exception:
                lines.append(f"• <b>{name}</b>: рынок закрыт/нет данных")
    return "\n".join(lines)
def check_signal(sym, tf, df, asset_type):
    if len(df) < 50:
        return
    c, prev = df.iloc[-2], df.iloc[-3]
    p, rsi, e50, e200, atr = float(c["close"]), float(c["RSI"]), float(c["EMA_50"]), float(c["EMA_200"]), float(c["ATR"])
    bb_l, bb_u, hist, prev_hist = float(c["BB_LOWER"]), float(c["BB_UPPER"]), float(c["MACD_HIST"]), float(prev["MACD_HIST"])
    dec = (5 if "JPY" not in sym else 3) if asset_type == "forex" else (2 if asset_type == "comm" else 4)
    lbl = {"15m": "⚡ 15m", "1h": "🌊 1h", "4h": "⏳ 4h", "1d": "📅 1d"}.get(tf, tf)

    side, mode_tag, risk_pct = None, "", 4.0
    if p > e200 and e50 > e200 and rsi < 33:
        side, mode_tag, risk_pct = "LONG", "🟢 ПО ТРЕНДУ (LONG)", 4.0
    elif p < e200 and e50 < e200 and rsi > 67:
        side, mode_tag, risk_pct = "SHORT", "🔴 ПО ТРЕНДУ (SHORT)", 4.0
    elif p <= bb_l and rsi < 28 and hist > prev_hist:
        side, mode_tag, risk_pct = "LONG", "🔄 РАЗВОРОТ BB+MACD (LONG)", 2.0
    elif p >= bb_u and rsi > 72 and hist < prev_hist:
        side, mode_tag, risk_pct = "SHORT", "🔄 РАЗВОРОТ BB+MACD (SHORT)", 2.0

    if not side:
        return
    key = f"{sym}_{tf}_{side}_{c['timestamp']}"
    if key in sent_signals:
        return
    sent_signals.add(key)

    sl = round(p - atr * 1.5, dec) if side == "LONG" else round(p + atr * 1.5, dec)
    tp = round(p + atr * 2.5, dec) if side == "LONG" else round(p - atr * 2.5, dec)
    advice, risk_usd = calc_risk(sym, p, sl, asset_type, risk_pct)
    oid = str(int(time.time() * 10) % 1000000)
    pending_offers[oid] = {"sym": sym, "side": side, "entry": round(p, dec), "sl": sl, "tp": tp, "risk": risk_usd, "atype": asset_type, "tf": tf}
    btn = {"text": "✅ Взять в тест (Paper)", "callback_data": f"take_{oid}"}
    send_telegram(f"<b>{mode_tag}</b> | <b>{sym}</b> ({lbl})\nВход: <code>{round(p, dec)}</code> | RSI: {round(rsi, 1)}\n🛑 SL: <code>{sl}</code> | 🎯 TP: <code>{tp}</code>\n{advice}", inline_btn=btn)

def update_trades():
    global virtual_balance
    changed = False
    for tr in active_trades[:]:
        try:
            if tr["atype"] == "crypto":
                df = get_crypto(tr["sym"], "15m", 5)
            else:
                tick = FOREX_SYMBOLS.get(tr["sym"]) or COMMODITY_SYMBOLS.get(tr["sym"])
                df = get_yahoo(tick, "15m")
            cur = float(df.iloc[-1]["close"])
            hit_tp = (tr["side"] == "LONG" and cur >= tr["tp"]) or (tr["side"] == "SHORT" and cur <= tr["tp"])
            hit_sl = (tr["side"] == "LONG" and cur <= tr["sl"]) or (tr["side"] == "SHORT" and cur >= tr["sl"])
            if hit_tp or hit_sl:
                pnl = round(tr["risk"] * 1.66, 2) if hit_tp else -tr["risk"]
                virtual_balance = round(virtual_balance + pnl, 2)
                tr["pnl"] = pnl
                closed_trades.append(tr)
                active_trades.remove(tr)
                changed = True
                res_txt = f"🎯 <b>TAKE PROFIT (+{pnl} USD)</b>" if hit_tp else f"🛑 <b>STOP LOSS ({pnl} USD)</b>"
                send_telegram(f"{res_txt}\nСделка: <b>{tr['sym']}</b> ({tr['side']})\nЦена закрытия: <code>{cur}</code>\n💰 Виртуальный баланс: <b>{virtual_balance} USD</b>", with_menu=True)
        except Exception:
            pass
    if changed:
        save_portfolio()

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
        try:
            resp = requests.get(f"{TG_BASE}{TELEGRAM_TOKEN}/getUpdates", params={"offset": offset, "timeout": 20}, timeout=25).json()
            for upd in resp.get("result", []):
                offset = upd["update_id"] + 1
                if "callback_query" in upd:
                    cb = upd["callback_query"]
                    data = cb.get("data", "")
                    if data.startswith("take_"):
                        oid = data.split("_")[1]
                        offer = pending_offers.pop(oid, None)
                        requests.post(f"{TG_BASE}{TELEGRAM_TOKEN}/answerCallbackQuery", json={"callback_query_id": cb["id"], "text": "Сохранено в GitHub!"}, timeout=5)
                        if offer:
                            active_trades.append(offer)
                            save_portfolio()
                            send_telegram(f"📝 <b>Сделка сохранена в портфель:</b>\n{offer['sym']} ({offer['side']}) по {offer['entry']}", with_menu=True)
                    continue
                msg = upd.get("message", {})
                txt, cid = msg.get("text", ""), str(msg.get("chat", {}).get("id", ""))
                if cid != str(CHAT_ID):
                    continue
                if txt in ["/start", "/status", "ℹ️ Статус"]:
                    session_end_time = max(session_end_time, time.time() + 1800)
                    mins = max(0, int((session_end_time - time.time()) / 60))
                    gh_ok = "Включено" if GITHUB_TOKEN else "Без токена"
                    send_telegram(f"✅ <b>ALFA SIGNAL 4.0 активен!</b>\nАктивы: Крипта, Forex, Золото, Нефть\nСохранение истории: <b>{gh_ok}</b>\nДо сна: <b>{mins} мин.</b>", cid, True)
                elif txt in ["/scan", "⚡ Скан дня (15m / 1h)"]:
                    send_telegram("⏳ Сканирую все рынки (15m / 1h)...", cid)
                    send_telegram(make_snapshot("15m", "1h", "Срез внутри дня (15m / 1h)"), cid, True)
                elif txt in ["/daily", "📅 Суточный скан (4h / 1d)"]:
                    send_telegram("⏳ Сканирую суточные графики (4h / 1d)...", cid)
                    for s in CRYPTO_SYMBOLS:
                        for t in SWING_TF:
                            try:
                                check_signal(s, t, get_crypto(s, t, 220), "crypto")
                            except Exception:
                                pass
                    for grp, atype in [(FOREX_SYMBOLS, "forex"), (COMMODITY_SYMBOLS, "comm")]:
                        for n, tk in grp.items():
                            for t in SWING_TF:
                                try:
                                    check_signal(n, t, get_yahoo(tk, t), atype)
                                except Exception:
                                    pass
                    send_telegram(make_snapshot("4h", "1d", "Суточный срез (4h / 1d)"), cid, True)
                elif txt == "📈 Мой портфель":
                    wins = sum(1 for x in closed_trades if x.get("pnl", 0) > 0)
                    act_list = "\n".join([f"• {x['sym']} ({x['side']}) вход {x['entry']}" for x in active_trades]) or "Нет открытых сделок"
                    send_telegram(f"💼 <b>Виртуальный портфель (Cloud)</b>\nБаланс: <b>{virtual_balance} USD</b> (старт {START_DEPOSIT} USD)\nЗакрыто сделок: <b>{len(closed_trades)}</b> (в плюс: <b>{wins}</b>)\n\n<b>Активные позиции:</b>\n{act_list}", cid, True)
                elif txt == "⏳ Продлить (+2ч)":
                    session_end_time = time.time() + SESSION_DURATION
                    send_telegram("🔋 <b>Сессия продлена на 2 часа!</b>", cid, True)
        except Exception:
            time.sleep(5)

def loop():
    send_telegram("🚀 <b>ALFA SIGNAL 4.0 запущен!</b>\nДобавлены <b>Золото (XAU/USD)</b>, <b>Нефть (WTI)</b> и облачное сохранение портфеля.", with_menu=True)
    while True:
        update_trades()
        for s in CRYPTO_SYMBOLS:
            for t in INTRADAY_TF:
                try:
                    check_signal(s, t, get_crypto(s, t, 220), "crypto")
                except Exception:
                    pass
                time.sleep(0.5)
        for grp, atype in [(FOREX_SYMBOLS, "forex"), (COMMODITY_SYMBOLS, "comm")]:
            for n, tk in grp.items():
                for t in INTRADAY_TF:
                    try:
                        check_signal(n, t, get_yahoo(tk, t), atype)
                    except Exception:
                        pass
                    time.sleep(0.5)
        time.sleep(90)

if __name__ == "__main__":
    threading.Thread(target=keep_alive, daemon=True).start()
    threading.Thread(target=listen, daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
