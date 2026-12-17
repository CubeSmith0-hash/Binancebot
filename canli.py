import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta

import requests

TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

LOOP_MINUTES = int(os.environ.get("LOOP_MINUTES", "330"))  # ne kadar süre çalışsın
MIN_PCT = 10.0             # 5dk mum (kapanış/açılış) en az % kaç yükselmeli
MAX_PCT = 999.0            # en fazla % kaç
MIN_CANDLE_VOL = 0         # mumdaki en az USDT hacim (0 = kapalı)
MIN_24H_VOL = 50_000       # 24 saatlik USDT hacmi bunun altındaki coinler taranmaz
CANDLE_SEC = 300           # 5 dakika
CLOSE_DELAY = 2            # mum kapandıktan kaç sn sonra taransın
REQ_PER_SEC = 15           # Bitget limiti 20/sn, güvenli pay bırakıldı
WORKERS = 8
TZ = timezone(timedelta(hours=3))
STATE_FILE = "canli_state.json"

# Bitget USDT-M Futures
HOST = "https://api.bitget.com"
TICKER_PATH = "/api/v2/mix/market/tickers"
CANDLE_PATH = "/api/v2/mix/market/candles"
PRODUCT = "USDT-FUTURES"

STABLES = {
    "USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "USDE", "USD1",
    "AEUR", "EUR", "EURI", "TRY", "GBP", "BRL", "RUB", "UAH", "XUSD",
}
NON_CRYPTO = {"PAXG", "XAUT"}

LAST_ALERT = {}   # sembol -> en son sinyal verilen mumun açılış zamanı (ms)

_rate_lock = threading.Lock()
_next_slot = [0.0]


def throttle():
    """Saniyedeki istek sayısını REQ_PER_SEC ile sınırlar."""
    with _rate_lock:
        now = time.time()
        slot = max(now, _next_slot[0])
        _next_slot[0] = slot + 1.0 / REQ_PER_SEC
    wait = slot - now
    if wait > 0:
        time.sleep(wait)


def keep(sym):
    if not sym.endswith("USDT"):
        return False
    base = sym[:-4]
    return base not in STABLES and base not in NON_CRYPTO


def fmt(p):
    if p < 1:
        return f"{p:.8f}".rstrip("0").rstrip(".")
    return f"{p:.4f}".rstrip("0").rstrip(".")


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
            if r.status_code == 429:
                time.sleep(r.json().get("parameters", {}).get("retry_after", 3) + 1)
                continue
            return
        except requests.RequestException:
            time.sleep(2)


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                return {k: int(v) for k, v in json.load(f).items()}
        except (OSError, ValueError):
            pass
    return {}


def save_state():
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(LAST_ALERT, f)
    except OSError as e:
        print("state yazılamadı", e)


def get_symbols():
    """24s hacmi yeterli olan USDT-M sembollerini döndürür (sembol -> 24s hacim)."""
    try:
        r = requests.get(HOST + TICKER_PATH, params={"productType": PRODUCT}, timeout=15)
        body = r.json()
    except (requests.RequestException, ValueError) as e:
        print("ticker hatası", e)
        return None
    if body.get("code") != "00000":
        print("API hatası:", body.get("code"), body.get("msg"))
        return None
    out = {}
    for t in body.get("data", []):
        try:
            sym = t["symbol"]
            vol = float(t.get("usdtVolume") or t.get("quoteVolume") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if keep(sym) and vol >= MIN_24H_VOL:
            out[sym] = vol
    return out


def fetch_closed_candle(sym, closed_ts):
    """Az önce kapanan 5dk mumu (açılış zamanı = closed_ts ms) döndürür."""
    for attempt in range(3):
        throttle()
        try:
            r = requests.get(
                HOST + CANDLE_PATH,
                params={"symbol": sym, "productType": PRODUCT,
                        "granularity": "5m", "limit": "3"},
                timeout=10,
            )
            if r.status_code == 429:
                time.sleep(1 + attempt)
                continue
            body = r.json()
            if body.get("code") != "00000":
                return None
            for c in body.get("data", []):
                if int(c[0]) == closed_ts:
                    o, h, l, cl = float(c[1]), float(c[2]), float(c[3]), float(c[4])
                    qv = float(c[6]) if len(c) > 6 else 0.0
                    return o, h, l, cl, qv
            return None
        except (requests.RequestException, ValueError, IndexError):
            time.sleep(0.5)
    return None


def check(sym, closed_ts):
    if LAST_ALERT.get(sym) == closed_ts:
        return None
    c = fetch_closed_candle(sym, closed_ts)
    if not c:
        return None
    o, h, l, cl, qv = c
    if o <= 0:
        return None
    pct = (cl / o - 1) * 100          # grafikteki parantez içi değer
    if pct < MIN_PCT or pct > MAX_PCT:
        return None
    if qv < MIN_CANDLE_VOL:
        return None
    return sym, o, cl, pct, qv


def scan(closed_ts):
    symbols = get_symbols()
    if not symbols:
        print("sembol listesi alınamadı")
        return
    print(f"{len(symbols)} sembol taranıyor...", flush=True)
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        results = [r for r in ex.map(lambda s: check(s, closed_ts), symbols) if r]
    for sym, o, cl, pct, qv in sorted(results, key=lambda x: -x[3]):
        LAST_ALERT[sym] = closed_ts
        save_state()
        t_open = datetime.fromtimestamp(closed_ts / 1000, TZ).strftime("%H:%M")
        t_close = datetime.fromtimestamp(closed_ts / 1000 + CANDLE_SEC, TZ).strftime("%H:%M")
        send(
            f"🚀 5DK MUM +{pct:.2f}% {sym} (Bitget Vadeli)\n"
            f"Mum: {t_open} → {t_close}\n"
            f"Açılış: {fmt(o)}\n"
            f"Kapanış: {fmt(cl)}\n"
            f"Mum hacmi: {fmt_vol(qv)} USDT\n"
            f"24s hacim: {fmt_vol(symbols[sym])}"
        )
    print(f"tarama bitti, {len(results)} sinyal", flush=True)


def main():
    LAST_ALERT.update(load_state())
    save_state()

    end = time.time() + LOOP_MINUTES * 60
    print(f"5dk mum kapanış taraması başladı (min %{MIN_PCT})", flush=True)
    while True:
        now = time.time()
        next_close = (int(now) // CANDLE_SEC + 1) * CANDLE_SEC   # bir sonraki mum kapanışı
        wake = next_close + CLOSE_DELAY
        if wake > end:
            break
        time.sleep(max(0.0, wake - time.time()))
        closed_ts = (next_close - CANDLE_SEC) * 1000   # kapanan mumun açılış zamanı (ms)
        try:
            scan(closed_ts)
        except Exception as e:
            print("tarama hatası", e)
    print("süre doldu, çıkılıyor")


if __name__ == "__main__":
    main()
