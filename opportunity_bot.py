import os, re, json, time, html, io, traceback, threading
from concurrent.futures import ThreadPoolExecutor
import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

# ================= AYARLAR =================
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_FREE = os.getenv("TELEGRAM_CHAT_ID_FREE", "")
CHAT_VIP = os.getenv("TELEGRAM_CHAT_ID_VIP", "")
WHALE_ALERT_KEY = os.getenv("WHALE_ALERT_API_KEY", "")

STATE_FILE = "state.json"
MAX_SIGNALS_PER_RUN = 8
STATE_TTL = 7 * 86400

VOL_RATIO_MIN = 4.0          # son 5dk hacim / önceki 20 mum ortalaması
VOL_MIN_USD = 150_000        # son 5dk mumunda min USDT hacmi
WHALE_MIN_USD = 300_000      # tek işlem eşiği
WHALE_WINDOW_SEC = 300
FUNDING_ABS = 0.001          # %0.1
OI_GROWTH = 0.15             # %15 artış
OI_MIN_USD = 1_000_000
LOWCAP_MAX = 150_000_000     # trend coinlerde düşük market cap sınırı
MIN_24H_VOL = 1_000_000      # taranacak coinlerin min 24s hacmi

COOLDOWN = {"vol": 3*3600, "whale": 2*3600, "brk": 6*3600,
            "fund": 12*3600, "oi": 6*3600, "trend": 24*3600, "list": 7*86400}

BG = "https://api.bitget.com"
PT = "USDT-FUTURES"
STABLES = {"USDC", "FDUSD", "TUSD", "USDP", "DAI", "EUR", "BUSD", "USDT", "AEUR", "XUSD", "USD1"}
UA = {"User-Agent": "Mozilla/5.0 (OpportunityBot)"}

HIGH, MID, LOW = 1, 2, 3
PRIO_TXT = {HIGH: "🔴 Yüksek Öncelik", MID: "🟠 Orta", LOW: "🟢 Düşük-Orta"}

now = time.time()
_lock = threading.Lock()
_last = [0.0]


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ================= HTTP =================
def http_get(url, params=None, timeout=15):
    r = requests.get(url, params=params, headers=UA, timeout=timeout)
    r.raise_for_status()
    return r.json()


def throttle():
    with _lock:
        wait = _last[0] + 0.07 - time.time()
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()


def bitget(path, params=None):
    last = None
    for attempt in range(2):
        throttle()
        try:
            r = requests.get(BG + path, params=params, headers=UA, timeout=15)
            if r.status_code == 429:
                time.sleep(1.5)
                continue
            r.raise_for_status()
            d = r.json()
            if d.get("code") != "00000":
                raise RuntimeError(f"bitget {d.get('code')} {d.get('msg')}")
            return d["data"]
        except Exception as e:
            last = e
            time.sleep(0.3)
    raise last


def candles(sym, gran, limit):
    """Bitget mumları: [ts, open, high, low, close, baseVol, quoteVol], eskiden yeniye."""
    rows = bitget("/api/v2/mix/market/candles",
                  {"symbol": sym, "productType": PT, "granularity": gran, "limit": limit})
    return sorted(rows, key=lambda r: int(r[0]))


def get_candles(sym, limit=64):
    return [(float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in candles(sym, "15m", limit)]


# ================= STATE =================
def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("sent", {})
    s.setdefault("oi", {})
    s["sent"] = {k: v for k, v in s["sent"].items() if now - v < STATE_TTL}
    return s


def save_state(s):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f)


def is_dup(state, key, kind):
    t = state["sent"].get(key)
    return t is not None and now - t < COOLDOWN[kind]


