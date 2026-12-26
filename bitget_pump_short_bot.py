#!/usr/bin/env python3
"""
Bitget USDT-M Futures - Pump sonrası SHORT sinyal botu (sadece sinyal, işlem açmaz)

Mantık:
  1) Son 24s'te dipten tepeye >= PUMP_MIN_PCT yükselen coinler bulunur.
  2) Tepe = son 24 saatin GERÇEK en yüksek noktası (15 dk mumlardan).
  3) Güncel fiyat tepeden >= DROP_MIN_PCT düştüğü ANDA short sinyali gelir.
     (Üst sınır yok. Aynı tepe için tek sinyal; yeni pump = yeni sinyal.)
"""

import os
import json
import time
import logging
import requests

# ===================== AYARLAR =====================
PUMP_MIN_PCT = 15.0          # 24 saatte en az %15 pump (tepeden önceki dipten tepeye)
DROP_MIN_PCT = 10.0          # Tepeden en az %10 düştüğü an sinyal
MIN_USDT_VOLUME = 1_000_000  # 24s min USDT hacmi (düşürmek için 300_000)
SCAN_INTERVAL_SEC = 30       # Kaç saniyede bir taransın
PRODUCT_TYPE = "USDT-FUTURES"
CANDLE_GRANULARITY = "15m"   # Tepeyi bulmak için mum aralığı: 5m, 15m, 30m, 1H
# ===================================================

CANDLE_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1H": 3_600_000}[CANDLE_GRANULARITY]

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


sent = load_state()   # "SYMBOL|peak_ts" -> sinyal zamanı


def prune_state(now):
    old = [k for k, v in sent.items() if now - v > 48 * 3600]
    for k in old:
        del sent[k]
    if old:
        save_state()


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
    """Son 24 saatin mumları: [(ts_ms, high, low), ...] eskiden yeniye."""
    limit = min(1000, 24 * 3_600_000 // CANDLE_MS + 4)
    rows = api_get(CANDLES_ENDPOINT, {
        "symbol": symbol,
        "productType": PRODUCT_TYPE,
        "granularity": CANDLE_GRANULARITY,
        "limit": str(limit),
    })
    cutoff = int(time.time() * 1000) - 24 * 3_600_000
    out = [(int(x[0]), float(x[2]), float(x[3])) for x in rows if int(x[0]) >= cutoff]
    out.sort(key=lambda c: c[0])
    return out


def notify(text: str):
    print("\n" + "=" * 50 + f"\n{text}\n" + "=" * 50)
    if not (TG_TOKEN and TG_CHAT_ID):
        log.error("TELEGRAM_TOKEN / TELEGRAM_CHAT_ID secret'ı BOŞ geliyor! "
                  "(token var mı: %s, chat id var mı: %s)", bool(TG_TOKEN), bool(TG_CHAT_ID))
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


def fp(x):
    return f"{x:.6g}"


def evaluate(candles, last):
    """
    Gerçek tepeyi bulur; pump ve tepeden düşüşü hesaplar.
    Dönüş: (pump_pct, drop_pct, low_before, peak, peak_ts) ya da None.
    """
    if len(candles) < 4:
        return None
    peak_i = max(range(len(candles)), key=lambda i: candles[i][1])
    peak_ts, peak = candles[peak_i][0], candles[peak_i][1]
    peak = max(peak, last)                       # fiyat tepeyi geçtiyse tepe güncellenir
    low_before = min(c[2] for c in candles[: peak_i + 1])
    if low_before <= 0 or peak <= 0:
        return None
    pump = (peak / low_before - 1) * 100
    drop = (peak - last) / peak * 100
    return pump, drop, low_before, peak, peak_ts


def scan():
    now = time.time()
    prune_state(now)
    tickers = fetch_tickers()
    best, candidates = None, 0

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

        # Hızlı ön eleme (ticker'dan). Gerçek hesap mumlarla yapılır.
        rough_pump = (high / low - 1) * 100
        rough_drop = (high - last) / high * 100
        if best is None or rough_pump > best[1]:
            best = (symbol, rough_pump, rough_drop)
        if vol < MIN_USDT_VOLUME or rough_pump < PUMP_MIN_PCT or rough_drop < DROP_MIN_PCT:
            continue

        candidates += 1
        try:
            candles = fetch_candles_24h(symbol)
        except Exception as e:
            log.warning("%s mum çekilemedi: %s", symbol, e)
            continue
        time.sleep(0.05)

        res = evaluate(candles, last)
        if not res:
            continue
        pump, drop, low_before, peak, peak_ts = res
        if pump < PUMP_MIN_PCT or drop < DROP_MIN_PCT:
            continue

        key = f"{symbol}|{peak_ts}"
        if key in sent:
            continue
        sent[key] = now
        save_state()
        peak_ago = int((now * 1000 - peak_ts) / 60000)
        notify(
            f"🔻 SHORT SİNYALİ: {symbol}\n"
            f"24s pump: +%{pump:.1f} ({fp(low_before)} → {fp(peak)})\n"
            f"Tepe: {fp(peak)} (~{peak_ago} dk önce)\n"
            f"Şu an: {fp(last)}\n"
            f"Tepeden düşüş: %{drop:.2f}\n"
            f"24s hacim: {vol:,.0f} USDT"
        )

    log.info("%d coin tarandı | aday: %d | en yüksek pump: %s", len(tickers), candidates,
             f"{best[0]} +%{best[1]:.1f} (tepeden -%{best[2]:.1f})" if best else "yok")


def main():
    log.info("Bot başladı | pump>=%%%s | tepeden düşüş>=%%%s | tarama=%ss",
             PUMP_MIN_PCT, DROP_MIN_PCT, SCAN_INTERVAL_SEC)
    if os.getenv("SEND_STARTUP", "1") == "1":
        notify(f"✅ Bot çalışıyor. 24s pump>=%{PUMP_MIN_PCT} | tepeden düşüş>=%{DROP_MIN_PCT}")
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
