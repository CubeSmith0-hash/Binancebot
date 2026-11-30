"""
Futbol Haber Sinyal Botu (sürekli / anlık mod)
- Güvenilir RSS kaynaklarını (yabancı + Türk) her POLL_INTERVAL saniyede bir paralel tarar
- Spekülasyon/dedikodu haberlerini eler
- Aciliyet seviyesi belirler (🔴 / 🟠 / 🟢)
- Görsel/video ile Telegram kanalına gönderir
- Gönderilen haberleri football_state.json içinde tutar (tekrar atmaz)

Gerekli secret'lar: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
Opsiyonel: ANTHROPIC_API_KEY (kaliteli Türkçe çeviri için)
"""
import os
import re
import json
import time
import html
import logging
from calendar import timegm
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import quote_plus

import feedparser
import requests
from bs4 import BeautifulSoup

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("football-bot")

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5")
LANG = os.environ.get("BOT_LANG", "tr")  # tr = Türkçe özet, en = orijinal
STATE_FILE = "football_state.json"
MAX_AGE_MIN = int(os.environ.get("MAX_AGE_MIN", "120"))
MAX_SEND_PER_CYCLE = int(os.environ.get("MAX_SEND_PER_CYCLE", "15"))
SEND_ON_FIRST_RUN = os.environ.get("SEND_ON_FIRST_RUN", "false").lower() == "true"
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "60"))   # tarama aralığı (sn)
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "0"))         # 0 = tek tur, >0 = bu süre boyunca döngü


def gn(query, hl="tr", gl="TR", ceid="TR:tr"):
    """Google News RSS adresi üretir."""
    return (
        "https://news.google.com/rss/search?q=" + quote_plus(query)
        + f"&hl={hl}&gl={gl}&ceid={ceid}"
    )


# (isim, rss url, güven seviyesi: 1 = resmi/en güvenilir, 2 = prestijli medya)
FEEDS = [
    # ---- Yabancı kaynaklar (doğrudan RSS)
    ("UEFA", "https://www.uefa.com/rssfeed/news/rss.xml", 1),
    ("BBC Sport", "https://feeds.bbci.co.uk/sport/football/rss.xml", 1),
    ("Sky Sports", "https://www.skysports.com/rss/12040", 1),
    ("The Guardian", "https://www.theguardian.com/football/rss", 2),
    ("The Independent", "https://www.independent.co.uk/sport/football/rss", 2),
    ("FourFourTwo", "https://www.fourfourtwo.com/feeds/all", 2),
    ("CBS Sports", "https://www.cbssports.com/rss/headlines/soccer/", 2),
    ("Football Italia", "https://football-italia.net/feed/", 2),
    ("Marca", "https://e00-marca.uecdn.es/rss/futbol/primera-division.xml", 2),
    ("Gazzetta", "https://www.gazzetta.it/rss/calcio.xml", 2),
    # ---- Yabancı kaynaklar (Google News üzerinden)
    ("ESPN", gn("site:espn.com soccer when:3h", "en-US", "US", "US:en"), 2),
    ("Goal", gn("site:goal.com when:3h", "en-US", "US", "US:en"), 2),
    ("Telegraph", gn("site:telegraph.co.uk football when:3h", "en-GB", "GB", "GB:en"), 2),
    ("AS", gn("site:as.com futbol when:3h", "es", "ES", "ES:es"), 2),
    ("L'Équipe", gn("site:lequipe.fr football when:3h", "fr", "FR", "FR:fr"), 2),
    # ---- Türk kaynakları (Google News üzerinden)
    ("TFF", gn("site:tff.org when:6h"), 1),
    ("TRT Spor", gn("site:trtspor.com.tr futbol when:3h"), 1),
    ("beIN SPORTS", gn("site:beinsports.com.tr futbol when:3h"), 2),
    ("Sporx", gn("site:sporx.com futbol when:3h"), 2),
    ("Fanatik", gn("site:fanatik.com.tr futbol when:3h"), 2),
    ("Fotomaç", gn("site:fotomac.com.tr futbol when:3h"), 2),
    ("NTV Spor", gn("site:ntvspor.net futbol when:3h"), 2),
    ("A Spor", gn("site:aspor.com.tr futbol when:3h"), 2),
    ("Sabah Spor", gn("site:sabah.com.tr futbol when:3h"), 2),
    ("Hürriyet", gn("site:hurriyet.com.tr futbol when:3h"), 2),
    ("Milliyet", gn("site:milliyet.com.tr futbol when:3h"), 2),
    ("Süper Lig (Genel)", gn("Süper Lig son dakika when:1h"), 2),
]