# ================= GRAFİK =================
def make_chart(sym, title):
    try:
        k = get_candles(sym, 64)
        if not k:
            return None
        fig, ax = plt.subplots(figsize=(8, 4.5), dpi=110)
        fig.patch.set_facecolor("#0e1117")
        ax.set_facecolor("#0e1117")
        for i, (o, h, l, cl) in enumerate(k):
            col = "#26a69a" if cl >= o else "#ef5350"
            ax.plot([i, i], [l, h], color=col, linewidth=1)
            ax.add_patch(Rectangle((i - 0.3, min(o, cl)), 0.6, max(abs(cl - o), 1e-12), color=col))
        ax.set_title(title, color="white", fontsize=11)
        ax.tick_params(colors="#888", labelsize=8)
        ax.grid(color="#222", linewidth=0.5)
        for sp in ax.spines.values():
            sp.set_color("#333")
        ax.set_xlim(-1, len(k))
        ax.autoscale(axis="y")
        buf = io.BytesIO()
        fig.savefig(buf, format="png", bbox_inches="tight")
        plt.close(fig)
        return buf.getvalue()
    except Exception as e:
        log("chart hata", sym, str(e)[:120])
        return None


# ================= TELEGRAM =================
def tg_send(chat, text, photo=None):
    if not TOKEN or not chat:
        return False
    base = f"https://api.telegram.org/bot{TOKEN}"
    try:
        if photo is not None:
            data = {"chat_id": chat, "caption": text[:1020], "parse_mode": "HTML"}
            if isinstance(photo, bytes):
                r = requests.post(base + "/sendPhoto", data=data,
                                  files={"photo": ("chart.png", photo)}, timeout=30)
            else:
                data["photo"] = photo
                r = requests.post(base + "/sendPhoto", data=data, timeout=30)
            if r.ok:
                return True
            log("sendPhoto hata", r.text[:200])
        r = requests.post(base + "/sendMessage", data={
            "chat_id": chat, "text": text[:4000], "parse_mode": "HTML",
            "disable_web_page_preview": True}, timeout=30)
        return r.ok
    except Exception as e:
        log("telegram hata", e)
        return False


def route(priority):
    if not CHAT_VIP:
        return [CHAT_FREE]
    if priority == HIGH:
        return [CHAT_VIP]
    if priority == MID:
        return [CHAT_VIP, CHAT_FREE]
    return [CHAT_FREE]


def format_signal(s):
    return (
        f"🚨 <b>{s['type']}</b>\n"
        f"🪙 <b>{html.escape(s['coin'])}</b>\n\n"
        f"📊 <b>Durum:</b> {s['summary']}\n"
        f"📈 <b>Neden önemli?</b> {s['why']}\n"
        f"🔗 <b>Kaynak:</b> {s['source']}\n"
        f"⚡️ <b>Öncelik:</b> {PRIO_TXT[s['priority']]}\n\n"
        f"<i>Finansal tavsiye değildir. Kendi araştırmanı yap, risk yönetimi uygula.</i>"
    )


def links(base):
    return (f'<a href="https://www.tradingview.com/chart/?symbol=BITGET:{base}USDT.P">Grafik</a> | '
            f'<a href="https://www.bitget.com/futures/usdt/{base}USDT">Bitget</a>')


def fmt_usd(x):
    if x >= 1e9: return f"${x/1e9:.2f}B"
    if x >= 1e6: return f"${x/1e6:.2f}M"
    if x >= 1e3: return f"${x/1e3:.0f}K"
    return f"${x:.0f}"


# ================= VERİ =================
def get_tickers():
    return bitget("/api/v2/mix/market/tickers", {"productType": PT})


def build_pool(tickers):
    pool = []
    for t in tickers:
        try:
            s = t["symbol"]
            if not s.endswith("USDT"):
                continue
            base = s[:-4]
            if base in STABLES:
                continue
            qv = float(t.get("usdtVolume") or t.get("quoteVolume") or 0)
            if qv < MIN_24H_VOL:
                continue
            chg = float(t.get("change24h") or 0) * 100
            pool.append({"sym": s, "base": base, "qv": qv, "chg": chg})
        except Exception:
            continue
    return pool


