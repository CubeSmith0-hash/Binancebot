"""Bitget USDT-M sinyal botu. Emir AÇMAZ, sadece Telegram'a bildirim yollar."""
import json, os, time, urllib.error, urllib.parse, urllib.request

API = "https://api.bitget.com/api/v2/mix/market/"
TF = {"15m": 900, "1H": 3600, "4H": 14400}      # saniye
MAX_UZAKLIK = 0.05                               # fiyat EMA20'den %5'ten uzaksa kovalama
MIN_HACIM = float(os.getenv("MIN_HACIM") or 0)   # 24s USDT hacmi; 0 = tüm coinler

def get(path, **params):
    url = API + path + "?" + urllib.parse.urlencode(params)
    for deneme in range(3):
        try:
            with urllib.request.urlopen(url, timeout=15) as r:
                j = json.load(r)
            if j.get("code") != "00000":
                raise RuntimeError(j.get("msg"))
            return j["data"]
        except Exception as e:
            kalici = isinstance(e, urllib.error.HTTPError) and e.code in (400, 403)
            if kalici or deneme == 2:
                raise
            time.sleep(2 * (deneme + 1))

def mumlar(symbol, tf):
    """Sadece KAPANMIŞ mumlar, eskiden yeniye."""
    data = get("candles", symbol=symbol, productType="usdt-futures",
               granularity=tf, limit=200)
    simdi = time.time()
    m = [[float(x) for x in c[:7]] for c in data]
    return sorted(c for c in m if c[0] / 1000 + TF[tf] <= simdi)

def ema(degerler, n):
    k, out = 2 / (n + 1), [degerler[0]]
    for v in degerler[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out

def kosul15(m, i):
    """i. mumda 15m şartları: 'LONG', 'SHORT' veya None."""
    m = m[: i + 1]
    kapanis = [c[4] for c in m]
    e5, e10, e20 = (ema(kapanis, n)[-1] for n in (5, 10, 20))
    acilis, son, hacim = m[-1][1], kapanis[-1], m[-1][5]
    ortalama = sum(c[5] for c in m[-11:-1]) / 10
    if hacim <= ortalama or abs(son / e20 - 1) > MAX_UZAKLIK:
        return None
    if e5 > e10 > e20 and son > e20 and son > acilis:
        return "LONG"
    if e5 < e10 < e20 and son < e20 and son < acilis:
        return "SHORT"
    return None

def trend(m):
    """Büyük zaman dilimi: fiyat ve EMA20 eğimi aynı yönde mi?"""
    if len(m) < 30:
        return None
    e = ema([c[4] for c in m], 20)
    if m[-1][4] > e[-1] > e[-2]:
        return "LONG"
    if m[-1][4] < e[-1] < e[-2]:
        return "SHORT"
    return None

def incele(symbol):
    m = mumlar(symbol, "15m")
    if len(m) < 60 or time.time() - m[-1][0] / 1000 > 2 * TF["15m"]:
        return None
    yon = kosul15(m, len(m) - 1)
    # Sadece şartlar YENİ oluştuysa bildir (tekrar mesaj olmasın)
    if not yon or kosul15(m, len(m) - 2) == yon:
        return None
    if trend(mumlar(symbol, "1H")) != yon or trend(mumlar(symbol, "4H")) != yon:
        return None
    fiyat = m[-1][4]
    e20 = ema([c[4] for c in m], 20)[-1]
    return f"{'🟢' if yon == 'LONG' else '🔴'} {yon} {symbol}\nFiyat: {fiyat:g} | EMA20: {e20:g}"

def telegram(metin):
    veri = urllib.parse.urlencode(
        {"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": metin}).encode()
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/sendMessage"
    urllib.request.urlopen(url, veri, timeout=15).close()

def main():
    if os.getenv("TEST") == "true":
        telegram("✅ Bot bağlantısı çalışıyor.")
    hacim = {t["symbol"]: float(t.get("usdtVolume") or 0)
             for t in get("tickers", productType="usdt-futures")}
    coinler = [s for s, v in hacim.items() if v >= MIN_HACIM]
    sinyaller, hata = [], 0
    for s in coinler:
        try:
            r = incele(s)
            if r:
                sinyaller.append(r)
        except Exception as e:
            hata += 1
            print(s, "hata:", e)
        time.sleep(0.12)   # istek limitinin altında kal
    print(f"{len(coinler)} coin, {len(sinyaller)} sinyal, {hata} hata")
    for i in range(0, len(sinyaller), 20):
        telegram("\n\n".join(sinyaller[i:i + 20]) + "\n\nYatırım tavsiyesi değildir.")
    if not coinler or hata > len(coinler) / 2:
        raise SystemExit("Taramanın çoğu başarısız")

if __name__ == "__main__":
    main()
