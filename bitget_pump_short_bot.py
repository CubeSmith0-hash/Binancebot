#!/usr/bin/env python3
"""
Bitget USDT-M Futures - Pump sonrası SHORT sinyal botu
Sadece SİNYAL verir, otomatik işlem açmaz.

Kurulum:   pip install requests
Çalıştır:  python bitget_pump_short_bot.py

Telegram bildirimi için (opsiyonel):
  export TG_TOKEN="bot_token"
  export TG_CHAT_ID="chat_id"
"""

import os
import json
import time
import logging
import requests

# ===================== AYARLAR =====================
PUMP_MIN_PCT = 17.0        # 24s içinde en az %X pump yapmış coinler (low24h -> high24h)
DROP_FROM_TOP_PCT = 10.0    # Tepeden %X düşünce SHORT sinyali
# Birden fazla kademe istersen: [8, 12, 16] gibi. Her kademe için bir kez sinyal verir.
DROP_LEVELS = [DROP_FROM_TOP_PCT]
MAX_DROP_PCT = 40.0        # Tepeden bundan fazla düştüyse sinyal verme (çok geç)
MIN_USDT_VOLUME = 1_000_000  # 24s min USDT hacmi (illikit coinleri ele)
SCAN_INTERVAL_SEC = 30     # Kaç saniyede bir tarasın
COOLDOWN_HOURS = 24        # Aynı coin+kademe için tekrar sinyal bekleme süresi
PRODUCT_TYPE = "USDT-FUTURES"
# ===================================================

BASE_URL = "https://api.bitget.com"
TICKERS_ENDPOINT = "/api/v2/mix/market/tickers"

TG_TOKEN = os.getenv("TELEGRAM_TOKEN") or os.getenv("TG_TOKEN")
TG_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TG_CHAT_ID")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("bot")

STATE_FILE = os.getenv("STATE_FILE", "state.json")
# GitHub Actions için: kaç dakika çalışıp çıksın (0 = sonsuz)
MAX_RUNTIME_MIN = int(os.getenv("LOOP_MINUTES") or os.getenv("MAX_RUNTIME_MIN") or "0")


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state():
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(sent, f)
    except Exception as e:
        log.warning("State kaydedilemedi: %s", e)


# "SYMBOL|level" -> son sinyal zamanı
sent = load_state()


def fetch_tickers():
    r = requests.get(
        BASE_URL + TICKERS_ENDPOINT,
        params={"productType": PRODUCT_TYPE},
        timeout=10,
    )
    r.raise_for_status()
    js = r.json()
    if js.get("code") != "00000":
        raise RuntimeError(f"API hata: {js}")
    return js["data"]


def notify(text: str):
    print("\n" + "=" * 50 + f"\n{text}\n" + "=" * 50)
    if TG_TOKEN and TG_CHAT_ID:
        try:
            requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                data={"chat_id": TG_CHAT_ID, "text": text},
                timeout=10,
            )
        except Exception as e:
            log.warning("Telegram gönderilemedi: %s", e)


def scan():
    now = time.time()
    tickers = fetch_tickers()
    best = None
    for t in tickers:
        try:
            symbol = t["symbol"]
            last = float(t["lastPr"])
            high = float(t["high24h"])
            low = float(t["low24h"])
            vol = float(t.get("usdtVolume") or 0)
        except (KeyError, ValueError, TypeError):
            continue

        if low <= 0 or high <= 0 or vol < MIN_USDT_VOLUME:
            continue

        pump_pct = (high / low - 1) * 100
        if best is None or pump_pct > best[1]:
            best = (symbol, pump_pct, (high - last) / high * 100)
        if pump_pct < PUMP_MIN_PCT:
            continue

        drop_pct = (high - last) / high * 100
        if drop_pct > MAX_DROP_PCT:
            continue

        for level in sorted(DROP_LEVELS):
            if drop_pct < level:
                continue
            key = f"{symbol}|{level}"
            if now - sent.get(key, 0) < COOLDOWN_HOURS * 3600:
                continue
            sent[key] = now
            save_state()
            notify(
                f"🔻 SHORT SİNYALİ: {symbol}\n"
                f"24s pump: +%{pump_pct:.1f}\n"
                f"Tepe: {high}\n"
                f"Şu an: {last}\n"
                f"Tepeden düşüş: %{drop_pct:.2f} (kademe: %{level})\n"
                f"24s hacim: {vol:,.0f} USDT"
            )

    log.info("%d coin tarandı | en yüksek pump: %s", len(tickers),
             f"{best[0]} +%{best[1]:.1f} (tepeden -%{best[2]:.1f})" if best else "yok")


def main():
    log.info(
        "Bot başladı | pump>=%%%s | düşüş kademeleri=%s | tarama=%ss",
        PUMP_MIN_PCT, DROP_LEVELS, SCAN_INTERVAL_SEC,
    )
    if os.getenv("SEND_STARTUP", "1") == "1":
        notify(f"✅ Bot çalışıyor. Pump>=%{PUMP_MIN_PCT}, düşüş={DROP_LEVELS}")
    start = time.time()
    while True:
        try:
            scan()
        except Exception as e:
            log.error("Tarama hatası: %s", e)
        if MAX_RUNTIME_MIN and time.time() - start >= MAX_RUNTIME_MIN * 60:
            log.info("Süre doldu, çıkılıyor.")
            break
        time.sleep(SCAN_INTERVAL_SEC)


if __name__ == "__main__":
    main()