# ================= MODÜLLER =================
def analyze_volume(p):
    out = []
    try:
        k = candles(p["sym"], "5m", 40)[:-1]       # son (oluşan) mumu at
        if len(k) < 25:
            return out
        qv = [float(c[6]) for c in k]
        last = qv[-1]
        avg = sum(qv[-21:-1]) / 20
        if avg <= 0:
            return out
        ratio = last / avg
        move = float(k[-1][4]) / float(k[-3][1]) - 1
        if ratio >= VOL_RATIO_MIN and last >= VOL_MIN_USD:
            if ratio >= 8 and abs(move) >= 0.03:
                pr = HIGH
            elif ratio >= 5 or abs(move) >= 0.02:
                pr = MID
            else:
                pr = LOW
            yon = "yukarı" if move >= 0 else "aşağı"
            out.append({
                "key": f"vol:{p['sym']}", "kind": "vol", "type": "Ani Hacim Patlaması",
                "coin": f"{p['base']} ({p['base']}/USDT)", "sym": p["sym"], "base": p["base"],
                "summary": f"Son 5dk hacmi {fmt_usd(last)}; önceki 20 mum ortalamasının <b>{ratio:.1f}x</b> katı. "
                           f"Son 15dk fiyat hareketi {move*100:+.2f}% ({yon}).",
                "why": f"Ani hacim artışı genellikle haber, büyük oyuncu girişi veya likidite hareketi işareti olabilir. "
                       f"24s hacim {fmt_usd(p['qv'])}, 24s değişim {p['chg']:+.1f}%.",
                "source": f"Bitget Futures 5dk veri | {links(p['base'])}", "priority": pr})
    except Exception as e:
        log("vol hata", p["sym"], str(e)[:100])
    return out


def analyze_breakout(p):
    out = []
    try:
        k = candles(p["sym"], "1H", 60)[:-1]
        if len(k) < 52:
            return out
        prev = k[-49:-1]
        hi = max(float(c[2]) for c in prev)
        lo = min(float(c[3]) for c in prev)
        c = k[-1]
        close, vol = float(c[4]), float(c[6])
        avg = sum(float(x[6]) for x in prev) / len(prev)
        if avg <= 0 or vol < 1.5 * avg:
            return out
        if close > hi:
            tip, txt, lvl = "Direnç Kırılımı", "yukarı", hi
        elif close < lo:
            tip, txt, lvl = "Destek Kırılımı", "aşağı", lo
        else:
            return out
        out.append({
            "key": f"brk:{p['sym']}:{txt}", "kind": "brk", "type": f"Teknik: {tip} (1s)",
            "coin": f"{p['base']} ({p['base']}/USDT)", "sym": p["sym"], "base": p["base"],
            "summary": f"1s mum kapanışı son 48 saatlik seviyeyi ({lvl:g}) {txt} kırdı. Kapanış: {close:g}.",
            "why": f"Kırılım mumunda hacim ortalamanın {vol/avg:.1f}x katı; hacimli kırılımlar daha anlamlı kabul edilir. "
                   f"Sahte kırılım riski her zaman vardır.",
            "source": f"Bitget Futures 1s veri | {links(p['base'])}", "priority": MID})
    except Exception as e:
        log("brk hata", p["sym"], str(e)[:100])
    return out


def fetch_fills(sym):
    try:
        d = bitget("/api/v2/mix/market/fills-history", {
            "symbol": sym, "productType": PT, "limit": 1000,
            "startTime": int((now - WHALE_WINDOW_SEC) * 1000), "endTime": int(now * 1000)})
        if isinstance(d, dict):
            d = d.get("fillList") or d.get("list") or []
        if d:
            return d
    except Exception:
        pass
    d = bitget("/api/v2/mix/market/fills", {"symbol": sym, "productType": PT, "limit": 100})
    if isinstance(d, dict):
        d = d.get("fillList") or d.get("list") or []
    return d


