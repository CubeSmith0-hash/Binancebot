#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bitget USDT-M TUM COIN TARAYICI: Orderbook + Gercek CVD (trade delta) Telegram botu.

Akis (her dongu):
 1) Tum USDT-M coinleri cek, 24s hacme gore filtrele (MIN_VOL_USD, TOP_N)
 2) Hizli tarama: her coin icin 1 orderbook snapshot -> imbalance
 3) Adaylara derin analiz: SNAPSHOTS ortalamasi + gercek trade'lerden CVD/delta
 4) Imbalance + delta ayni yonde ise LONG / SHORT sinyali Telegram'a

Job icinde RUN_MINUTES boyunca dongude calisir (GitHub Actions'ta surekli calisma icin).
"""

import os
import json
import time
import html
import requests

VERSION = "v4-5dk-tum-coin"

BASE = "https://api.bitget.com"
PRODUCT = "usdt-futures"

# ---------------- AYARLAR (env ile degistirilebilir) ----------------
FIXED_SYMBOLS = [s.strip().upper() for s in os.getenv("SYMBOLS", "").split(",") if s.strip()]
# SYMBOLS bos birakilirsa TUM USDT-M coinler taranir

TOKEN = os.getenv("TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# Tarama
MIN_VOL_USD = float(os.getenv("MIN_VOL_USD", "0"))   # 24s hacim alt siniri
TOP_N = int(os.getenv("TOP_N", "1000"))                     # hacme gore en cok N coin
MAX_DEEP = int(os.getenv("MAX_DEEP", "10"))                # dongu basi en fazla derin analiz
PRE_FACTOR = float(os.getenv("PRE_FACTOR", "0.7"))         # hizli filtre = IMB_THR * bu
SCAN_INTERVAL = int(os.getenv("SCAN_INTERVAL", "300"))      # dongu araligi (sn)
RUN_MINUTES = float(os.getenv("RUN_MINUTES", "300"))        # job ici toplam calisma suresi
GRACE_SEC = int(os.getenv("GRACE_SEC", "150"))             # son dongunun tasabilecegi sure

# Orderbook
DEPTH_LIMIT = 100
BAND_PCT = float(os.getenv("BAND_PCT", "1.0"))
SNAPSHOTS = int(os.getenv("SNAPSHOTS", "2"))
SNAP_GAP = float(os.getenv("SNAP_GAP", "1"))

# CVD
WINDOW_MIN = int(os.getenv("CVD_WINDOW_MIN", "15"))
RECENT_MIN = int(os.getenv("CVD_RECENT_MIN", "5"))
MAX_PAGES = int(os.getenv("MAX_PAGES", "10"))

# Sinyal esikleri
IMB_THR = float(os.getenv("IMB_THR", "0.15"))
DELTA_THR = float(os.getenv("DELTA_THR", "0.10"))
MAX_SPREAD_PCT = float(os.getenv("MAX_SPREAD_PCT", "0.10"))

SL_PCT = float(os.getenv("SL_PCT", "0.6"))
TP_PCT = float(os.getenv("TP_PCT", "1.2"))

COOLDOWN_MIN = int(os.getenv("COOLDOWN_MIN", "30"))
SEND_NEUTRAL = os.getenv("SEND_NEUTRAL", "0") == "1"   # tarama modunda kapali tut
START_NOTIFY = os.getenv("START_NOTIFY", "1") == "1"   # job basinda 1 mesaj at
DRY_RUN = os.getenv("DRY_RUN", "0") == "1"

STATE_FILE = os.getenv("STATE_FILE", "state.json")

SESSION = requests.Session()


# ---------------- YARDIMCILAR ----------------
def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def get_json(path, params, retries=3):
    url = BASE + path
    last = None
    for i in range(retries):
        try:
            r = SESSION.get(url, params=params, timeout=15)
            if r.status_code == 429:
                last = "429 rate limit"
                time.sleep(2 + i * 2)
                continue
            j = r.json()
            if j.get("code") == "00000":
                return j.get("data")
            last = f"{j.get('code')} {j.get('msg')}"
        except Exception as e:
            last = str(e)
        time.sleep(1 + i)
    raise RuntimeError(f"{path} basarisiz: {last}")


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    # eski kayitlari temizle (dosya sismesin)
    cut = time.time() - 24 * 3600
    for k in [k for k, v in st.items() if v.get("ts", 0) < cut]:
        del st[k]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2)


def fmt_price(p):
    if p >= 1000:
        return f"{p:,.2f}"
    if p >= 1:
        return f"{p:.4f}"
    if p >= 0.01:
        return f"{p:.5f}"
    return f"{p:.8f}"


def fmt_usd(v):
    a = abs(v)
    if a >= 1e6:
        return f"{v/1e6:.2f}M$"
    if a >= 1e3:
        return f"{v/1e3:.1f}K$"
    return f"{v:.0f}$"


# ---------------- COIN LISTESI ----------------
def fetch_universe():
    if FIXED_SYMBOLS:
        return FIXED_SYMBOLS
    data = get_json("/api/v2/mix/market/tickers", {"productType": PRODUCT})
    rows = []
    for r in data:
        try:
            sym = r["symbol"]
            vol = float(r.get("usdtVolume") or r.get("quoteVolume") or 0)
        except Exception:
            continue
        if not sym.endswith("USDT"):
            continue
        if vol >= MIN_VOL_USD:
            rows.append((vol, sym))
    rows.sort(reverse=True)
    return [s for _, s in rows[:TOP_N]]


# ---------------- ORDERBOOK ----------------
def fetch_book(symbol):
    d = get_json("/api/v2/mix/market/merge-depth",
                 {"symbol": symbol, "productType": PRODUCT, "limit": str(DEPTH_LIMIT)})
    bids = [(float(p), float(q)) for p, q in d["bids"]]
    asks = [(float(p), float(q)) for p, q in d["asks"]]
    return bids, asks


def analyze_book(bids, asks):
    best_bid, best_ask = bids[0][0], asks[0][0]
    mid = (best_bid + best_ask) / 2
    spread_pct = (best_ask - best_bid) / mid * 100
    lo, hi = mid * (1 - BAND_PCT / 100), mid * (1 + BAND_PCT / 100)

    bid_lv = [(p, p * q) for p, q in bids if p >= lo]
    ask_lv = [(p, p * q) for p, q in asks if p <= hi]
    bid_usd = sum(v for _, v in bid_lv)
    ask_usd = sum(v for _, v in ask_lv)
    tot = bid_usd + ask_usd
    imb = (bid_usd - ask_usd) / tot if tot > 0 else 0.0

    sup = max(bid_lv, key=lambda x: x[1]) if bid_lv else (best_bid, 0)
    res = max(ask_lv, key=lambda x: x[1]) if ask_lv else (best_ask, 0)

    return {"mid": mid, "spread_pct": spread_pct, "imb": imb,
            "bid_usd": bid_usd, "ask_usd": ask_usd, "sup": sup, "res": res}


def book_snapshots(symbol):
    res = []
    for i in range(SNAPSHOTS):
        try:
            b, a = fetch_book(symbol)
            res.append(analyze_book(b, a))
        except Exception as e:
            log(symbol, "orderbook hata:", e)
        if i < SNAPSHOTS - 1:
            time.sleep(SNAP_GAP)
    if not res:
        raise RuntimeError("orderbook alinamadi")
    avg = lambda k: sum(r[k] for r in res) / len(res)
    last = res[-1]
    return {"mid": last["mid"], "spread_pct": avg("spread_pct"), "imb": avg("imb"),
            "bid_usd": avg("bid_usd"), "ask_usd": avg("ask_usd"),
            "sup": last["sup"], "res": last["res"], "n": len(res)}


# ---------------- GERCEK TRADE / CVD ----------------
def _extract_list(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("fillList", "list", "data"):
            if isinstance(data.get(k), list):
                return data[k]
    return []


def fetch_trades(symbol, window_sec):
    """Penceredeki gercek islemler: [(ts_ms, side, usd), ...] (side = taker yonu)"""
    end = int(time.time() * 1000)
    start = end - window_sec * 1000
    trades, seen = [], set()
    cursor = None

    for _ in range(MAX_PAGES):
        params = {"symbol": symbol, "productType": PRODUCT, "limit": "1000",
                  "startTime": str(start), "endTime": str(end)}
        if cursor:
            params["idLessThan"] = cursor
        try:
            data = get_json("/api/v2/mix/market/fills-history", params)
        except Exception as e:
            log(symbol, "fills-history hata:", e)
            break
        rows = _extract_list(data)
        if not rows:
            break
        new = 0
        for r in rows:
            tid = str(r.get("tradeId"))
            if tid in seen:
                continue
            seen.add(tid)
            new += 1
            p, q = float(r["price"]), float(r["size"])
            trades.append((int(r["ts"]), str(r["side"]).lower(), p * q))
        if new == 0 or len(rows) < 1000:
            break
        cursor = str(rows[-1].get("tradeId"))
        time.sleep(0.15)

    if not trades:
        try:
            data = get_json("/api/v2/mix/market/fills",
                            {"symbol": symbol, "productType": PRODUCT, "limit": "100"})
            for r in _extract_list(data):
                ts = int(r["ts"])
                if ts >= start:
                    trades.append((ts, str(r["side"]).lower(),
                                   float(r["price"]) * float(r["size"])))
        except Exception as e:
            log(symbol, "fills hata:", e)
    return trades


def analyze_trades(trades, recent_sec):
    if not trades:
        return None
    now = int(time.time() * 1000)
    buy = sum(u for _, s, u in trades if s == "buy")
    sell = sum(u for _, s, u in trades if s == "sell")
    tot = buy + sell
    delta = buy - sell
    ratio = delta / tot if tot > 0 else 0.0

    cut = now - recent_sec * 1000
    rb = sum(u for t, s, u in trades if t >= cut and s == "buy")
    rs = sum(u for t, s, u in trades if t >= cut and s == "sell")
    rt = rb + rs
    r_ratio = (rb - rs) / rt if rt > 0 else 0.0

    covered_min = (now - min(t for t, _, _ in trades)) / 60000
    return {"buy": buy, "sell": sell, "delta": delta, "ratio": ratio,
            "r_delta": rb - rs, "r_ratio": r_ratio,
            "count": len(trades), "covered_min": covered_min}


# ---------------- SINYAL ----------------
def decide(book, tr):
    if tr is None:
        return None, "trade verisi yok"
    if book["spread_pct"] > MAX_SPREAD_PCT:
        return None, f"spread yuksek (%{book['spread_pct']:.3f})"

    imb, dr, rr = book["imb"], tr["ratio"], tr["r_ratio"]

    if imb >= IMB_THR and dr >= DELTA_THR and rr > 0:
        return "LONG", "alici baskin + CVD yukari"
    if imb <= -IMB_THR and dr <= -DELTA_THR and rr < 0:
        return "SHORT", "satici baskin + CVD asagi"

    if imb >= IMB_THR and dr < 0:
        return None, "celiski: orderbook alici ama delta satis"
    if imb <= -IMB_THR and dr > 0:
        return None, "celiski: orderbook satici ama delta alis"
    return None, "esikler asilmadi"


def strength(book, tr):
    s = (abs(book["imb"]) / IMB_THR + abs(tr["ratio"]) / DELTA_THR) / 2
    if s >= 3:
        return "GUCLU 🔥🔥🔥"
    if s >= 2:
        return "ORTA 🔥🔥"
    return "ZAYIF 🔥"


def build_message(symbol, side, why, book, tr):
    mid = book["mid"]
    if side == "LONG":
        icon, sl, tp = "🟢", mid * (1 - SL_PCT / 100), mid * (1 + TP_PCT / 100)
    else:
        icon, sl, tp = "🔴", mid * (1 + SL_PCT / 100), mid * (1 - TP_PCT / 100)

    return (
        f"{icon} <b>{side}</b> — <b>{html.escape(symbol)}</b>\n"
        f"Fiyat: <code>{fmt_price(mid)}</code>\n"
        f"Guc: {strength(book, tr)}\n"
        f"Neden: {why}\n\n"
        f"📖 <b>Orderbook</b> (±%{BAND_PCT:g}, {book['n']} snapshot ort.)\n"
        f"Imbalance: <b>{book['imb']*100:+.1f}%</b>\n"
        f"Bid: {fmt_usd(book['bid_usd'])} | Ask: {fmt_usd(book['ask_usd'])}\n"
        f"Spread: %{book['spread_pct']:.3f}\n"
        f"Buyuk bid duvari: {fmt_price(book['sup'][0])} ({fmt_usd(book['sup'][1])})\n"
        f"Buyuk ask duvari: {fmt_price(book['res'][0])} ({fmt_usd(book['res'][1])})\n\n"
        f"📊 <b>Gercek CVD</b> (son {tr['covered_min']:.0f} dk, {tr['count']} islem)\n"
        f"Delta: <b>{fmt_usd(tr['delta'])}</b> ({tr['ratio']*100:+.1f}%)\n"
        f"Alim: {fmt_usd(tr['buy'])} | Satim: {fmt_usd(tr['sell'])}\n"
        f"Son {RECENT_MIN} dk delta: {fmt_usd(tr['r_delta'])} ({tr['r_ratio']*100:+.1f}%)\n\n"
        f"🎯 SL: <code>{fmt_price(sl)}</code> | TP: <code>{fmt_price(tp)}</code>\n"
        f"⚠️ Yatirim tavsiyesi degildir."
    )


def build_neutral(symbol, why, book, tr):
    t = ""
    if tr:
        t = f" | Delta {tr['ratio']*100:+.1f}% (son{RECENT_MIN}dk {tr['r_ratio']*100:+.1f}%)"
    return (f"⚪ <b>{html.escape(symbol)}</b> sinyal yok ({why})\n"
            f"Fiyat {fmt_price(book['mid'])} | Imb {book['imb']*100:+.1f}%{t}")


def send_telegram(text):
    if DRY_RUN or not TOKEN or not CHAT_ID:
        log("[DRY/NO-TELEGRAM]\n" + text)
        return
    try:
        r = SESSION.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                  "disable_web_page_preview": True},
            timeout=15,
        )
        if r.status_code != 200:
            log("Telegram hata:", r.status_code, r.text[:200])
    except Exception as e:
        log("Telegram istisna:", e)


# ---------------- TARAMA ----------------
def deep_analyze(symbol, state):
    book = book_snapshots(symbol)
    tr = analyze_trades(fetch_trades(symbol, WINDOW_MIN * 60), RECENT_MIN * 60)
    side, why = decide(book, tr)

    dtxt = "-" if not tr else "%+.1f%%" % (tr["ratio"] * 100)
    log(f"  DERIN {symbol} mid={fmt_price(book['mid'])} imb={book['imb']*100:+.1f}% "
        f"delta={dtxt} -> {side or 'YOK'} ({why})")

    now = time.time()
    if side:
        last = state.get(symbol, {})
        if last.get("side") == side and now - last.get("ts", 0) < COOLDOWN_MIN * 60:
            log("  ", symbol, "cooldown, gonderilmedi")
            return
        send_telegram(build_message(symbol, side, why, book, tr))
        state[symbol] = {"side": side, "ts": now}
    elif SEND_NEUTRAL:
        send_telegram(build_neutral(symbol, why, book, tr))


def scan_cycle(state, deadline, last_universe):
    try:
        universe = fetch_universe()
    except Exception as e:
        log("Coin listesi alinamadi:", e)
        universe = last_universe
        if not universe:
            return []

    cands = []
    for sym in universe:
        if time.time() > deadline:
            log("Sure sinirina gelindi, tarama kesildi")
            return universe
        try:
            b, a = fetch_book(sym)
            r = analyze_book(b, a)
            if abs(r["imb"]) >= IMB_THR * PRE_FACTOR and r["spread_pct"] <= MAX_SPREAD_PCT:
                cands.append((abs(r["imb"]), sym))
        except Exception as e:
            log(sym, "hizli tarama hata:", e)
        time.sleep(0.05)  # rate limit'e takilmamak icin

    cands.sort(reverse=True)
    log(f"Tarama: {len(universe)} coin, {len(cands)} aday, "
        f"ilk {min(len(cands), MAX_DEEP)} derin analiz")

    for _, sym in cands[:MAX_DEEP]:
        if time.time() > deadline:
            log("Sure sinirina gelindi, derin analiz kesildi")
            break
        try:
            deep_analyze(sym, state)
        except Exception as e:
            log(sym, "derin analiz HATA:", e)
    return universe


def main():
    state = load_state()
    started = time.time()
    end = started + RUN_MINUTES * 60
    hard_deadline = end + GRACE_SEC

    log(f"BOT {VERSION} basladi | RUN_MINUTES={RUN_MINUTES} SCAN_INTERVAL={SCAN_INTERVAL}sn "
        f"mod={'sabit liste' if FIXED_SYMBOLS else 'tum USDT-M'} "
        f"MIN_VOL={MIN_VOL_USD:,.0f} TOP_N={TOP_N} MAX_DEEP={MAX_DEEP}")
    log(f"Telegram: token={'VAR' if TOKEN else 'YOK'} chat_id={'VAR' if CHAT_ID else 'YOK'} "
        f"DRY_RUN={DRY_RUN}")

    if START_NOTIFY:
        send_telegram(f"🤖 Bot {VERSION} basladi ({'sabit liste' if FIXED_SYMBOLS else 'tum USDT-M, top ' + str(TOP_N)}, "
                      f"{RUN_MINUTES:g} dk)")

    universe = []
    n = 0
    while True:
        t0 = time.time()
        n += 1
        log(f"--- Dongu #{n} ---")
        try:
            universe = scan_cycle(state, hard_deadline, universe)
        except Exception as e:
            log("Dongu HATA:", e)
        save_state(state)
        log(f"Dongu #{n} suresi: {time.time() - t0:.0f} sn, taranan coin: {len(universe)}")

        wait = max(0, SCAN_INTERVAL - (time.time() - t0))
        # bir sonraki dongu icin yeterli sure kalmadiysa cik
        if time.time() + wait + 30 >= end:
            break
        time.sleep(wait)

    log(f"Sure doldu: {(time.time() - started) / 60:.1f} dk, {n} dongu. "
        f"Cikiliyor (sonraki job devralacak).")


if __name__ == "__main__":
    main()
