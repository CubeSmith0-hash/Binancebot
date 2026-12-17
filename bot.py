#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Upbit KRW listeleme pump'i analizi + SHORT stratejisi backtest'i (Bitget vadeli saatlik verisiyle).
Sadece standart kutuphane gerekir (Python 3.9+).

    python analiz.py                         # indir (onbellekli) + analiz + backtest
    python analiz.py --baslangic 2023-01-01  # daha yeni listelemelerle sinirla

Cikti: rapor.txt, olaylar.csv, islemler.csv   (indirilen veri: veri/ klasoru)
"""
import argparse, csv, datetime as dt, itertools, json, math, os, sys, time
import urllib.error, urllib.parse, urllib.request

VERI = "veri"
BITGET = "https://api.bitget.com/api/v2/mix/market"
PT = "USDT-FUTURES"
SAAT, GUN = 3_600_000, 86_400_000
GUNDT = dt.timedelta(days=1)
HESAP, RISK, POZ_CAP = 1000.0, 10.0, 80.0      # botla ayni boyutlandirma: 1000$ hesap, %1 risk, max 80$ pozisyon

# ------------------------------------------------------------------ yardimcilar
def gun_ms(d):
    return int(dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timestamp() * 1000)

def ms_gun(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).date()

def al(url, deneme=4):
    for i in range(deneme):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                return None
            if e.code == 429:
                time.sleep(2 * (i + 1)); continue
            if i == deneme - 1:
                raise
            time.sleep(1.5)
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if i == deneme - 1:
                raise
            time.sleep(1.5)
    return None

def oku(yol, varsayilan):
    if os.path.exists(yol):
        with open(yol) as f:
            return json.load(f)
    return varsayilan

def kaydet(yol, v):
    with open(yol, "w") as f:
        json.dump(v, f)

def pct(v, q):
    v = sorted(v)
    if not v:
        return float("nan")
    k = (len(v) - 1) * q
    a = int(k); b = min(a + 1, len(v) - 1)
    return v[a] + (v[b] - v[a]) * (k - a)

def wilson(k, n, z=1.96):
    if n == 0:
        return 0.0, 0.0
    p = k / n; d = 1 + z * z / n
    m = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return m - h, m + h

def sira(v):
    s = sorted(range(len(v)), key=lambda i: v[i]); r = [0.0] * len(v); i = 0
    while i < len(s):
        j = i
        while j + 1 < len(s) and v[s[j + 1]] == v[s[i]]:
            j += 1
        for k in range(i, j + 1):
            r[s[k]] = (i + j) / 2 + 1
        i = j + 1
    return r

def spearman(a, b):
    if len(a) < 5:
        return float("nan")
    ra, rb = sira(a), sira(b)
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    sa = math.sqrt(sum((x - ma) ** 2 for x in ra)); sb = math.sqrt(sum((x - mb) ** 2 for x in rb))
    if sa == 0 or sb == 0:
        return float("nan")
    return sum((x - ma) * (y - mb) for x, y in zip(ra, rb)) / (sa * sb)

# ------------------------------------------------------------------ veri indirme
def upbit_coinler():
    j = al("https://api.upbit.com/v1/market/all")
    return sorted(m["market"][4:] for m in j if m["market"].startswith("KRW-"))

def upbit_ilk_gun(coin):
    """KRW marketindeki ilk gunluk mum = listeleme gunu (UTC)."""
    to, son = None, None
    while True:
        url = f"https://api.upbit.com/v1/candles/days?market=KRW-{coin}&count=200"
        if to:
            url += "&to=" + urllib.parse.quote(to, safe="")
        k = al(url); time.sleep(0.12)
        if not k:
            break
        son = k[-1]["candle_date_time_utc"][:10]
        if len(k) < 200:
            break
        to = k[-1]["candle_date_time_utc"] + "Z"
    return son

def bitget_saatlik(sembol, bas_ms, bit_ms):
    """[ts, o, h, l, c, hacim_coin, hacim_usdt] satirlari, saatlik, [bas, bit) araligi."""
    yol = f"{VERI}/{sembol}_{bas_ms}.json"
    if os.path.exists(yol):
        return oku(yol, [])
    satir, son = {}, bit_ms
    while son > bas_ms:
        q = urllib.parse.urlencode(dict(symbol=sembol, productType=PT, granularity="1H", endTime=son, limit=200))
        j = al(f"{BITGET}/history-candles?{q}"); time.sleep(0.08)
        if not j or j.get("code") != "00000" or not j.get("data"):
            break
        d = j["data"]
        for x in d:
            satir[int(x[0])] = [int(x[0])] + [float(v) for v in x[1:7]]
        en_eski = min(int(x[0]) for x in d)
        if en_eski >= son or len(d) < 200:
            break
        son = en_eski
    out = sorted(v for t, v in satir.items() if bas_ms <= t < bit_ms)
    kaydet(yol, out)
    return out

def bul_veri(coin, bas, bit):
    for sembol in (f"{coin}USDT", f"1000{coin}USDT"):
        rows = bitget_saatlik(sembol, bas, bit)
        if rows:
            return sembol, rows
    return None, []

# ------------------------------------------------------------------ olay uretimi
def gunluk(rows):
    g = {}
    for t, o, h, l, c, v, q in rows:
        d = ms_gun(t)
        x = g.setdefault(d, {"h": h, "l": l, "c": c, "q": 0.0, "n": 0})
        x["h"] = max(x["h"], h); x["l"] = min(x["l"], l); x["c"] = c; x["q"] += q; x["n"] += 1
    return g

def ozellikler(o):
    rows, D, g = o["rows"], o["D"], o["g"]
    d0 = gun_ms(D)
    rg = g.get(D - GUNDT); gD = g.get(D)
    if not rg or rg["n"] != 24 or not gD or gD["n"] != 24:
        return False
    base = [g[D - dt.timedelta(days=i)]["q"] for i in range(1, 8)
            if (D - dt.timedelta(days=i)) in g and g[D - dt.timedelta(days=i)]["n"] == 24]
    if len(base) < 3 or sum(base) <= 0:
        return False
    pencere = [i for i, r in enumerate(rows) if d0 <= r[0] < d0 + 3 * GUN]
    if len(pencere) < 48:
        return False
    ip = max(pencere, key=lambda i: rows[i][2])
    if ip + 72 >= len(rows) or rows[ip + 72][0] - rows[ip][0] != 72 * SAAT:
        return False
    peak, ref = rows[ip][2], rg["c"]
    mn = min(r[3] for r in rows[ip + 1: ip + 73])
    o.update(ref=ref, peak=peak, pump=peak / ref - 1, hacim_kati=gD["q"] / (sum(base) / len(base)),
             tepe_saat=(rows[ip][0] - d0) / SAAT, dd72=mn / peak - 1,
             geri=(peak - mn) / (peak - ref) if peak > ref * 1.0001 else 0.0,
             i0=next(i for i, r in enumerate(rows) if r[0] >= d0))
    for k in (24, 48, 72):
        o[f"r{k}"] = rows[ip + k][4] / peak - 1
    return True

def olaylari_topla(a):
    ilk_yol = f"{VERI}/upbit_ilk.json"
    ilk = oku(ilk_yol, {})
    coinler = upbit_coinler()
    bugun = dt.datetime.now(dt.timezone.utc).date()
    olaylar, atla = [], dict(tarih=0, bitget_yok=0, veri_yetersiz=0)
    for n, coin in enumerate(coinler, 1):
        if coin not in ilk:
            ilk[coin] = upbit_ilk_gun(coin); kaydet(ilk_yol, ilk)
        if not ilk[coin]:
            continue
        D = dt.date.fromisoformat(ilk[coin])
        if D < a.baslangic or D > bugun - dt.timedelta(days=11):
            atla["tarih"] += 1; continue
        sembol, rows = bul_veri(coin, gun_ms(D - 8 * GUNDT), gun_ms(D + 10 * GUNDT))
        print(f"[{n}/{len(coinler)}] {coin} {D} {'ok' if rows else 'Bitget vadeli yok'}", file=sys.stderr)
        if not rows:
            atla["bitget_yok"] += 1; continue
        o = dict(coin=coin, sembol=sembol, D=D, rows=rows, idx={r[0]: i for i, r in enumerate(rows)}, g=gunluk(rows))
        if not ozellikler(o):
            atla["veri_yetersiz"] += 1; continue
        olaylar.append(o)
    olaylar.sort(key=lambda o: o["D"])
    return olaylar, len(coinler), atla

# ------------------------------------------------------------------ betimsel analiz
def devam_tablosu(olaylar, min_pump, yaz, esikler=(0.05, 0.10, 0.15, 0.20, 0.30), ileri=48, hedef=0.10):
    """Kosul: pump >= min_pump oldu ve fiyat O ANA KADARKI zirveden X% dustu.
    Sonra: 48 saatte ek %10 dusus mu (devam), yoksa zirve retesti mi (stop) once geldi?"""
    yaz(f"\nZirveden geri çekilme sonrası ne oluyor? (listeleme günü + 2 gün içinde, pump >= %{min_pump*100:.0f})")
    yaz(f"  Giriş = X% düşüşü kapatan saatlik mum kapanışı. {ileri} saat içinde: önce ek %{hedef*100:.0f} düşüş mü, önce zirve retesti mi?")
    for e in esikler:
        n = devam = retest = 0
        for o in olaylar:
            rows, peak, i = o["rows"], 0.0, o["i0"]
            for i in range(o["i0"], min(o["i0"] + 72, len(rows) - 1)):
                peak = max(peak, rows[i][2])
                if peak / o["ref"] - 1 >= min_pump and rows[i][4] <= peak * (1 - e):
                    giris = rows[i][4]; n += 1
                    for r in rows[i + 1: i + 1 + ileri]:
                        if r[2] >= peak:
                            retest += 1; break
                        if r[3] <= giris * (1 - hedef):
                            devam += 1; break
                    break
        if n:
            yaz(f"  zirveden %{e*100:>2.0f} düşünce  n={n:3d} | ek düşüş önce %{100*devam/n:4.1f} | zirve retesti önce %{100*retest/n:4.1f} | ikisi de olmadı %{100*(n-devam-retest)/n:4.1f}")

def kova_tablosu(olaylar, anahtar, kesim, ad, yaz, yuzde=True):
    yaz(f"\n{ad} kırılımı (zirveden sonraki 72 saat):")
    kenar = [-math.inf] + kesim + [math.inf]
    for lo, hi in zip(kenar, kenar[1:]):
        g = [o for o in olaylar if lo <= o[anahtar] < hi]
        if len(g) < 3:
            continue
        f = (lambda x: f"%{x*100:.0f}") if yuzde else (lambda x: f"{x:g}")
        et = f"<{f(hi)}" if lo == -math.inf else (f">={f(lo)}" if hi == math.inf else f"{f(lo)}-{f(hi)}")
        r72 = [o["r72"] for o in g]
        yaz(f"  {et:<10} n={len(g):3d} | 72s sonra zirveye göre medyan %{pct(r72,.5)*100:+.1f} | "
            f"zirvenin altında kapanan %{100*sum(x<0 for x in r72)/len(g):.0f} | 72s içinde >=%10 düşen %{100*sum(o['dd72']<=-0.10 for o in g)/len(g):.0f} | "
            f"pump'ın geri verilen kısmı (medyan) %{pct([o['geri'] for o in g],.5)*100:.0f}")

# ------------------------------------------------------------------ strateji + backtest
def sim(rows, i, stop, tp, tutma, ucret):
    """rows[i] acilisindan short. Ayni mumda hem stop hem hedef olursa stop sayilir (muhafazakar)."""
    giris = rows[i][1]
    hedef = giris * (1 - tp) if tp else None
    son = min(i + tutma, len(rows)) - 1
    cik, sebep, j = rows[son][4], "sure", son
    for j in range(i, son + 1):
        t, o, h, l, c, v, q = rows[j]
        if h >= stop:
            cik, sebep = max(stop, o), "stop"; break
        if hedef and l <= hedef:
            cik, sebep = hedef, "hedef"; break
    return (giris - cik) / giris - ucret, j, sebep, cik

def sinyal_A(o, p):
    """Botun mantigi: listeleme gunu + 2 gun icinde ilk kirmizi gunden sonra, ertesi gun 01:00 UTC'de short."""
    rows, g, D = o["rows"], o["g"], o["D"]
    d0 = gun_ms(D)
    for k in range(3):
        d = D + dt.timedelta(days=k)
        on, bu = g.get(d - GUNDT), g.get(d)
        if not bu or not on or bu["n"] != 24 or on["n"] != 24:
            continue
        if p["kirmizi"] and bu["c"] >= on["c"]:
            continue
        i = o["idx"].get(gun_ms(d + GUNDT) + SAAT)
        if i is None:
            continue
        giris = rows[i][1]
        tepe = max(r[2] for r in rows[:i] if r[0] >= d0)          # sadece girisin oncesi: ileri bakis yok
        if giris >= tepe or tepe / o["ref"] - 1 < p["min_pump"] or o["hacim_kati"] < p["min_vol"]:
            return None
        return i, min(tepe, giris * (1 + p["cap"]))
    return None