def analyze_whale(p):
    out = []
    try:
        buys = sells = 0.0
        nb = ns = 0
        biggest = 0.0
        cut = (now - WHALE_WINDOW_SEC) * 1000
        for t in fetch_fills(p["sym"]):
            if int(t.get("ts", 0)) < cut:
                continue
            usd = float(t["price"]) * float(t["size"])
            if usd < WHALE_MIN_USD:
                continue
            biggest = max(biggest, usd)
            if str(t.get("side", "")).lower() == "sell":
                sells += usd; ns += 1
            else:
                buys += usd; nb += 1
        tot = buys + sells
        if tot >= WHALE_MIN_USD:
            net = buys - sells
            yon = "ALIM" if net >= 0 else "SATIM"
            out.append({
                "key": f"whale:{p['sym']}:{yon}", "kind": "whale", "type": f"Whale Hareketi ({yon} baskısı)",
                "coin": f"{p['base']} ({p['base']}/USDT)", "sym": p["sym"], "base": p["base"],
                "summary": f"Son {WHALE_WINDOW_SEC//60}dk'da büyük işlemler: {nb} alım ({fmt_usd(buys)}) / {ns} satım ({fmt_usd(sells)}). "
                           f"En büyük tek işlem {fmt_usd(biggest)}.",
                "why": f"Net büyük işlem akışı {fmt_usd(abs(net))} {yon.lower()} yönünde. Büyük oyuncuların aktivitesi kısa vadeli yönü etkileyebilir.",
                "source": f"Bitget Futures işlem akışı | {links(p['base'])}",
                "priority": HIGH if tot >= 2_000_000 else MID})
    except Exception as e:
        log("whale hata", p["sym"], str(e)[:100])
    return out


def whale_alert_module():
    out = []
    if not WHALE_ALERT_KEY:
        return out
    try:
        d = http_get("https://api.whale-alert.io/v1/transactions", {
            "api_key": WHALE_ALERT_KEY, "min_value": 5_000_000,
            "start": int(now - 900), "limit": 20})
        for t in d.get("transactions", []):
            fr = t.get("from", {}).get("owner_type", "?")
            to = t.get("to", {}).get("owner_type", "?")
            fo = t.get("from", {}).get("owner", "") or fr
            tt = t.get("to", {}).get("owner", "") or to
            sym = t["symbol"].upper()
            usd = float(t["amount_usd"])
            if fr == "exchange" and to != "exchange":
                note = "Borsadan çıkış (genelde biriktirme/HODL işareti olarak yorumlanır)."
            elif to == "exchange" and fr != "exchange":
                note = "Borsaya giriş (satış hazırlığı ihtimali)."
            else:
                note = "Büyük transfer; yönü belirsiz."
            out.append({
                "key": f"wa:{t.get('hash', t['id'])}", "kind": "list", "type": "Whale Transferi",
                "coin": f"{sym}", "sym": None, "base": sym,
                "summary": f"{t['amount']:,.0f} {sym} ({fmt_usd(usd)}) — {html.escape(str(fo))} → {html.escape(str(tt))}.",
                "why": note,
                "source": f'Whale Alert | <a href="https://whale-alert.io/transaction/{t["blockchain"]}/{t["hash"]}">İşlem</a>',
                "priority": HIGH if usd >= 20_000_000 else MID})
    except Exception as e:
        log("whale alert hata", str(e)[:100])
    return out


