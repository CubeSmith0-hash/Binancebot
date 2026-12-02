#!/usr/bin/env python3
"""
Bitget USDT-M Futures - 15 dakikalık PUMP tarayıcı

- Tüm USDT-M pariteleri sürekli tarar
- Mum kapanmasını BEKLEMEZ: anlık fiyat, 15m mumun açılışına göre
  en az %16 yükselirse anında sinyal verir
- Her coin için aynı mumda sadece 1 kez sinyal atar

Kurulum:   pip install requests
Çalıştır:  python bitget_pump_bot.py

Opsiyonel Telegram (ortam değişkeni):
  TG_TOKEN=bot_token  TG_CHAT_ID=chat_id
"""

import os
import time
import threading
from datetime import datetime

import requests

# ---------------- AYARLAR ----------------
THRESHOLD_PCT = 16.0        # minimum yükseliş % (15m mum açılışına göre)
POLL_SECONDS = 2.0          # tüm tickerları çekme sıklığı
CANDLE_MS = 15 * 60 * 1000  # 15 dakika
BASE = "https://api.bitget.com"
PRODUCT_TYPE = "USDT-FUTURES"
TG_TOKEN = os.getenv("TG_TOKEN")
TG_CHAT_ID = os.getenv("TG_CHAT_ID")
# ------------------------------------------

session = requests.Session()
lock = threading.Lock()

opens = {}     # symbol -> (candle_id, open_price)
alerted = {}   # symbol -> candle_id (o mumda sinyal atıldı)


def now_ms():
    return int(time.time() * 1000)


def candle_id(ts_ms=None):
    return (ts_ms or now_ms()) // CANDLE_MS


def get_tickers():
    r = session.get(
        f"{BASE}/api/v2/mix/market/tickers",
        params={"productType": PRODUCT_TYPE},
        timeout=10,
    )
    r.raise_for_status()
    j = r.json()
    if j.get("code") != "00000":
        raise RuntimeError(j)
    return j["data"]


def fetch_real_open(symbol):
    """Güncel 15m mumun gerçek açılış fiyatını çeker."""
    r = session.get(
        f"{BASE}/api/v2/mix/market/candles",
        params={
            "symbol": symbol,
            "productType": PRODUCT_TYPE,
            "granularity": "15m",
            "limit": "1",
        },
        timeout=10,
    )
    r.raise_for_status()
    j = r.json()
    if j.get("code") != "00000" or not j.get("data"):
        return None
    c = j["data"][-1]  # [ts, open, high, low, close, vol, quoteVol]
    return candle_id(int(c[0])), float(c[1])


def backfill_opens(symbols):
    """Bot başlarken mumun gerçek açılışlarını arka planda doldurur
    (rate limit için yavaş yavaş)."""
    for s in symbols:
        try:
            res = fetch_real_open(s)
            if res:
                cid, op = res
                with lock:
                    cur = opens.get(s)
                    # sadece hâlâ aynı mumdaysak güncelle
                    if cur is None or cur[0] == cid:
                        opens[s] = (cid, op)
        except Exception:
            pass
        time.sleep(0.1)  # ~10 istek/sn


def send_telegram(text):
    if not (TG_TOKEN and TG_CHAT_ID):
        return
    try:
        session.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": text},
            timeout=10,
        )
    except Exception as e:
        print("Telegram hatası:", e)


def signal(symbol, open_p, last_p, pct):
    t = datetime.now().strftime("%H:%M:%S")
    msg = (
        f"🚀 PUMP SİNYALİ\n"
        f"Coin: {symbol}\n"
        f"15m Açılış: {open_p}\n"
        f"Anlık: {last_p}\n"
        f"Yükseliş: %{pct:.2f}\n"
        f"Saat: {t}"
    )
    print("\n" + msg + "\n", flush=True)
    threading.Thread(target=send_telegram, args=(msg,), daemon=True).start()


def main():
    print(f"Bot başladı | eşik: %{THRESHOLD_PCT} | 15m | Bitget USDT-M")
    backfilled = False
    last_cid = None

    while True:
        try:
            tickers = get_tickers()
            cid = candle_id()

            # Yeni 15m mum başladıysa: açılışı ilk görülen fiyat olarak al
            if cid != last_cid:
                with lock:
                    for t in tickers:
                        try:
                            opens[t["symbol"]] = (cid, float(t["lastPr"]))
                        except Exception:
                            pass
                last_cid = cid
                if not backfilled:
                    backfilled = True
                    syms = [t["symbol"] for t in tickers]
                    threading.Thread(
                        target=backfill_opens, args=(syms,), daemon=True
                    ).start()
                print(f"[{datetime.now():%H:%M:%S}] Yeni 15m mum | "
                      f"{len(tickers)} parite taranıyor", flush=True)

            for t in tickers:
                sym = t["symbol"]
                try:
                    last_p = float(t["lastPr"])
                except Exception:
                    continue
                with lock:
                    o = opens.get(sym)
                if not o or o[0] != cid or o[1] <= 0:
                    continue
                pct = (last_p - o[1]) / o[1] * 100
                if pct >= THRESHOLD_PCT and alerted.get(sym) != cid:
                    alerted[sym] = cid
                    signal(sym, o[1], last_p, pct)

        except Exception as e:
            print("Hata:", e, flush=True)
            time.sleep(3)

        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