def sinyal_B(o, p):
    """Alternatif: zirveden X% geri cekilince short (kirmizi gun beklemeden)."""
    rows, peak = o["rows"], 0.0
    for i in range(o["i0"], min(o["i0"] + 72, len(rows) - 1)):
        peak = max(peak, rows[i][2])
        if peak / o["ref"] - 1 >= p["min_pump"] and rows[i][4] <= peak * (1 - p["dusus"]):
            giris = rows[i + 1][1]
            if giris >= peak:
                return None
            return i + 1, min(peak, giris * (1 + p["cap"]))
    return None

def calistir(olaylar, sinyal, p, tp, tutma, ucret):
    out = []
    for o in olaylar:
        s = sinyal(o, p)
        if not s:
            continue
        i, stop = s
        rows = o["rows"]; giris = rows[i][1]; mesafe = stop / giris - 1
        if mesafe <= 0:
            continue
        pnl, j, sebep, cik = sim(rows, i, stop, tp, tutma, ucret)
        poz = min(RISK / mesafe, POZ_CAP)
        out.append(dict(coin=o["coin"], sembol=o["sembol"], listeleme=o["D"].isoformat(),
                        giris_zamani=dt.datetime.fromtimestamp(rows[i][0] / 1000, dt.timezone.utc).strftime("%Y-%m-%d %H:%M"),
                        cikis_zamani=dt.datetime.fromtimestamp(rows[j][0] / 1000, dt.timezone.utc).strftime("%Y-%m-%d %H:%M"),
                        giris=giris, stop=stop, cikis=cik, stop_mesafe=mesafe, sebep=sebep,
                        getiri_pct=pnl * 100, pozisyon_usd=poz, kar_usd=poz * pnl, cikis_t=rows[j][0]))
    return out

