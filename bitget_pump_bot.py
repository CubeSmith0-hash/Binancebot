import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta

import requests

TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

INTERVAL = "15m"
INTERVAL_MS = 15 * 60 * 1000
LOOKBACK = 20        # ortalama hacim için önceki mum sayısı
VOL_MULT = 5.0       # son mum hacmi ortalamanın en az kaç katı olmalı
PRICE_PCT = 3.0      # son mumda en az % kaç artış (açılış -> kapanış)
MIN_AVG_VOL = 200    # önceki mumların ortalama hacmi (USDT), bunun altı elenir
TZ = timezone(timedelta(hours=3))
MAX_LATE_MIN = 4
AGE_GATE = True      # elle test ederken False yapın
STATE_FILE = "sent_signals.json"

BASE = "https://api.bitget.com"
PRODUCT = "USDT-FUTURES"

STABLES = {
    "USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "USDE", "USD1",
    "AEUR", "EUR", "EURI", "TRY", "GBP", "BRL", "RUB", "UAH", "XUSD",
}
NON_CRYPTO = {"PAXG", "XAUT"}

_lock = threading.Lock()
_next_request = 0.0


def throttle():
    """Bitget limiti 20 istek/sn; güvenli olsun diye ~15 istek/sn."""
    global _next_request
    with _lock:
        now = time.monotonic()
        wait = max(0.0, _next_request - now)
        _next_request = max(now, _next_request) + 1 / 15
    time.sleep(wait)


def get(path, params):
    for attempt in range(3):
        throttle()
        try:
            r = requests.get(BASE + path, params=params, timeout=20)
            if r.status_code == 200:
                body = r.json()
                if body.get("code") == "00000":
                    return body.get("data")
                print("Bitget hata:", body.get("code"), body.get("msg"), params)
                return None
            print("HTTP", r.status_code, path, params.get("symbol", ""))
            if r.status_code != 429 and r.status_code < 500:
                return None
        except (requests.RequestException, ValueError) as e:
            print("hata", path, e)
        time.sleep(1 + attempt)
    return None


def keep(s):
    base = s.get("baseCoin", "")
    return (
        s.get("quoteCoin") == "USDT"
        and s.get("symbolStatus") == "normal"
        and s.get("symbolType") == "perpetual"
        and s.get("isRwa") != "YES"      # hisse, emtia vb. elenir
        and base not in STABLES
        and base not in NON_CRYPTO
    )


def check(symbol, candle_open):
    k = get("/api/v2/mix/market/candles", {
        "symbol": symbol, "productType": PRODUCT,
        "granularity": INTERVAL, "limit": LOOKBACK + 3,
    })
    if not k:
        return None
    # [açılış zamanı, açılış, yüksek, düşük, kapanış, coin hacmi, USDT hacmi]
    closed = sorted(
        (c for c in k if int(c[0]) <= candle_open), key=lambda c: int(c[0])
    )
    if len(closed) < LOOKBACK + 1 or int(closed[-1][0]) != candle_open:
        return None
    last = closed[-1]
    prev = closed[-LOOKBACK - 1:-1]
    o, cl = float(last[1]), float(last[4])
    if o <= 0:
        return None
    pct = (cl / o - 1) * 100
    if pct < PRICE_PCT:
        return None
    avg = sum(float(c[6]) for c in prev) / len(prev)
    if avg < MIN_AVG_VOL:
        return None
    mult = float(last[6]) / avg
    if mult < VOL_MULT:
        return None
    return symbol, cl, pct, mult, candle_open + INTERVAL_MS


def fmt(p):
    text = f"{p:.8f}" if p < 1 else f"{p:.4f}"
    return text.rstrip("0").rstrip(".")


def fmt_vol(v):
    if v >= 1e6:
        return f"{v / 1e6:.2f}M"
    if v >= 1e3:
        return f"{v / 1e3:.0f}K"
    return f"{v:.0f}"


def send(text):
    for _ in range(3):
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                json={"chat_id": CHAT_ID, "text": text},
                timeout=15,
            )
            print("telegram:", r.status_code)
            if r.status_code == 200:
                return True
            if r.status_code == 429:
                time.sleep(r.json().get("parameters", {}).get("retry_after", 3) + 1)
                continue
            return False
        except requests.RequestException:
            time.sleep(2)
    return False


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    # 1 günden eski kayıtları sil
    limit = time.time() * 1000 - 86_400_000
    state = {k: v for k, v in state.items() if int(k.rsplit("_", 1)[1]) > limit}
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f)
    except OSError as e:
        print("hafıza kaydedilemedi:", e)


def main():
    now_ms = int(time.time() * 1000)
    age_min = (now_ms % INTERVAL_MS) / 60000
    if AGE_GATE and age_min > MAX_LATE_MIN:
        print(f"mum yeni kapanmadı ({age_min:.0f} dk geçmiş), atlandı")
        return
    # en son kapanan mumun açılış zamanı
    candle_open = now_ms - now_ms % INTERVAL_MS - INTERVAL_MS

    contracts = get("/api/v2/mix/market/contracts", {"productType": PRODUCT})
    if not contracts:
        print("Borsa verisi alınamadı")
        return
    symbols = [s["symbol"] for s in contracts if keep(s)]
    print(f"[bitget usdt-m] {len(contracts)} parite var, {len(symbols)} coin taranıyor")

    tick = get("/api/v2/mix/market/tickers", {"productType": PRODUCT}) or []
    vol24 = {t["symbol"]: float(t.get("usdtVolume") or 0) for t in tick}

    with ThreadPoolExecutor(max_workers=10) as ex:
        results = [r for r in ex.map(lambda s: check(s, candle_open), symbols) if r]
    print(f"{len(results)} pump sinyali")

    state = load_state()
    for symbol, price, pct, mult, close_ms in results:
        key = f"{symbol}_{close_ms}"
        if key in state:
            continue
        late = int((time.time() * 1000 - close_ms) / 60000)
        note = f"\n(Bildirim {late} dk gecikmeli geldi)" if late > 2 else ""
        sent = send(
            f"🚀 PUMP {symbol} (Bitget USDT-M)\n"
            f"Saat: {datetime.now(TZ):%H:%M}\n"
            f"Fiyat: {fmt(price)}\n"
            f"15 dk: +{pct:.1f}%\n"
            f"Hacim: {mult:.1f}x ortalama\n"
            f"24s hacim: {fmt_vol(vol24.get(symbol, 0))}"
            f"{note}"
        )
        if sent:
            state[key] = True
            save_state(state)
        time.sleep(0.5)


def run_forever():
    # RUN_MINUTES = 0 ise hiç durmaz (VPS / bilgisayar)
    run_minutes = float(os.environ.get("RUN_MINUTES", "0"))
    end = time.time() + run_minutes * 60 if run_minutes else float("inf")
    while True:
        try:
            main()
        except Exception as e:
            print("tarama hatası:", type(e).__name__, e)
        # sonraki mum kapanışından 10 sn sonra tekrar tara
        next_run = (time.time() // 900 + 1) * 900 + 10
        if next_run > end:
            break
        time.sleep(max(0, next_run - time.time()))


if __name__ == "__main__":
    run_forever()
