#!/usr/bin/env python3
"""
Bitget USDT-M Futures - Pump sonrası SHORT sinyal botu (sadece sinyal, işlem açmaz)

1) Pump:    Son 24s'te dipten tepeye >= PUMP_MIN_PCT yükselen coinler izlenir.
2) Düşüş:   Tepeden sonra fiyat bir dip (düşüş bacağı) yapar. Sabit "%X düştü" şartı YOK.
3) Retest:  Fiyat toparlanıp düşüş bacağının %38-%62 bölgesine çıkar ve KIRMIZI mumla
            reddedilirse (toparlanma tutunamadı) SHORT sinyali gelir.
Her sinyalde giriş, stop-loss, 3 hedef, R:R ve kalite puanı (0-5) gönderilir.
Kesin kazanç garantisi yoktur; stop-loss kullan.
"""

import os
import json
import time
import logging
import requests

# ===================== AYARLAR =====================
# --- Pump filtresi
PUMP_MIN_PCT = 10.0            # Son 24s'te dipten tepeye en az %10
MIN_USDT_VOLUME = 1_000_000    # 24s min USDT hacmi (düşürmek için 300_000)

# --- Düşüş bacağı (sabit % şartı yok; sadece gürültüyü eler)
MIN_LEG_RATIO = 0.25           # Düşüş, pump'ın en az %25'i kadar olsun (0 = filtre kapalı)

# --- Retest (toparlanma tutunamadı bölgesi)
ZONE_LOW = 0.382               # Düşüş bacağının bu oranına kadar toparlama = bölge başlangıcı
ZONE_HIGH = 0.618              # Bölge bitişi (kapanış bunun altında olmalı)
INVALID_LEVEL = 0.786          # Toparlama bunu aşarsa yapı bozulmuş sayılır
SL_BUFFER_PCT = 0.5            # Stop, toparlama tepesinin %0.5 üstüne
MIN_RR = 1.0                   # Hedef1'e göre minimum risk/ödül
MIN_SCORE = 2                  # Minimum kalite puanı (0-5)
RSI_OVERBOUGHT = 70            # Tepede RSI bu seviyenin üstündeyse +1 puan
FUNDING_HIGH = 0.0001          # Funding >= %0.01 ise +1 puan (long kalabalık)

# --- Genel
SCAN_INTERVAL_SEC = 30
PRODUCT_TYPE = "USDT-FUTURES"
CANDLE_GRANULARITY = "15m"     # 5m, 15m, 30m, 1H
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


# ---------------------------------------------------------------- state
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


sent = load_state()    # "SYMBOL|rt|peak_ts" -> gönderim zamanı
last_checked = {}      # symbol -> en son değerlendirilen kapanmış mum zamanı


def prune_state(now):
    old = [k for k, v in sent.items() if now - v > 48 * 3600]
    for k in old:
        del sent[k]
    if old:
        save_state()


# ---------------------------------------------------------------- api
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
    """Son 24 saatin mumları: [(ts, open, high, low, close, volume), ...] eskiden yeniye."""
    limit = min(1000, 24 * 3_600_000 // CANDLE_MS + 4)
    rows = api_get(CANDLES_ENDPOINT, {
        "symbol": symbol,
        "productType": PRODUCT_TYPE,
        "granularity": CANDLE_GRANULARITY,
        "limit": str(limit),
    })
    cutoff = int(time.time() * 1000) - 24 * 3_600_000
    out = [(int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[5]))
           for x in rows if int(x[0]) >= cutoff]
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


# ---------------------------------------------------------------- göstergeler
def ema(vals, n):
    k = 2 / (n + 1)
    e = vals[0]
    out = [e]
    for v in vals[1:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def rsi_series(closes, n=14):
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n

    def calc(ag, al):
        return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)

    out[n] = calc(ag, al)
    for i in range(n + 1, len(closes)):
        ag = (ag * (n - 1) + gains[i - 1]) / n
        al = (al * (n - 1) + losses[i - 1]) / n
        out[i] = calc(ag, al)
    return out


def fp(x):
    return f"{x:.6g}"


