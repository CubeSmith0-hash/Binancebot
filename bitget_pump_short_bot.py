#!/usr/bin/env python3
"""
Bitget USDT-M Futures - Pump sonrası SHORT sinyal botu (sadece sinyal, işlem açmaz)

Mantık:
  1) Son 24 saatteki 15 dk mumlardan GERÇEK TEPE bulunur.
  2) Pump = tepeden ÖNCEKİ en düşük noktadan tepeye yükseliş (>= PUMP_MIN_PCT).
  3) Güncel fiyat tepeden >= DROP_LEVELS kadar düştüğü ANDA short sinyali gelir.
"""

import os
import json
import time
import logging
import requests

# ===================== AYARLAR =====================
PUMP_MIN_PCT = 25.0          # 24 saatte en az %25 yükselmiş olacak
DROP_LEVELS = [10.0]         # Tepeden en az %10 düşünce sinyal. Çoklu: [10, 15, 20]
MAX_DROP_PCT = 40.0         # Tepeden %15'ten fazla düşmüşse sinyal verme (geç kalınmış sayılır)
MIN_USDT_VOLUME = 1_000_000  # 24s min USDT hacmi (düşürmek için 300_000 yap)
SCAN_INTERVAL_SEC = 30       # Kaç saniyede bir taransın
COOLDOWN_HOURS = 24          # Aynı coin+kademe için tekrar sinyal bekleme süresi
PRODUCT_TYPE = "USDT-FUTURES"
CANDLE_GRANULARITY = "15m"
# ===================================================

BASE_URL = "https://api.bitget.com"
TICKERS_ENDPOINT = "/api/v2/mix/market/tickers"
CANDLES_ENDPOINT = "/api/v2/mix/market/candles"

TG_TOKEN = os.getenv("TELEGRAM_TOKEN") or os.getenv("TG_TOKEN")
TG_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TG_CHAT_ID")
STATE_FILE = os.getenv("STATE_FILE", "state.json")
MAX_RUNTIME_MIN = int(os.getenv("LOOP_MINUTES") or os.getenv("MAX_RUNTIME_MIN") or "0")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("bot")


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


sent = load_state()  # "SYMBOL|level" -> son sinyal zamanı


def api_get(path, params):
    r = requests.get(BASE_URL + path, params=params, timeout=10)
    r.raise_for_status()
    js = r.json()
    if js.get("code") != "00000":
        raise RuntimeError(f"API hata: {js}")
    return js["data"]


def fetch_tickers():
    return api_get(TICKERS_ENDPOINT, {"productType": PRODUCT_TYPE})


def fetch_candles_24h(symbol):
    """Son 24 saatin 15 dk mumları: [(ts_ms, high, low), ...] eskiden yeniye."""
    rows = api_get(CANDLES_ENDPOINT, {
        "symbol": symbol,
        "productType": PRODUCT_TYPE,
        "granularity": CANDLE_GRANULARITY,
        "limit": "100",
    })
    cutoff = int(time.time() * 1000) - 24 * 3600 * 1000
    out = [(int(x[0]), float(x[2]), float(x[3])) for x in rows if int(x[0]) >= cutoff]
    out.sort(key=lambda c: c[0])
    return out


def notify(text: str):
    print("\n" + "=" * 50 + f"\n{text}\n" + "=" * 50)
    if not (TG_TOKEN and TG_CHAT_ID):
        log.error("TELEGRAM_TOKEN / TELEGRAM_CHAT_ID secret'ı BOŞ geliyor! "
                  "(token var mı: %s, chat id var mı: %s)",
                  bool(TG_TOKEN), bool(TG_CHAT_ID))
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN.strip()}/sendMessage",
            data={"chat_id": TG_CHAT_ID.strip(), "text": text},
            timeout=10,
        )
        if r.ok:
            log.info("Telegram mesajı gönderildi.")
        else:
            log.error("Telegram HATA %s: %s", r.status_code, r.text)
    except Exception as e:
        log.error("Telegram gönderilemedi: %s", e)


def scan():
    now = time.time()
    tickers = fetch_tickers()
    min_level = min(DROP_LEVELS)
    best = None
    candidates = 0

    for t in tickers:
        try:
            symbol = t["symbol"]
            last = float(t["lastPr"])
            high = float(t["high24h"])
            low = float(t["low24h"])
            vol = float(t.get("usdtVolume") or t.get("quoteVolume") or 0)
        except (KeyError, ValueError, TypeError):
            continue
        if low <= 0 or high <= 0 or last <= 0:
            continue

        # Hızlı ön eleme (ticker'dan). Gerçek hesap mumlarla aşağıda yapılır.
        rough_pump = (high / low - 1) * 100
        rough_drop = (high - last) / high * 100
        if best is None or rough_pump > best[1]:
            best = (symbol, rough_pump, rough_drop)
        if vol < MIN_USDT_VOLUME or rough_pump < PUMP_MIN_PCT or rough_drop < min_level:
            continue

        # Zaten sinyali verilmiş tüm kademeler için cooldown'daysa mum çekme
        pending = [lv for lv in sorted(DROP_LEVELS)
                   if now - sent.get(f"{symbol}|{lv}", 0) >= COOLDOWN_HOURS * 3600]
        if not pending:
            continue

        candidates += 1
        try:
            candles = fetch_candles_24h(symbol)
        except Exception as e:
            log.warning("%s mum çekilemedi: %s", symbol, e)
            continue
        if len(candles) < 4:
            continue

        # Son 24 saatin GERÇEK tepesi ve o tepeden ÖNCEKİ dip
        peak_i = max(range(len(candles)), key=lambda i: candles[i][1])
        peak_ts, peak, _ = candles[peak_i]
        low_before = min(c[2] for c in candles[: peak_i + 1])
        if low_before <= 0:
            continue

        pump_pct = (peak / low_before - 1) * 100
        drop_pct = (peak - last) / peak * 100
        if pump_pct < PUMP_MIN_PCT or drop_pct > MAX_DROP_PCT:
            continue

        mins_ago = int((now * 1000 - peak_ts) / 60000)
        for level in pending:
            if drop_pct < level:
                continue
            sent[f"{symbol}|{level}"] = now
            save_state()
            notify(
                f"🔻 SHORT SİNYALİ: {symbol}\n"
                f"24s pump: +%{pump_pct:.1f} ({low_before} → {peak})\n"
                f"Tepe: {peak} (~{mins_ago} dk önce)\n"
                f"Şu an: {last}\n"
                f"Tepeden düşüş: %{drop_pct:.2f} (kademe: %{level})\n"
                f"24s hacim: {vol:,.0f} USDT"
            )

    log.info("%d coin tarandı | aday: %d | en yüksek pump: %s", len(tickers), candidates,
             f"{best[0]} +%{best[1]:.1f} (tepeden -%{best[2]:.1f})" if best else "yok")


def main():
    log.info("Bot başladı | pump>=%%%s | düşüş kademeleri=%s | tarama=%ss",
             PUMP_MIN_PCT, DROP_LEVELS, SCAN_INTERVAL_SEC)
    if os.getenv("SEND_STARTUP", "1") == "1":
        notify(f"✅ Bot çalışıyor. 24s pump>=%{PUMP_MIN_PCT}, tepeden düşüş>={DROP_LEVELS}")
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