# Bu kaynaklar zaten Türkçe: çeviriye gönderilmez
TR_SOURCES = {
    "TFF", "TRT Spor", "beIN SPORTS", "Sporx", "Fanatik", "Fotomaç", "NTV Spor",
    "A Spor", "Sabah Spor", "Hürriyet", "Milliyet", "Süper Lig (Genel)",
}

RUMOR_WORDS = [
    "rumour", "rumor", "gossip", "linked with", "eyeing", "eyes move", "tipped to",
    "could join", "wants to sign", "monitoring", "transfer talk", "paper talk",
    "iddia", "söylenti", "kulis", "radarında", "gündeminde", "ilgileniyor",
    "takip ediyor", "adı geçiyor", "gözdesi", "listesinde",
]

RED_WORDS = [
    "official", "confirmed", "here we go", "signs", "signed", "sacked", "dismissed",
    "ruled out", "injury", "injured", "banned", "suspended", "dies", "death",
    "wins the", "champions", "title", "appointed", "resigns", "world record",
    "red card", "scandal", "investigation",
    # Türkçe
    "resmen", "açıkladı", "imzaladı", "imzayı attı", "sakatlandı", "sakatlık",
    "kovuldu", "görevden", "istifa", "şampiyon", "vefat", "hayatını kaybetti",
    "kırmızı kart", "ceza aldı", "men edildi", "ayrıldı", "son dakika",
    "kadro dışı", "tff", "pfdk", "disiplin",
]
ORANGE_WORDS = [
    "agree", "agreed", "bid", "deal", "talks", "lineup", "squad", "contract",
    "extend", "return", "doubt", "fitness", "preview", "draw", "fixture",
    # Türkçe
    "anlaşma", "anlaştı", "görüşme", "teklif", "sözleşme", "kadro", "ilk 11",
    "muhtemel 11", "maç önü", "fikstür", "şüpheli", "yeni sezon", "tur atladı",
]

HASHTAGS = {
    "real madrid": "#RealMadrid", "barcelona": "#Barcelona", "atletico": "#Atletico",
    "manchester united": "#MUFC", "manchester city": "#ManCity", "liverpool": "#LFC",
    "arsenal": "#Arsenal", "chelsea": "#Chelsea", "tottenham": "#THFC",
    "bayern": "#FCBayern", "dortmund": "#BVB", "juventus": "#Juventus",
    "inter": "#Inter", "milan": "#ACMilan", "napoli": "#Napoli", "psg": "#PSG",
    "galatasaray": "#Galatasaray", "fenerbahçe": "#Fenerbahce", "fenerbahce": "#Fenerbahce",
    "beşiktaş": "#Besiktas", "besiktas": "#Besiktas", "trabzonspor": "#Trabzonspor",
    "başakşehir": "#Basaksehir", "kasımpaşa": "#Kasimpasa", "adana demirspor": "#AdanaDemirspor",
    "premier league": "#PremierLeague", "la liga": "#LaLiga", "serie a": "#SerieA",
    "bundesliga": "#Bundesliga", "ligue 1": "#Ligue1", "süper lig": "#SüperLig",
    "champions league": "#UCL", "şampiyonlar ligi": "#UCL", "europa league": "#UEL",
    "avrupa ligi": "#UEL", "world cup": "#WorldCup", "dünya kupası": "#WorldCup",
    "milli takım": "#Milliler", "tff": "#TFF",
    "fifa": "#FIFA", "uefa": "#UEFA", "mbappe": "#Mbappe", "mbappé": "#Mbappe",
    "haaland": "#Haaland", "messi": "#Messi", "ronaldo": "#Ronaldo", "salah": "#Salah",
}