def listing_module(symset):
    found = []
    cutoff = (now - 3 * 3600) * 1000
    # Binance (engellenirse atlanır)
    try:
        d = http_get("https://www.binance.com/bapi/composite/v1/public/cms/article/list/query",
                     {"type": 1, "catalogId": 48, "pageNo": 1, "pageSize": 10})
        for a in d["data"]["catalogs"][0]["articles"]:
            if a.get("releaseDate", 0) >= cutoff:
                found.append(("Binance", a["title"],
                              f"https://www.binance.com/en/support/announcement/{a['code']}", a["code"]))
    except Exception as e:
        log("binance listing hata", str(e)[:100])
    # OKX
    try:
        d = http_get("https://www.okx.com/api/v5/support/announcements",
                     {"annType": "announcements-new-listings"})
        for a in d["data"][0]["details"][:10]:
            if int(a.get("pTime", 0)) >= cutoff:
                found.append(("OKX", a["title"], a["url"], a["url"]))
    except Exception as e:
        log("okx listing hata", str(e)[:100])
    # Bitget
    try:
        d = http_get(BG + "/api/v2/public/annoucements",
                     {"language": "en_US", "annType": "coin_listings"})
        for a in d.get("data", [])[:10]:
            if int(a.get("cTime", 0)) >= cutoff:
                found.append(("Bitget", a["annTitle"], a["annUrl"], a.get("annId", a["annUrl"])))
    except Exception as e:
        log("bitget listing hata", str(e)[:100])

    out = []
    for ex, title, url, ident in found:
        m = re.search(r"\(([A-Z0-9]{2,10})\)", title)
        base = m.group(1) if m else ""
        sym = f"{base}USDT" if base and f"{base}USDT" in symset else None
        out.append({
            "key": f"list:{ex}:{ident}", "kind": "list", "type": "Yeni Listeleme / Duyuru",
            "coin": f"{html.escape(title)}", "sym": sym, "base": base or ex,
            "summary": f"{ex} yeni listeleme duyurusu yayınladı.",
            "why": "Büyük borsa listelemeleri genellikle kısa vadede likidite ve fiyat oynaklığı yaratır; "
                   "duyuru sonrası ilk dakikalarda spread ve volatilite yüksek olabilir.",
            "source": f'{ex} Duyuru | <a href="{html.escape(url)}">Link</a>',
            "priority": HIGH if ex == "Binance" else MID})
    return out


def bitget_module(state, tickers):
    out = []
    snap = {}
    for t in tickers:
        try:
            sym = t["symbol"]
            if not sym.endswith("USDT"):
                continue
            base = sym[:-4]
            if base in STABLES:
                continue
            price = float(t["lastPr"])
            fr = float(t.get("fundingRate") or 0)
            oi = float(t.get("holdingAmount") or 0) * price
            qv = float(t.get("usdtVolume") or t.get("quoteVolume") or 0)
            if qv < 3_000_000:
                continue
            snap[sym] = [oi, now]
            # Funding
            if abs(fr) >= FUNDING_ABS:
                yon = "Long'lar kalabalık (long squeeze riski)" if fr > 0 else "Short'lar kalabalık (short squeeze riski)"
                out.append({
                    "key": f"fund:{sym}:{'p' if fr > 0 else 'n'}", "kind": "fund", "type": "Aşırı Funding Rate",
                    "coin": f"{base} ({base}/USDT Perp)", "sym": sym, "base": base,
                    "summary": f"Funding rate {fr*100:+.3f}%. 24s hacim {fmt_usd(qv)}.",
                    "why": f"{yon}. Aşırı funding, ters yönlü sert hareket olasılığını artırabilir; tek başına sinyal değildir.",
                    "source": f"Bitget Futures | {links(base)}", "priority": MID if abs(fr) >= 0.002 else LOW})
            # OI patlaması
            prev = state["oi"].get(sym)
            if prev and 240 <= now - prev[1] <= 3600 and prev[0] >= OI_MIN_USD:
                g = oi / prev[0] - 1
                if g >= OI_GROWTH:
                    out.append({
                        "key": f"oi:{sym}", "kind": "oi", "type": "Open Interest Patlaması",
                        "coin": f"{base} ({base}/USDT Perp)", "sym": sym, "base": base,
                        "summary": f"OI ~{int((now-prev[1])/60)}dk içinde {g*100:+.1f}% arttı ({fmt_usd(prev[0])} → {fmt_usd(oi)}). "
                                   f"Funding {fr*100:+.3f}%.",
                        "why": "Hızlı OI artışı yeni pozisyon girişi ve yaklaşan volatilite anlamına gelebilir; yön için fiyat/hacim ile birlikte değerlendir.",
                        "source": f"Bitget Futures | {links(base)}", "priority": HIGH if g >= 0.3 else MID})
        except Exception:
            continue
    if snap:
        state["oi"] = snap
    return out