def metrik(t):
    n = len(t)
    if n == 0:
        return dict(n=0)
    k = sum(x["getiri_pct"] > 0 for x in t)
    lo, hi = wilson(k, n)
    usd = [x["kar_usd"] for x in t]
    poz, neg = sum(u for u in usd if u > 0), -sum(u for u in usd if u < 0)
    eq = tepe = dd = 0.0
    for x in sorted(t, key=lambda x: x["cikis_t"]):
        eq += x["kar_usd"]; tepe = max(tepe, eq); dd = max(dd, tepe - eq)
    return dict(n=n, wr=k / n, lo=lo, hi=hi, ort=sum(x["getiri_pct"] for x in t) / n,
                R=sum(usd) / n / RISK, pf=(poz / neg if neg else float("inf")), toplam=sum(usd), dd=dd,
                stop=sum(x["sebep"] == "stop" for x in t), hedef=sum(x["sebep"] == "hedef" for x in t))

def satir(ad, m):
    if not m["n"]:
        return f"  {ad:<30} işlem yok"
    return (f"  {ad:<30} n={m['n']:3d} | kazanma %{m['wr']*100:4.1f} (95% GA %{m['lo']*100:.0f}-{m['hi']*100:.0f}) | "
            f"ort işlem %{m['ort']:+.2f} | ort {m['R']:+.2f}R | PF {m['pf']:.2f} | toplam {m['toplam']:+.0f}$ | maxDD {m['dd']:.0f}$ | "
            f"stop {m['stop']} hedef {m['hedef']}")

