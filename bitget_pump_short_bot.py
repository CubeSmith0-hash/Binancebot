#!/usr/bin/env python3
"""
Bitget USDT-M Futures - Pump sonrası SHORT sinyal botu (sadece sinyal, işlem açmaz)

Mantık:
  1) Son 24 saatteki mumlardan GERÇEK TEPE bulunur.
  2) Pump = tepeden ÖNCEKİ en düşük noktadan tepeye yükseliş (>= PUMP_MIN_PCT).
  3) Tepeden SONRAKİ bir mum, kapanışını tepeden >= DROP_LEVELS düşük yaparsa
     (mum KAPANIŞI baz alınır, kapanmamış mum sayılmaz) short sinyali gelir.
"""

import os
import json
import time
import logging
import requests

# ===================== AYARLAR =====================
PUMP_MIN_PCT = 25.0          # 24 saatte en az %25 yükselmiş olacak
DROP_LEVELS = [10.0]         # Mum kapanışı tepeden en az %10 aşağıda. Çoklu: [10, 15, 20]
MIN_USDT_VOLUME = 1_000_000  # 24s min USDT hacmi (düşürmek için 300_000 yap)
SCAN_INTERVAL_SEC = 30       # Kaç saniyede bir taransın
COOLDOWN_HOURS = 24          # Aynı coin+kademe için tekrar sinyal bekleme süresi
PRODUCT_TYPE = "USDT-FUTURES"
CANDLE_GRANULARITY = "15m"   # 5m, 15m, 30m, 1H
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


sent = load_state()      # "SYMBOL|level" -> son sinyal zamanı
last_checked = {}        # symbol -> en son değerlendirilen kapanmış mum zamanı (gereksiz API çağrısını önler)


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
    """Son 24 saatin mumları: [(ts_ms, high, low, close), ...] eskiden yeniye."""
    limit = min(1000, 24 * 3_600_000 // CANDLE_MS + 4)
    rows = api_get(CANDLES_ENDPOINT, {
        "symbol": symbol,
        "productType": PRODUCT_TYPE,
        "granularity": CANDLE_GRANULARITY,
        "limit": str(limit),
    })
    cutoff = int(time.time() * 1000) - 24 * 3_600_000
    out = [(int(x[0]), float(x[2]), float(x[3]), float(x[4])) for x in rows if int(x[0]) >= cutoff]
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


def find_signal(candles, now_ms, level):
    """
    candles: [(ts, high, low, close)] eskiden yeniye.
    Dönüş: (pump_pct, low_before, peak, peak_ts, sig_candle, drop_pct) ya da None.
    Sadece KAPANMIŞ mumlar sinyal mumu olabilir.
    """
    peak_i = max(range(len(candles)), key=lambda i: candles[i][1])
    peak_ts, peak = candles[peak_i][0], candles[peak_i][1]
    low_before = min(c[2] for c in candles[: peak_i + 1])
    if low_before <= 0:
        return None
    pump_pct = (peak / low_before - 1) * 100
    if pump_pct < PUMP_MIN_PCT:
        return None

    for c in candles[peak_i + 1:]:
        if c[0] + CANDLE_MS > now_ms:      # henüz kapanmamış mum
            continue
        drop_pct = (peak - c[3]) / peak * 100
        if drop_pct >= level:
            return pump_pct, low_before, peak, peak_ts, c, drop_pct
    return None


def scan():
    now = time.time()
    now_ms = int(now * 1000)
    latest_closed_ts = (now_ms // CANDLE_MS) * CANDLE_MS - CANDLE_MS
    tickers = fetch_tickers()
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

        rough_pump = (high / low - 1) * 100   # ön eleme (gerçek hesap mumlarla)
        if best is None or rough_pump > best[1]:
            best = (symbol, rough_pump)
        if vol < MIN_USDT_VOLUME or rough_pump < PUMP_MIN_PCT:
            continue

        pending = [lv for lv in sorted(DROP_LEVELS)
                   if now - sent.get(f"{symbol}|{lv}", 0) >= COOLDOWN_HOURS * 3600]
        if not pending:
            continue
        # Yeni kapanmış mum yoksa tekrar bakmaya gerek yok
        if last_checked.get(symbol) == latest_closed_ts:
            continue

        candidates += 1
        try:
            candles = fetch_candles_24h(symbol)
        except Exception as e:
            log.warning("%s mum çekilemedi: %s", symbol, e)
            continue
        if len(candles) < 4:
            continue
        last_checked[symbol] = latest_closed_ts

        for level in pending:
            res = find_signal(candles, now_ms, level)
            if not res:
                continue
            pump_pct, low_before, peak, peak_ts, c, drop_pct = res
            sent[f"{symbol}|{level}"] = now
            save_state()
            peak_ago = int((now_ms - peak_ts) / 60000)
            close_ago = int((now_ms - (c[0] + CANDLE_MS)) / 60000)
            notify(
                f"🔻 SHORT SİNYALİ: {symbol}\n"
                f"24s pump: +%{pump_pct:.1f} ({low_before} → {peak})\n"
                f"Tepe: {peak} (~{peak_ago} dk önce)\n"
                f"{CANDLE_GRANULARITY} mum kapanışı: {c[3]} (~{close_ago} dk önce)\n"
                f"Tepeden kapanış düşüşü: %{drop_pct:.2f} (kademe: %{level})\n"
                f"Şu anki fiyat: {last}\n"
                f"24s hacim: {vol:,.0f} USDT"
            )

    log.info("%d coin tarandı | aday: %d | en yüksek pump: %s", len(tickers), candidates,
             f"{best[0]} +%{best[1]:.1f}" if best else "yok")


def main():
    log.info("Bot başladı | pump>=%%%s | kapanış düşüşü=%s | mum=%s | tarama=%ss",
             PUMP_MIN_PCT, DROP_LEVELS, CANDLE_GRANULARITY, SCAN_INTERVAL_SEC)
    if os.getenv("SEND_STARTUP", "1") == "1":
        notify(f"✅ Bot çalışıyor. 24s pump>=%{PUMP_MIN_PCT}, "
               f"{CANDLE_GRANULARITY} mum kapanışı tepeden >=%{DROP_LEVELS} düşük")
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