UA = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml, */*",
    "Accept-Language": "en-US,en;q=0.9",
}


# ---------------------------------------------------------------- state
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log.error("State okunamadı: %s", e)
    return {"seen": [], "titles": [], "initialized": False}


def save_state(state):
    state["seen"] = state["seen"][-8000:]
    state["titles"] = state["titles"][-500:]
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------- helpers
def tlow(text):
    """Türkçe 'İ' harfini de doğru küçültür."""
    return (text or "").replace("İ", "i").lower()


def clean_text(raw):
    return re.sub(r"\s+", " ", BeautifulSoup(raw or "", "html.parser").get_text(" ")).strip()


def tokens(title):
    return {w for w in re.findall(r"\w+", tlow(title)) if len(w) > 3}


def similar(a, b):
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return False
    return len(ta & tb) / len(ta | tb) >= 0.55


def entry_age_min(entry):
    t = entry.get("published_parsed") or entry.get("updated_parsed")
    if not t:
        return 0
    return (time.time() - timegm(t)) / 60


def find_media(entry, allow_page_fetch=True):
    """(image_url, video_url) döndürür."""
    image, video = None, None
    for m in entry.get("media_content", []) or []:
        url, typ = m.get("url"), (m.get("type") or "") + (m.get("medium") or "")
        if url and "video" in typ:
            video = video or url
        elif url:
            image = image or url
    for m in entry.get("media_thumbnail", []) or []:
        if m.get("url"):
            image = image or m["url"]
    for l in entry.get("links", []) or []:
        if l.get("rel") == "enclosure":
            if "video" in (l.get("type") or ""):
                video = video or l.get("href")
            elif "image" in (l.get("type") or ""):
                image = image or l.get("href")
    if not image:
        for src in re.findall(r'<img[^>]+src="([^"]+)"', entry.get("summary", "") or ""):
            image = src
            break
    if not image and allow_page_fetch and entry.get("link"):
        try:
            r = requests.get(entry["link"], headers=UA, timeout=8)
            og = BeautifulSoup(r.text, "html.parser").find("meta", property="og:image")
            if og and og.get("content"):
                image = og["content"]
        except Exception:
            pass
    return image, video


def urgency(title, summary, trust):
    text = tlow(f"{title} {summary}")
    if any(w in text for w in RED_WORDS):
        return "🔴 ACİL"
    if any(w in text for w in ORANGE_WORDS) or trust == 1:
        return "🟠 ÖNEMLİ"
    return "🟢 STANDART"


def is_rumor(title, summary):
    t = tlow(title)
    return any(w in t for w in RUMOR_WORDS)


def make_hashtags(text):
    low = tlow(text)
    tags = []
    for k, v in HASHTAGS.items():
        if k in low and v not in tags:
            tags.append(v)
    tags.append("#Futbol")
    return " ".join(tags[:6])


def summarize(text, n_sentences=3, limit=420):
    sentences = re.split(r"(?<=[.!?])\s+", text)
    out = " ".join(sentences[:n_sentences]).strip()
    return out[:limit].rsplit(" ", 1)[0] + "…" if len(out) > limit else out


def shorten(text, n=100):
    """Başlığı kelimenin ortasında kesmeden kısaltır."""
    if len(text) <= n:
        return text
    return text[:n].rsplit(" ", 1)[0].rstrip(",.;:-") + "…"


# ---------------------------------------------------------------- çeviri
_tr_cache = {}
_fail = {"claude": 0, "gtx": 0, "mymemory": 0}  # 3 hata -> geçici devre dışı
_fail_until = {"claude": 0, "gtx": 0, "mymemory": 0}
MAX_FAIL = 3
COOLDOWN = 300  # sn: devre dışı kalan çeviri yöntemi 5 dk sonra tekrar denenir


def _claude(text):
    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": ANTHROPIC_KEY,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": ANTHROPIC_MODEL,
            "max_tokens": 600,
            "messages": [{
                "role": "user",
                "content": (
                    "Aşağıdaki futbol haberi metnini akıcı, doğal ve haber diliyle "
                    "Türkçeye çevir. Oyuncu, takım ve kişi adlarını değiştirme. "
                    "Sadece çeviriyi yaz, başka hiçbir şey ekleme.\n\n" + text
                ),
            }],
        },
        timeout=40,
    )
    r.raise_for_status()
    return r.json()["content"][0]["text"].strip()


def _gtx(text):
    r = requests.get(
        "https://translate.googleapis.com/translate_a/single",
        params={"client": "gtx", "sl": "auto", "tl": "tr", "dt": "t", "q": text},
        headers=UA,
        timeout=15,
    )
    r.raise_for_status()
    data = r.json()
    return "".join(p[0] for p in data[0] if p and p[0]).strip()


def _mymemory(text):
    r = requests.get(
        "https://api.mymemory.translated.net/get",
        params={"q": text[:450], "langpair": "en|tr"},
        timeout=15,
    )
    r.raise_for_status()
    out = r.json()["responseData"]["translatedText"]
    if "MYMEMORY WARNING" in out.upper():
        raise RuntimeError("MyMemory limit")
    return out.strip()


def translate(text):
    if LANG != "tr" or not text:
        return text
    text = text[:900]
    if text in _tr_cache:
        return _tr_cache[text]
    if len(_tr_cache) > 500:
        _tr_cache.clear()

    methods = []
    if ANTHROPIC_KEY:
        methods.append(("claude", _claude))
    methods += [("gtx", _gtx), ("mymemory", _mymemory)]

    result = None
    now = time.time()
    for name, fn in methods:
        if _fail[name] >= MAX_FAIL:
            if now < _fail_until[name]:
                continue
            _fail[name] = 0  # bekleme bitti, tekrar dene
        try:
            result = fn(text)
            if result:
                _fail[name] = 0
                break
        except Exception as e:
            _fail[name] += 1
            if _fail[name] >= MAX_FAIL:
                _fail_until[name] = time.time() + COOLDOWN
            log.warning("%s çeviri hatası: %s", name, str(e)[:100])

    result = result or text
    _tr_cache[text] = result
    return result


# ---------------------------------------------------------------- telegram
def tg(method, **payload):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    for attempt in range(3):
        try:
            r = requests.post(url, data=payload, timeout=30)
            if r.status_code == 429:
                time.sleep(r.json().get("parameters", {}).get("retry_after", 5))
                continue
            return r.ok, r.text
        except Exception as e:
            log.warning("Telegram hata (%s): %s", attempt + 1, e)
            time.sleep(2)
    return False, "failed"


def send_signal(item):
    is_tr = item["source"] in TR_SOURCES
    title_tr = shorten(item["title"] if is_tr else translate(item["title"]))
    summ = ""
    if item["summary"]:
        summ = item["summary"] if is_tr else translate(item["summary"])
    esc = html.escape
    parts = [item["urgency"], f"<b>{esc(title_tr)}</b>"]
    if summ:
        parts.append(esc(summ))
    parts.append(f"📰 <a href=\"{esc(item['link'])}\">{esc(item['source'])}</a>\n{item['tags']}")
    caption = "\n\n".join(parts)

    if item["video"]:
        ok, _ = tg("sendVideo", chat_id=CHAT_ID, video=item["video"],
                   caption=caption[:1024], parse_mode="HTML")
        if ok:
            return True
    if item["image"]:
        ok, _ = tg("sendPhoto", chat_id=CHAT_ID, photo=item["image"],
                   caption=caption[:1024], parse_mode="HTML")
        if ok:
            return True
    ok, resp = tg("sendMessage", chat_id=CHAT_ID, text=caption[:4096],
                  parse_mode="HTML", disable_web_page_preview=False)
    if not ok:
        log.error("Gönderilemedi: %s", resp[:200])
    return ok


# ---------------------------------------------------------------- tarama
def fetch_feed(url):
    """RSS'i tarayıcı başlıklarıyla çek, feedparser'a içeriği ver."""
    try:
        r = requests.get(url, headers=UA, timeout=12)
        if r.ok and r.content:
            return feedparser.parse(r.content)
    except Exception:
        pass
    return feedparser.parse(url, request_headers=UA)


def _scan_one(feed_def):
    name, url, trust = feed_def
    gnews = "news.google.com" in url
    try:
        feed = fetch_feed(url)
        if not feed.entries:
            log.warning("Boş/erişilemeyen kaynak: %s", name)
            return []
        out = []
        for e in feed.entries[:25]:
            link = e.get("link", "")
            uid = e.get("id") or link
            if not uid:
                continue
            title = clean_text(e.get("title", ""))
            if gnews and " - " in title:
                title = title.rsplit(" - ", 1)[0].strip()  # sondaki kaynak adını at
            if not title:
                continue
            out.append({"uid": uid, "title": title, "link": link,
                        "source": name, "trust": trust, "entry": e, "gnews": gnews})
        return out
    except Exception as ex:
        log.error("%s taranamadı: %s", name, ex)
        return []


def collect(state):
    """Tüm kaynakları paralel tarar, daha önce görülmeyenleri döndürür."""
    seen = set(state["seen"])
    items, batch_uids = [], set()
    with ThreadPoolExecutor(max_workers=len(FEEDS)) as ex:
        for result in ex.map(_scan_one, FEEDS):
            for it in result:
                if it["uid"] in seen or it["uid"] in batch_uids:
                    continue
                batch_uids.add(it["uid"])
                items.append(it)
    return items


def run_cycle(state):
    first_run = not state.get("initialized")
    items = collect(state)
    log.info("%d yeni aday haber", len(items))

    # en güvenilir kaynak önce, kendi içinde en yeni önce
    items.sort(key=lambda i: (i["trust"], entry_age_min(i["entry"])))

    sent = 0
    for it in items:
        state["seen"].append(it["uid"])
        e = it["entry"]

        if first_run and not SEND_ON_FIRST_RUN:
            continue
        if entry_age_min(e) > MAX_AGE_MIN:
            continue

        # Google News özetleri sadece başlık tekrarı olduğu için boş bırakılır
        summary_raw = "" if it["gnews"] else clean_text(e.get("summary", ""))
        if is_rumor(it["title"], summary_raw):
            log.info("Spekülasyon elendi: %s", it["title"])
            continue
        if any(similar(it["title"], t) for t in state["titles"]):
            log.info("Tekrar haber elendi: %s", it["title"])
            continue
        if sent >= MAX_SEND_PER_CYCLE:
            # limit aşıldı: görüldü sayma, sonraki turda tekrar denensin
            state["seen"].pop()
            continue

        image, video = find_media(e, allow_page_fetch=not it["gnews"])
        it.update({
            "summary": summarize(summary_raw),
            "urgency": urgency(it["title"], summary_raw, it["trust"]),
            "image": image,
            "video": video,
            "tags": make_hashtags(f"{it['title']} {summary_raw}"),
        })
        if send_signal(it):
            sent += 1
            state["titles"].append(it["title"])
            time.sleep(1)
        else:
            # gönderilemedi: sonraki turda yeniden denensin
            state["seen"].pop()

    state["initialized"] = True
    state["last_run"] = datetime.now(timezone.utc).isoformat()
    save_state(state)
    log.info("Tur bitti. Gönderilen: %d", sent)


def main():
    if not TOKEN or not CHAT_ID:
        raise SystemExit("TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID gerekli")

    state = load_state()
    started = time.time()

    while True:
        cycle_start = time.time()
        try:
            run_cycle(state)
        except Exception as ex:
            log.exception("Tur hatası: %s", ex)

        if RUN_SECONDS <= 0:
            break
        elapsed = time.time() - started
        if elapsed + POLL_INTERVAL >= RUN_SECONDS:
            break
        time.sleep(max(1, POLL_INTERVAL - (time.time() - cycle_start)))

    save_state(state)
    log.info("Çıkış.")


if __name__ == "__main__":
    main()