def tara(train, test, sinyal, grid, ucret, yaz, en_az=15, top=5):
    anahtarlar = list(grid)
    sonuc = []
    for deger in itertools.product(*[grid[k] for k in anahtarlar]):
        d = dict(zip(anahtarlar, deger))
        p = {k: v for k, v in d.items() if k not in ("tp", "tutma")}
        m = metrik(calistir(train, sinyal, p, d["tp"], d["tutma"], ucret))
        if m["n"] >= en_az:
            sonuc.append((m["R"], d, p))
    sonuc.sort(key=lambda x: -x[0])
    yaz(f"  Denenen kombinasyon: {len(list(itertools.product(*grid.values())))}, train'de >= {en_az} işlemi olan: {len(sonuc)}")
    for _, d, p in sonuc[:top]:
        ad = " ".join(f"{k}={v}" for k, v in d.items())
        yaz(f"  parametre: {ad}")
        yaz("   " + satir("train", metrik(calistir(train, sinyal, p, d["tp"], d["tutma"], ucret))))
        yaz("   " + satir("TEST (görülmemiş)", metrik(calistir(test, sinyal, p, d["tp"], d["tutma"], ucret))))

# ------------------------------------------------------------------ ana akis
def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--baslangic", type=dt.date.fromisoformat, default=dt.date(2022, 1, 1))
    ap.add_argument("--fee", type=float, default=0.0006, help="taker komisyonu, tek yon")
    ap.add_argument("--slip", type=float, default=0.001, help="kayma, tek yon (pump coin'lerinde likidite zayif)")
    a = ap.parse_args(argv)
    ucret = 2 * (a.fee + a.slip)
    os.makedirs(VERI, exist_ok=True)
    satirlar = []
    def yaz(s=""):
        print(s); satirlar.append(s)

    olaylar, toplam_coin, atla = olaylari_topla(a)
    yaz("=" * 100)
    yaz("UPBIT LİSTELEME PUMP'I ANALİZİ  (fiyat verisi: Bitget USDT vadeli, saatlik, UTC)")
    yaz("=" * 100)
    yaz(f"Upbit KRW coin sayısı: {toplam_coin} | analize giren olay: {len(olaylar)} | atlanan: tarih dışı {atla['tarih']}, "
        f"Bitget vadelisi yok {atla['bitget_yok']}, veri yetersiz {atla['veri_yetersiz']}")
    if len(olaylar) < 20:
        yaz("UYARI: 20'den az olay var, aşağıdaki hiçbir sonuç güvenilir sayılmaz.")
    if not olaylar:
        open("rapor.txt", "w").write("\n".join(satirlar)); return
    yaz(f"Olay tarih aralığı: {olaylar[0]['D']} -> {olaylar[-1]['D']}")

    P = [o["pump"] for o in olaylar]; V = [o["hacim_kati"] for o in olaylar]
    yaz("\n--- 1) PUMP NE KADAR BÜYÜK, NE ZAMAN TEPE YAPIYOR (listeleme günü + 2 gün) ---")
    yaz(f"Pump (önceki gün kapanışına göre zirve): medyan %{pct(P,.5)*100:.0f} | çeyrekler %{pct(P,.25)*100:.0f} - %{pct(P,.75)*100:.0f} | p90 %{pct(P,.9)*100:.0f}")
    yaz(f"Listeleme günü hacmi / önceki 7 gün ort.: medyan {pct(V,.5):.1f}x | çeyrekler {pct(V,.25):.1f}x - {pct(V,.75):.1f}x")
    yaz(f"Zirve zamanı (listeleme günü 00:00 UTC'den itibaren): medyan {pct([o['tepe_saat'] for o in olaylar],.5):.0f}. saat | çeyrekler {pct([o['tepe_saat'] for o in olaylar],.25):.0f}. - {pct([o['tepe_saat'] for o in olaylar],.75):.0f}. saat")

    yaz("\n--- 2) ZİRVEDEN SONRA NE KADAR DÜŞÜYOR ---")
    for k in (24, 48, 72):
        r = [o[f"r{k}"] for o in olaylar]
        yaz(f"Zirveden {k} saat sonra fiyat (zirveye göre): medyan %{pct(r,.5)*100:+.1f} | çeyrekler %{pct(r,.25)*100:+.1f} / %{pct(r,.75)*100:+.1f} | zirvenin altında olan %{100*sum(x<0 for x in r)/len(r):.0f}")
    yaz(f"Zirveden sonraki 72 saatte görülen en düşük seviye (zirveye göre): medyan %{pct([o['dd72'] for o in olaylar],.5)*100:+.1f}")
    yaz(f"Pump'ın geri verilen kısmı (72 saat içinde dip): medyan %{pct([o['geri'] for o in olaylar],.5)*100:.0f}  (100 = pump öncesi kapanışa tam dönüş)")

    kova_tablosu(olaylar, "pump", [0.10, 0.25, 0.50], "Pump büyüklüğü", yaz)
    kova_tablosu(olaylar, "hacim_kati", [2, 5, 10], "Listeleme günü hacim katı", yaz, yuzde=False)

    yaz("\n--- 3) HANGİ DEĞİŞKEN DÜŞÜŞÜ ÖNGÖRÜYOR? (Spearman sıra korelasyonu; -1..+1, |0.2| altı pratikte gürültü) ---")
    r72 = [o["r72"] for o in olaylar]
    for ad, anahtar in (("pump büyüklüğü", "pump"), ("hacim katı", "hacim_kati"), ("zirve saati", "tepe_saat")):
        x = [o[anahtar] for o in olaylar]
        yaz(f"  {ad:<16} ile 72s getiri (zirveye göre): {spearman(x, r72):+.2f}   |   ile pump'ın geri verilen kısmı: {spearman(x, [o['geri'] for o in olaylar]):+.2f}")
    yaz("  (negatif = değişken büyüdükçe zirveden daha çok düşüyor)")

    yaz("\n--- 4) SEVİYE ANALİZİ: zirveden hangi düşüşten sonra short mantıklı? ---")
    devam_tablosu(olaylar, 0.10, yaz)
    devam_tablosu(olaylar, 0.30, yaz)

    yaz("\n" + "=" * 100)
    yaz(f"BACKTEST  (hesap {HESAP:.0f}$, işlem başı %1 risk = {RISK:.0f}$, max pozisyon {POZ_CAP:.0f}$, toplam maliyet işlem başı %{ucret*100:.2f}, funding hesaba katılmadı)")
    yaz("=" * 100)
    train, test = olaylar[: int(len(olaylar) * 0.6)], olaylar[int(len(olaylar) * 0.6):]
    yaz(f"Olaylar kronolojik bölündü: train {len(train)} (ilk %60) | test {len(test)} (son %40). Parametreler sadece train'de seçilir.")

    bot = dict(min_pump=0.0, min_vol=0.0, cap=0.25, kirmizi=True)
    kor = dict(bot, kirmizi=False)
    yaz("\nA) Mevcut botun kuralları (ilk kırmızı günden sonra ertesi gün 01:00 UTC short, stop=min(tepe, +%25), 72 saat sonra kapat):")
    tum = calistir(olaylar, sinyal_A, bot, None, 72, ucret)
    yaz(satir("tüm olaylar", metrik(tum)))
    yaz(satir("train", metrik(calistir(train, sinyal_A, bot, None, 72, ucret))))
    yaz(satir("test", metrik(calistir(test, sinyal_A, bot, None, 72, ucret))))
    yaz("\nKontrol: aynı çıkış kuralıyla kırmızı gün şartı OLMADAN, listeleme sonrası ertesi gün 01:00'da kör short:")
    yaz(satir("tüm olaylar", metrik(calistir(olaylar, sinyal_A, kor, None, 72, ucret))))
    yaz("  (kırmızı gün şartı bunun üstüne anlamlı bir şey eklemiyorsa, filtre değer katmıyor demektir)")

    yaz("\nA stratejisi için parametre taraması (en iyi 5, train'e göre sıralı; TEST satırı gerçek beklentiye en yakın olandır):")
    tara(train, test, sinyal_A, dict(min_pump=[0.0, 0.15, 0.30], min_vol=[0.0, 3.0], cap=[0.15, 0.25],
                                      kirmizi=[True], tp=[None, 0.15, 0.25], tutma=[48, 72, 120]), ucret, yaz)
    yaz("\nB) Alternatif: kırmızı gün beklemeden, zirveden %X geri çekilince short (stop=zirve veya +%cap):")
    tara(train, test, sinyal_B, dict(min_pump=[0.15, 0.30], dusus=[0.08, 0.12, 0.20], cap=[0.15, 0.25],
                                      tp=[None, 0.15, 0.25], tutma=[48, 72]), ucret, yaz)

    yaz("\n" + "-" * 100)
    yaz("NOTLAR / SINIRLAR")
    yaz("- Küçük örneklem: n'ler düşükse (özellikle <30) kazanma oranı güven aralığı çok geniştir; tek tek parametreler büyük ölçüde şanstır.")
    yaz("- Parametre taramasında onlarca kombinasyon denendi; train'deki en iyi sonuç iyimserdir. Sadece TEST satırına güven, o da küçük bir örneklem.")
    yaz("- Hayatta kalma yanlılığı: Upbit'ten çıkarılmış (delist) coinler listede yok.")
    yaz("- Bitget'te çok pump yapan/illikit coin'lerde gerçek dolum fiyatı ve stop kayması varsayımdan kötü olabilir (--slip ile artır).")
    yaz("- Funding hesaba katılmadı (pump sonrası genelde pozitif: short lehine; ama uç değerlerde tersi olabilir).")
    yaz("- Ticker çakışması: Upbit'teki coin ile Bitget'teki aynı sembol farklı token olabilir; olaylar.csv'de gözle kontrol et.")
    yaz("- Bu bir araştırma aracıdır, yatırım tavsiyesi değildir.")

    with open("rapor.txt", "w") as f:
        f.write("\n".join(satirlar))
    alan = ["coin", "sembol", "D", "ref", "peak", "pump", "hacim_kati", "tepe_saat", "r24", "r48", "r72", "dd72", "geri"]
    with open("olaylar.csv", "w", newline="") as f:
        w = csv.writer(f); w.writerow(alan)
        for o in olaylar:
            w.writerow([o[k] if k != "D" else o["D"].isoformat() for k in alan])
    if tum:
        with open("islemler.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=[k for k in tum[0] if k != "cikis_t"], extrasaction="ignore")
            w.writeheader(); w.writerows(tum)
    print("\nYazıldı: rapor.txt, olaylar.csv, islemler.csv")

if __name__ == "__main__":
    main()
