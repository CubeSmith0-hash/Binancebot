"""Bitget USDT-M tüm coinlerde para akışı taraması. İşlem AÇMAZ."""
import csv, json, os, time, urllib.parse, urllib.request

INTERVAL = os.getenv("INTERVAL") or "4H"            # 15m, 1H, 4H, 1D
MIN_VOLUME = float(os.getenv("MIN_VOLUME") or 0)    # 24s USDT hacim filtresi, 0 = hepsi
TOP = int(os.getenv("TOP") or 15)
API = "https://api.bitget.com/api/v2/mix/market/"
SECONDS = {"15m": 900, "1H": 3600, "4H": 14400, "1D": 86400}

def get(path, **params):
    url = API + path + "?" + urllib.parse.urlencode({"productType": "USDT-FUTURES", **params})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                return json.load(r)["data"]
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2)

def get_candles(symbol):
    rows = get("candles", symbol=symbol, granularity=INTERVAL, limit=100)
    rows = sorted(rows, key=lambda k: int(k[0]))
    now = time.time()
    return [{"h": float(k[2]), "l": float(k[3]), "c": float(k[4]), "v": float(k[5])}
            for k in rows if int(k[0]) / 1000 + SECONDS[INTERVAL] <= now]

def analyze(c):
    last = c[-20:]
    total = sum(x["v"] for x in last)
    # CMF: kapanış mumun tepesine mi dibine mi yakın
    cmf = sum((2 * x["c"] - x["h"] - x["l"]) / (x["h"] - x["l"]) * x["v"]
              for x in last if x["h"] > x["l"]) / total if total else 0.0
    # MFI: hacim ağırlıklı RSI
    tp = [(x["h"] + x["l"] + x["c"]) / 3 for x in c]
    up = down = 0.0
    for i in range(len(c) - 14, len(c)):
        if tp[i] > tp[i - 1]: up += tp[i] * c[i]["v"]
        elif tp[i] < tp[i - 1]: down += tp[i] * c[i]["v"]
    mfi = 100 * up / (up + down) if up + down else 50.0
    # Net hacim: yükselen mumların hacmi eksi düşenlerinki
    net = sum(c[i]["v"] * ((c[i]["c"] > c[i-1]["c"]) - (c[i]["c"] < c[i-1]["c"]))
              for i in range(len(c) - 20, len(c))) / total if total else 0.0
    score = (cmf > 0.05) - (cmf < -0.05)
    score += (55 < mfi < 80) - (20 < mfi < 45)
    score += (net > 0.1) - (net < -0.1)
    signal = "AL" if score >= 2 else "SAT" if score <= -2 else "BEKLE"
    return {"sinyal": signal, "skor": score, "cmf": round(cmf, 3),
            "mfi": round(mfi), "net": round(net, 3)}

def send_telegram(text):
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if token and chat:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text[:4000]}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=20)

def main():
    tickers = get("tickers")
    symbols = [t["symbol"] for t in tickers if float(t.get("usdtVolume") or 0) >= MIN_VOLUME]
    results, skipped = [], 0
    for s in symbols:
        try:
            c = get_candles(s)
            if len(c) < 30:
                skipped += 1
                continue
            results.append({"coin": s, "fiyat": c[-1]["c"], **analyze(c)})
        except Exception as e:
            skipped += 1
            print(f"{s}: {e}")
        time.sleep(0.1)
    if not results:
        raise SystemExit("Hiç veri alınamadı")
    results.sort(key=lambda r: (r["skor"], r["cmf"]), reverse=True)
    with open("sonuclar.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=results[0].keys())
        w.writeheader()
        w.writerows(results)
    buys = [r for r in results if r["sinyal"] == "AL"]
    sells = [r for r in results if r["sinyal"] == "SAT"][::-1]
    lines = [f"Bitget USDT-M ({INTERVAL}): {len(results)} coin, {skipped} atlandı",
             f"AL {len(buys)} | SAT {len(sells)}"]
    for title, group in (("🟢 En güçlü AL", buys), ("🔴 En güçlü SAT", sells)):
        lines.append("\n" + title)
        lines += [f"{r['coin']} {r['fiyat']:g} | CMF {r['cmf']:+.2f} MFI {r['mfi']}"
                  for r in group[:TOP]]
    text = "\n".join(lines)
    print(text)
    send_telegram(text)

if __name__ == "__main__":
    main()