def trending_module(symset):
    out = []
    try:
        tr = http_get("https://api.coingecko.com/api/v3/search/trending")["coins"]
        ids = [c["item"]["id"] for c in tr][:15]
        if not ids:
            return out
        mk = http_get("https://api.coingecko.com/api/v3/coins/markets", {
            "vs_currency": "usd", "ids": ",".join(ids)})
        for m in mk:
            mc = m.get("market_cap") or 0
            if 0 < mc <= LOWCAP_MAX and (m.get("total_volume") or 0) >= 500_000:
                sym = m["symbol"].upper()
                bsym = f"{sym}USDT" if f"{sym}USDT" in symset else None
                out.append({
                    "key": f"trend:{m['id']}", "kind": "trend", "type": "Erken Fırsat: Sosyal İlgi (Trend)",
                    "coin": f"{m['name']} ({sym})", "sym": bsym, "base": sym, "image": None if bsym else m.get("image"),
                    "summary": f"CoinGecko trend listesinde. Market cap {fmt_usd(mc)}, 24s hacim {fmt_usd(m['total_volume'])}, "
                               f"24s değişim {(m.get('price_change_percentage_24h') or 0):+.1f}%.",
                    "why": "Düşük market cap + ani arama/sosyal ilgi erken fazlara işaret edebilir; aynı zamanda yüksek risk ve düşük likidite içerir.",
                    "source": f'CoinGecko Trending | <a href="https://www.coingecko.com/en/coins/{m["id"]}">Coin sayfası</a>',
                    "priority": LOW})
    except Exception as e:
        log("trend hata", str(e)[:100])
    return out


# ================= ANA AKIŞ =================
def main():
    state = load_state()
    signals = []

    def safe(name, fn, *a):
        try:
            r = fn(*a)
            return list(r) if r else []
        except Exception:
            log(name, "çöktü:", traceback.format_exc()[-300:])
            return []

    tickers = []
    try:
        tickers = get_tickers()
    except Exception as e:
        log("ticker hata", e)

    pool = build_pool(tickers)
    symset = {p["sym"] for p in pool} | {t["symbol"] for t in tickers if "symbol" in t}

    by_vol = sorted(pool, key=lambda x: x["qv"], reverse=True)
    cand = by_vol[:100]
    gainers = sorted(pool, key=lambda x: abs(x["chg"]), reverse=True)[:30]
    seen = {p["sym"] for p in cand}
    cand += [g for g in gainers if g["sym"] not in seen]
    log(f"{len(tickers)} ticker, {len(pool)} havuz, {len(cand)} taranacak")

    if cand:
        with ThreadPoolExecutor(6) as ex:
            for r in ex.map(analyze_volume, cand):
                signals += r
            for r in ex.map(analyze_breakout, by_vol[:50]):
                signals += r
            for r in ex.map(analyze_whale, by_vol[:20]):
                signals += r

    signals += safe("whale_alert", whale_alert_module)
    signals += safe("listing", listing_module, symset)
    signals += safe("bitget", bitget_module, state, tickers)
    signals += safe("trend", trending_module, symset)

    # tekrar engelle
    fresh, keys = [], set()
    for s in signals:
        if s["key"] in keys or is_dup(state, s["key"], s["kind"]):
            continue
        keys.add(s["key"])
        fresh.append(s)

    fresh.sort(key=lambda s: s["priority"])
    fresh = fresh[:MAX_SIGNALS_PER_RUN]
    log(f"{len(signals)} aday, {len(fresh)} gönderilecek")

    for s in fresh:
        try:
            img = s.get("image")
            if img is None and s.get("sym"):
                img = make_chart(s["sym"], f"{s['base']}/USDT 15dk (Bitget)")
            text = format_signal(s)
            ok = False
            for chat in route(s["priority"]):
                ok = tg_send(chat, text, img) or ok
            if ok:
                state["sent"][s["key"]] = now
            time.sleep(1.2)
        except Exception:
            log("gönderim hata", traceback.format_exc()[-300:])

    save_state(state)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("KRİTİK:", traceback.format_exc())
