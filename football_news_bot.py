"""
Futbol Haber Sinyal Botu
- Güvenilir RSS kaynaklarını tarar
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
from datetime import datetime, timezone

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
MAX_AGE_MIN = int(os.environ.get("MAX_AGE_MIN", "180"))
MAX_SEND_PER_RUN = int(os.environ.get("MAX_SEND_PER_RUN", "8"))
SEND_ON_FIRST_RUN = os.environ.get("SEND_ON_FIRST_RUN", "false").lower() == "true"

# (isim, rss url, güven seviyesi: 1 = resmi/en güvenilir, 2 = prestijli medya)
FEEDS = [
    ("UEFA", "https://www.uefa.com/rssfeed/news/rss.xml", 1),
    ("BBC Sport", "https://feeds.bbci.co.uk/sport/football/rss.xml", 1),
    ("Sky Sports", "https://www.skysports.com/rss/12040", 1),
    ("ESPN", "https://www.espn.com/espn/rss/soccer/news", 2),
    ("The Guardian", "https://www.theguardian.com/football/rss", 2),
    ("Goal", "https://www.goal.com/feeds/en/news", 2),
    ("The Independent", "https://www.independent.co.uk/sport/football/rss", 2),
    ("Telegraph", "https://www.telegraph.co.uk/football/rss.xml", 2),
    ("FourFourTwo", "https://www.fourfourtwo.com/feeds/all", 2),
    ("Marca", "https://e00-marca.uecdn.es/rss/futbol/primera-division.xml", 2),
    ("AS", "https://as.com/rss/tags/ultimas_noticias.xml", 2),
    ("Gazzetta", "https://www.gazzetta.it/rss/calcio.xml", 2),
    ("L'Équipe", "https://www.lequipe.fr/rss/actu_rss_Football.xml", 2),
]

RUMOR_WORDS = [
    "rumour", "rumor", "gossip", "linked with", "eyeing", "eyes move", "tipped to",
    "could join", "wants to sign", "monitoring", "transfer talk", "paper talk",
    "iddia", "söylenti",
]

RED_WORDS = [
    "official", "confirmed", "here we go", "signs", "signed", "sacked", "dismissed",
    "ruled out", "injury", "injured", "banned", "suspended", "dies", "death",
    "wins the", "champions", "title", "appointed", "resigns", "world record",
    "red card", "scandal", "investigation",
]
ORANGE_WORDS = [
    "agree", "agreed", "bid", "deal", "talks", "lineup", "squad", "contract",
    "extend", "return", "doubt", "fitness", "preview", "draw", "fixture",
]

HASHTAGS = {
    "real madrid": "#RealMadrid", "barcelona": "#Barcelona", "atletico": "#Atletico",
    "manchester united": "#MUFC", "manchester city": "#ManCity", "liverpool": "#LFC",
    "arsenal": "#Arsenal", "chelsea": "#Chelsea", "tottenham": "#THFC",
    "bayern": "#FCBayern", "dortmund": "#BVB", "juventus": "#Juventus",
    "inter": "#Inter", "milan": "#ACMilan", "napoli": "#Napoli", "psg": "#PSG",
    "galatasaray": "#Galatasaray", "fenerbahçe": "#Fenerbahce", "fenerbahce": "#Fenerbahce",
    "beşiktaş": "#Besiktas", "besiktas": "#Besiktas", "trabzonspor": "#Trabzonspor",
    "premier league": "#PremierLeague", "la liga": "#LaLiga", "serie a": "#SerieA",
    "bundesliga": "#Bundesliga", "ligue 1": "#Ligue1", "süper lig": "#SüperLig",
    "champions league": "#UCL", "europa league": "#UEL", "world cup": "#WorldCup",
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
    state["seen"] = state["seen"][-4000:]
    state["titles"] = state["titles"][-300:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)


# ---------------------------------------------------------------- helpers
def clean_text(raw):
    return re.sub(r"\s+", " ", BeautifulSoup(raw or "", "html.parser").get_text(" ")).strip()


def tokens(title):
    return {w for w in re.findall(r"\w+", title.lower()) if len(w) > 3}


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


def find_media(entry):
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
    if not image and entry.get("link"):
        try:
            r = requests.get(entry["link"], headers=UA, timeout=8)
            og = BeautifulSoup(r.text, "html.parser").find("meta", property="og:image")
            if og and og.get("content"):
                image = og["content"]
        except Exception:
            pass
    return image, video


def urgency(title, summary, trust):
    text = f"{title} {summary}".lower()
    if any(w in text for w in RED_WORDS):
        return "🔴 ACİL"
    if any(w in text for w in ORANGE_WORDS) or trust == 1:
        return "🟠 ÖNEMLİ"
    return "🟢 STANDART"


def is_rumor(title, summary):
    t = f"{title}".lower()
    return any(w in t for w in RUMOR_WORDS)


def make_hashtags(text):
    low = text.lower()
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
_fail = {"claude": 0, "gtx": 0, "mymemory": 0}  # 3 hata -> bu çalışmada devre dışı
MAX_FAIL = 3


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

    methods = []
    if ANTHROPIC_KEY:
        methods.append(("claude", _claude))
    methods += [("gtx", _gtx), ("mymemory", _mymemory)]

    result = None
    for name, fn in methods:
        if _fail[name] >= MAX_FAIL:
            continue
        try:
            result = fn(text)
            if result:
                _fail[name] = 0
                break
        except Exception as e:
            _fail[name] += 1
            log.warning("%s çeviri hatası: %s", name, str(e)[:100])

    result = result or text
    _tr_cache[text] = result
    time.sleep(0.5)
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
    title_tr = shorten(translate(item["title"]))
    summ = translate(item["summary"]) if item["summary"] else ""
    esc = html.escape
    caption = (
        f"{item['urgency']}\n\n"
        f"<b>{esc(title_tr)}</b>\n\n"
        f"{esc(summ)}\n\n"
        f"📰 <a href=\"{esc(item['link'])}\">{esc(item['source'])}</a>\n"
        f"{item['tags']}"
    )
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


# ---------------------------------------------------------------- main
def fetch_feed(url):
    """RSS'i tarayıcı başlıklarıyla çek, feedparser'a içeriği ver."""
    try:
        r = requests.get(url, headers=UA, timeout=15)
        if r.ok and r.content:
            return feedparser.parse(r.content)
    except Exception:
        pass
    return feedparser.parse(url, request_headers=UA)


def collect(state):
    seen = set(state["seen"])
    items = []
    for name, url, trust in FEEDS:
        try:
            feed = fetch_feed(url)
            if not feed.entries:
                log.warning("Boş/erişilemeyen kaynak: %s", name)
                continue
            for e in feed.entries[:25]:
                link = e.get("link", "")
                uid = e.get("id") or link
                if not uid or uid in seen:
                    continue
                title = clean_text(e.get("title", ""))
                if not title:
                    continue
                items.append({
                    "uid": uid, "title": title, "link": link, "source": name,
                    "trust": trust, "entry": e,
                })
        except Exception as ex:
            log.error("%s taranamadı: %s", name, ex)
    return items


def main():
    if not TOKEN or not CHAT_ID:
        raise SystemExit("TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID gerekli")

    state = load_state()
    first_run = not state.get("initialized")
    items = collect(state)
    log.info("%d yeni aday haber", len(items))

    items.sort(key=lambda i: (i["trust"], entry_age_min(i["entry"])))

    sent = 0
    for it in items:
        state["seen"].append(it["uid"])
        e = it["entry"]

        if first_run and not SEND_ON_FIRST_RUN:
            continue
        if entry_age_min(e) > MAX_AGE_MIN:
            continue

        summary_raw = clean_text(e.get("summary", ""))
        if is_rumor(it["title"], summary_raw):
            log.info("Spekülasyon elendi: %s", it["title"])
            continue
        if any(similar(it["title"], t) for t in state["titles"]):
            log.info("Tekrar haber elendi: %s", it["title"])
            continue
        if sent >= MAX_SEND_PER_RUN:
            continue

        image, video = find_media(e)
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
            time.sleep(1.5)

    state["initialized"] = True
    state["last_run"] = datetime.now(timezone.utc).isoformat()
    save_state(state)
    log.info("Bitti. Gönderilen: %d", sent)


if __name__ == "__main__":
    main()
