#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Son 24 saatte pump olan Bitget USDT vadeli coinlerini tarar, SHORT giris sinyali atar.
Sadece standart kutuphane (Python 3.9+).

    python pump_short_bot.py                 # surekli calisir, 5 dk'da bir tarar
    python pump_short_bot.py --once          # tek tarama
    python pump_short_bot.py --min-pump 0.4 --dusus 0.10

Telegram (opsiyonel):  export TG_TOKEN=...  TG_CHAT=...   (yoksa sadece ekrana yazar)
Sinyal mantigi analiz.py'deki 'sinyal_B' ile ayni: zirveden X% geri cekilme + kirmizi mum -> short,
stop = min(zirve, giris*(1+cap)), boyutlandirma 1000$ hesap / 10$ risk / max 80$ pozisyon.
Bu bir yatirim tavsiyesi degildir; once kagit uzerinde izleyin.
"""
import argparse, json, os, time, datetime as dt
import urllib.parse, urllib.request

BASE = "https://api.bitget.com/api/v2/mix/market"
PT = "USDT-FUTURES"
RISK, POZ_CAP = 10.0, 80.0
STATE = "bot_state.json"
HOUR = 3_600_000


def get(path, **q):
    url = f"{BASE}/{path}?{urllib.parse.urlencode(q)}"
    for i in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                j = json.load(r)
            if j.get("code") == "00000":
                return j["data"]
        except Exception:
            pass
        time.sleep(1.5 * (i + 1))
    return None


def candles(symbol, n=60):
    d = get("candles", symbol=symbol, productType=PT, granularity="1H", limit=n)
    if not d:
        return []
    rows = sorted([[int(x[0])] + [float(v) for v in x[1:7]] for x in d])
    now = int(time.time() * 1000)
    return [r for r in rows if r[0] + HOUR <= now] and rows  # son (acik) mum dahil


def telegram(text):
    tok, chat = os.getenv("TG_TOKEN"), os.getenv("TG_CHAT")
    if not tok or not chat:
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data, timeout=15)
    except Exception as e:
        print("Telegram hatasi:", e)


def analiz(sym, a):
    rows = candles(sym)
    if len(rows) < 30:
        return None
    now = int(time.time() * 1000)
    kapali = [r for r in rows if r[0] + HOUR <= now]          # kapanmis mumlar
    pencere = kapali[-30:]                                     # ~son 30 saat
    ip = max(range(len(pencere)), key=lambda i: pencere[i][2])
    peak, peak_ts = pencere[ip][2], pencere[ip][0]
    onceki = pencere[: ip + 1]
    dip = min(r[3] for r in onceki)
    pump = peak / dip - 1
    son = kapali[-1]
    fiyat = son[4]
    dd = 1 - fiyat / peak
    saat_once = (now - peak_ts) / HOUR
    kirmizi = son[4] < son[1]
    return dict(sym=sym, peak=peak, dip=dip, pump=pump, fiyat=fiyat, dd=dd,
                saat=saat_once, kirmizi=kirmizi, peak_ts=peak_ts)


def mesaj(x, a, funding, durum):
    giris = x["fiyat"]
    stop = min(x["peak"], giris * (1 + a.cap))
    mesafe = stop / giris - 1
    poz = min(RISK / mesafe, POZ_CAP) if mesafe > 0 else 0
    yarim = x["dip"] + 0.5 * (x["peak"] - x["dip"])
    hedef10 = giris * 0.90
    s = [f"{'🔴 SHORT SİNYALİ' if durum == 'SINYAL' else '👀 İZLE'}: {x['sym']}",
         f"Pump: %{x['pump']*100:.0f} (dip {x['dip']:.6g} → zirve {x['peak']:.6g}, {x['saat']:.0f}s önce)",
         f"Zirveden düşüş: %{x['dd']*100:.1f} | son saatlik mum: {'kırmızı' if x['kirmizi'] else 'yeşil'}"]
    if durum == "SINYAL":
        s += [f"Giriş: ~{giris:.6g}", f"Stop: {stop:.6g} (%{mesafe*100:.1f} uzakta)",
              f"Hedef 1: {hedef10:.6g} (-%10) | Hedef 2: {yarim:.6g} (pump'ın %50 geri alımı) | Hedef 3: {x['dip']:.6g}",
              f"Önerilen pozisyon: ~{poz:.0f}$ (risk {RISK:.0f}$) | 72 saat sonra zorunlu kapat"]
    else:
        s += [f"Planlanan giriş bölgesi: {x['peak']*(1-a.dusus):.6g} altı kırmızı mum kapanışı",
              f"Stop: zirve {x['peak']:.6g} üstü"]
    s.append(f"Funding: {funding*100:+.3f}%  (negatifse short taşımak maliyetli)")
    return "\n".join(s)


def tara(a, state):
    t = get("tickers", productType=PT)
    if not t:
        print("Ticker alinamadi"); return
    aday = []
    for x in t:
        try:
            hi, lo, vol = float(x["high24h"]), float(x["low24h"]), float(x["usdtVolume"])
        except (KeyError, ValueError):
            continue
        if lo > 0 and vol >= a.min_hacim and hi / lo - 1 >= a.min_pump * 0.8:
            aday.append((hi / lo, x))
    aday.sort(key=lambda z: -z[0])
    print(f"[{time.strftime('%H:%M:%S')}] {len(aday)} aday")
    for _, tk in aday[: a.max_aday]:
        sym = tk["symbol"]
        time.sleep(0.1)
        x = analiz(sym, a)
        if not x or x["pump"] < a.min_pump or x["saat"] > a.max_saat or x["dd"] <= 0:
            continue
        sinyal = x["dd"] >= a.dusus and x["kirmizi"]
        durum = "SINYAL" if sinyal else ("IZLE" if x["dd"] < a.dusus else None)
        if not durum:
            continue
        anahtar = f"{sym}:{x['peak_ts']}:{durum}"
        if state.get(anahtar):
            continue
        state[anahtar] = int(time.time())
        try:
            f = float(tk.get("fundingRate") or 0)
        except ValueError:
            f = 0.0
        m = mesaj(x, a, f, durum)
        print("\n" + m + "\n")
        telegram(m)
    # eski kayitlari temizle (3 gun)
    for k in [k for k, v in state.items() if time.time() - v > 3 * 86400]:
        del state[k]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-pump", type=float, default=0.25, help="dipten zirveye min pump (0.25=%%25)")
    ap.add_argument("--dusus", type=float, default=0.08, help="zirveden geri cekilme esigi")
    ap.add_argument("--cap", type=float, default=0.25, help="maks stop mesafesi")
    ap.add_argument("--max-saat", type=float, default=30, help="zirve en fazla kac saat once olmus olabilir")
    ap.add_argument("--min-hacim", type=float, default=1_000_000, help="24s USDT hacim alt siniri")
    ap.add_argument("--max-aday", type=int, default=25)
    ap.add_argument("--aralik", type=int, default=300, help="tarama araligi (sn)")
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    while True:
        try:
            tara(a, state)
            json.dump(state, open(STATE, "w"))
        except Exception as e:
            print("Hata:", e)
        if a.once:
            break
        time.sleep(a.aralik)


if __name__ == "__main__":
    main()