# ---------------------------------------------------------------- analiz
def analyze(candles, now_ms, funding=None):
    """
    Dönüş: None (pump yok) ya da dict:
      pump, low_before, peak, peak_ts, retest=dict | None
    Sadece KAPANMIŞ mumlar değerlendirilir.
    """
    if len(candles) < 8:
        return None
    peak_i = max(range(len(candles)), key=lambda i: candles[i][2])
    peak_ts, peak = candles[peak_i][0], candles[peak_i][2]
    low_before = min(c[3] for c in candles[: peak_i + 1])
    if low_before <= 0:
        return None
    pump = (peak / low_before - 1) * 100
    if pump < PUMP_MIN_PCT:
        return None

    after = [c for c in candles[peak_i + 1:] if c[0] + CANDLE_MS <= now_ms]
    res = {"pump": pump, "low_before": low_before, "peak": peak, "peak_ts": peak_ts,
           "retest": None}
    if not after:
        return res

    # --- Düşüşün dibi, toparlanma ve bölgede red
    L_j = min(range(len(after)), key=lambda j: after[j][3])
    L = after[L_j][3]
    leg = peak - L
    if leg <= 0 or L_j >= len(after) - 1:
        return res
    if leg < MIN_LEG_RATIO * (peak - low_before):   # düşüş çok küçükse gürültü say
        return res
    sig = after[-1]                       # sinyal mumu = son kapanan mum
    bounce = after[L_j + 1:]
    H = max(c[2] for c in bounce)
    zl, zh, inv = L + ZONE_LOW * leg, L + ZONE_HIGH * leg, L + INVALID_LEVEL * leg

    if not (H <= inv and sig[2] >= zl and sig[4] < sig[1] and sig[4] <= zh):
        return res

    entry = sig[4]
    sl = H * (1 + SL_BUFFER_PCT / 100)
    risk = sl - entry
    if risk <= 0:
        return res
    tp1 = L
    if low_before < L:
        tp2, tp3 = (L + low_before) / 2, low_before
    else:
        tp2, tp3 = L - 0.382 * leg, L - 0.618 * leg
    rr = (entry - tp1) / risk
    if rr < MIN_RR:
        return res

    # --- kalite puanı
    closed = [c for c in candles if c[0] + CANDLE_MS <= now_ms]
    closes = [c[4] for c in closed]
    reasons = []
    if entry < ema(closes, 20)[-1]:
        reasons.append("fiyat EMA20 altında")
    rs = rsi_series(closes)
    if peak_i < len(rs) and rs[peak_i] is not None and rs[peak_i] >= RSI_OVERBOUGHT:
        reasons.append(f"tepede RSI {rs[peak_i]:.0f} (aşırı alım)")
    if funding is not None and funding >= FUNDING_HIGH:
        reasons.append(f"funding pozitif (%{funding * 100:.3f}, long'lar kalabalık)")
    dump_vols = [c[5] for c in after[: L_j + 1]]
    bounce_vols = [c[5] for c in bounce]
    if dump_vols and bounce_vols and sum(bounce_vols) / len(bounce_vols) < sum(dump_vols) / len(dump_vols):
        reasons.append("toparlanma düşük hacimli (zayıf)")
    rng = sig[2] - sig[3]
    if rng > 0 and (sig[2] - max(sig[1], sig[4])) / rng >= 0.4:
        reasons.append("üst fitil ile red")
    score = len(reasons)
    if score < MIN_SCORE:
        return res

    res["retest"] = {
        "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2, "tp3": tp3, "rr": rr,
        "score": score, "reasons": reasons, "L": L, "H": H, "leg": leg,
        "retrace": (sig[2] - L) / leg * 100, "sig_ts": sig[0],
    }
    return res


# ---------------------------------------------------------------- mesajlar
def msg_retest(symbol, r, last, vol, now_ms):
    t = r["retest"]
    risk_pct = (t["sl"] - t["entry"]) / t["entry"] * 100
    peak_ago = int((now_ms - r["peak_ts"]) / 60000)
    why = "\n".join(f"  • {x}" for x in t["reasons"])
    return (
        f"🔻 SHORT SİNYALİ (retest girişi): {symbol}\n"
        f"24s pump: +%{r['pump']:.1f} ({fp(r['low_before'])} → {fp(r['peak'])}), tepe ~{peak_ago} dk önce\n"
        f"Düşüş dibi: {fp(t['L'])} | Toparlanma tepesi: {fp(t['H'])} "
        f"(düşüşün %{t['retrace']:.0f}'i geri alındı)\n\n"
        f"📍 Giriş: {fp(t['entry'])}\n"
        f"🛑 Stop: {fp(t['sl'])} (%{risk_pct:.2f})\n"
        f"🎯 Hedef1: {fp(t['tp1'])} (R:R {t['rr']:.1f})\n"
        f"🎯 Hedef2: {fp(t['tp2'])}\n"
        f"🎯 Hedef3: {fp(t['tp3'])}\n\n"
        f"Kalite: {t['score']}/5\n{why}\n"
        f"Şu anki fiyat: {fp(last)} | Hacim: {vol:,.0f} USDT"
    )


# ---------------------------------------------------------------- tarama
def scan():
    now = time.time()
    now_ms = int(now * 1000)
    prune_state(now)
    latest_closed_ts = (now_ms // CANDLE_MS) * CANDLE_MS - CANDLE_MS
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
        try:
            funding = float(t.get("fundingRate")) if t.get("fundingRate") not in (None, "") else None
        except ValueError:
            funding = None

        rough_pump = (high / low - 1) * 100       # ön eleme; gerçek hesap mumlarla
        if best is None or rough_pump > best[1]:
            best = (symbol, rough_pump)
        if vol < MIN_USDT_VOLUME or rough_pump < PUMP_MIN_PCT:
            continue
        if last_checked.get(symbol) == latest_closed_ts:
            continue                                # yeni kapanmış mum yok

        candidates += 1
        try:
            candles = fetch_candles_24h(symbol)
        except Exception as e:
            log.warning("%s mum çekilemedi: %s", symbol, e)
            continue
        time.sleep(0.05)                            # rate limit'e saygı
        last_checked[symbol] = latest_closed_ts

        r = analyze(candles, now_ms, funding)
        if not r:
            continue

        rt_key = f"{symbol}|rt|{r['peak_ts']}"

        if r["retest"] and rt_key not in sent:
            sent[rt_key] = now
            save_state()
            notify(msg_retest(symbol, r, last, vol, now_ms))

    log.info("%d coin tarandı | aday: %d | en yüksek pump: %s", len(tickers), candidates,
             f"{best[0]} +%{best[1]:.1f}" if best else "yok")


def main():
    log.info("Bot başladı | pump>=%%%s | mum=%s | min puan=%s", PUMP_MIN_PCT, CANDLE_GRANULARITY, MIN_SCORE)
    if os.getenv("SEND_STARTUP", "1") == "1":
        notify(f"✅ Bot çalışıyor. 24s pump>=%{PUMP_MIN_PCT} | toparlanma tutunamayınca short | "
               f"min puan {MIN_SCORE}/5 | mum {CANDLE_GRANULARITY}")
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
