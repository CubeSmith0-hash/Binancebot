"""
Futbol Haber Sinyal Botu
- Güvenilir RSS kaynaklarını tarar (yabancı + Türk medya)
- Spekülasyon/dedikodu haberlerini eler
- Aciliyet seviyesi belirler (🔴 / 🟠 / 🟢)
- Sadece KALİTELİ görsel/video ile Telegram kanalına gönderir
- Gönderilen haberleri football_state.json içinde tutar (tekrar atmaz)

Gerekli secret'lar: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
Opsiyonel: ANTHROPIC_API_KEY (kaliteli Türkçe çeviri için)
"""
import io
import os
import re
import json
import time
import html
import shutil
import logging
import tempfile
import subprocess
from calendar import timegm
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import feedparser
import requests
from bs4 import BeautifulSoup

try:
    from PIL import Image, ImageStat
except Exception:  # Pillow yoksa görseller doğrulanamaz, kullanılmaz
    Image = None

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("football-bot")

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5")
LANG = os.environ.get("BOT_LANG", "tr")  # tr = Türkçe özet, en = orijinal
STATE_FILE = "football_state.json"
MAX_AGE_MIN = int(os.environ.get("MAX_AGE_MIN", "60"))
MAX_SEND_PER_RUN = int(os.environ.get("MAX_SEND_PER_RUN", "8"))
SEND_ON_FIRST_RUN = os.environ.get("SEND_ON_FIRST_RUN", "false").lower() == "true"

# Kalite eşikleri
MIN_IMG_W = int(os.environ.get("MIN_IMG_W", "800"))
MIN_IMG_H = int(os.environ.get("MIN_IMG_H", "450"))
MIN_IMG_BYTES = int(os.environ.get("MIN_IMG_BYTES", "30000"))
MIN_VIDEO_H = int(os.environ.get("MIN_VIDEO_H", "480"))
MAX_VIDEO_MB = int(os.environ.get("MAX_VIDEO_MB", "40"))
MAX_VIDEO_SEC = int(os.environ.get("MAX_VIDEO_SEC", "300"))
# true yapılırsa kaliteli görsel/video bulunamayan haber hiç gönderilmez
REQUIRE_MEDIA = os.environ.get("REQUIRE_MEDIA", "false").lower() == "true"


def F(name, url, trust, lang="en", gnews=False):
    """lang='tr' ise çeviri yapılmaz. gnews=True ise Google News RSS'tir."""
    return {"name": name, "url": url, "trust": trust, "lang": lang, "gnews": gnews}


# trust: 1 = resmi/en güvenilir, 2 = prestijli medya
FEEDS = [
    # --- Yabancı kaynaklar
    F("UEFA", "https://www.uefa.com/rssfeed/news/rss.xml", 1),
    F("BBC Sport", "https://feeds.bbci.co.uk/sport/football/rss.xml", 1),
    F("Sky Sports", "https://www.skysports.com/rss/12040", 1),
    F("ESPN", "https://www.espn.com/espn/rss/soccer/news", 2),
    F("The Guardian", "https://www.theguardian.com/football/rss", 2),
    F("Goal", "https://www.goal.com/feeds/en/news", 2),
    F("The Independent", "https://www.independent.co.uk/sport/football/rss", 2),
    F("Telegraph", "https://www.telegraph.co.uk/football/rss.xml", 2),
    F("FourFourTwo", "https://www.fourfourtwo.com/feeds/all", 2),
    F("Marca", "https://e00-marca.uecdn.es/rss/futbol/primera-division.xml", 2, "es"),
    F("AS", "https://as.com/rss/tags/ultimas_noticias.xml", 2, "es"),
    F("Gazzetta", "https://www.gazzetta.it/rss/calcio.xml", 2, "it"),
    F("L'Équipe", "https://www.lequipe.fr/rss/actu_rss_Football.xml", 2, "fr"),
    # --- Türk medya (Türkçe, çevrilmez)
    F("beIN SPORTS", "https://news.google.com/rss/search?q=site:beinsports.com.tr+when:2h"
                     "&hl=tr&gl=TR&ceid=TR:tr", 1, "tr", gnews=True),
    F("Fanatik", "https://www.fanatik.com.tr/rss/anasayfa", 2, "tr"),
    F("Fotomaç", "https://www.fotomac.com.tr/rss/anasayfa.xml", 2, "tr"),
    F("A Spor", "https://www.aspor.com.tr/rss/anasayfa.xml", 2, "tr"),
    F("Sabah Spor", "https://www.sabah.com.tr/rss/spor.xml", 2, "tr"),
    F("NTV Spor", "https://www.ntvspor.net/rss", 2, "tr"),
    F("Hürriyet Spor", "https://www.hurriyet.com.tr/rss/spor", 2, "tr"),
    F("Habertürk Spor", "https://www.haberturk.com/rss/spor.xml", 2, "tr"),
    F("Milliyet Spor", "https://www.milliyet.com.tr/rss/rssnew/sporrss.xml", 2, "tr"),
    F("Anadolu Ajansı", "https://www.aa.com.tr/tr/rss/default?cat=spor", 1, "tr"),
]

RUMOR_WORDS = [
    "rumour", "rumor", "gossip", "linked with", "eyeing", "eyes move", "tipped to",
    "could join", "wants to sign", "monitoring", "transfer talk", "paper talk",
    "iddia", "söylenti", "kulis", "radarında", "gözüne kestirdi", "gözünü dikti",
    "ilgileniyor", "masada", "gündemde", "dedikodu",
]

RED_WORDS = [
    "official", "confirmed", "here we go", "signs", "signed", "sacked", "dismissed",
    "ruled out", "injury", "injured", "banned", "suspended", "dies", "death",
    "wins the", "champions", "title", "appointed", "resigns", "world record",
    "red card", "scandal", "investigation",
    "resmen", "imzayı attı", "imza attı", "sakatlandı", "sakatlık", "kırmızı kart",
    "istifa", "görevden alındı", "vefat", "hayatını kaybetti", "şampiyon",
    "ceza aldı", "kadro dışı", "yolları ayrıldı", "ayrıldı",
]
ORANGE_WORDS = [
    "agree", "agreed", "bid", "deal", "talks", "lineup", "squad", "contract",
    "extend", "return", "doubt", "fitness", "preview", "draw", "fixture",
    "anlaşma", "anlaştı", "teklif", "ilk 11", "kadro", "sözleşme", "transfer",
    "karar", "açıklama", "son dakika", "bonservis",
]

HASHTAGS = {
    "real madrid": "#RealMadrid", "barcelona": "#Barcelona", "atletico": "#Atletico",
    "manchester united": "#MUFC", "manchester city": "#ManCity", "liverpool": "#LFC",
    "arsenal": "#Arsenal", "chelsea": "#Chelsea", "tottenham": "#THFC",
    "bayern": "#FCBayern", "dortmund": "#BVB", "juventus": "#Juventus",
    "inter": "#Inter", "milan": "#ACMilan", "napoli": "#Napoli", "psg": "#PSG",
    "galatasaray": "#Galatasaray", "fenerbahçe": "#Fenerbahce", "fenerbahce": "#Fenerbahce",
    "beşiktaş": "#Besiktas", "besiktas": "#Besiktas", "trabzonspor": "#Trabzonspor",
    "başakşehir": "#Basaksehir", "samsunspor": "#Samsunspor",
    "premier league": "#PremierLeague", "la liga": "#LaLiga", "serie a": "#SerieA",
    "bundesliga": "#Bundesliga", "ligue 1": "#Ligue1", "süper lig": "#SüperLig",
    "champions league": "#UCL", "şampiyonlar ligi": "#UCL",
    "europa league": "#UEL", "avrupa ligi": "#UEL", "world cup": "#WorldCup",
    "dünya kupası": "#WorldCup", "a milli": "#ATakım", "milli takım": "#Milliler",
    "tff": "#TFF", "fifa": "#FIFA", "uefa": "#UEFA", "mbappe": "#Mbappe",
    "mbappé": "#Mbappe", "haaland": "#Haaland", "messi": "#Messi",
    "ronaldo": "#Ronaldo", "salah": "#Salah",
}

UA = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

BAD_FILE_WORDS = [
    "logo", "placeholder", "avatar", "sprite", "icon", "blank", "favicon",
    "noimage", "no-image", "no_image", "default", "spacer", "pixel", "watermark",
]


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
    state["seen"] = state["seen"][-5000:]
    state["titles"] = state["titles"][-400:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)


# ---------------------------------------------------------------- helpers
def low(s):
    """Türkçe 'İ' harfini düzgün küçültür."""
    return (s or "").replace("İ", "i").lower()


def clean_text(raw):
    return re.sub(r"\s+", " ", BeautifulSoup(raw or "", "html.parser").get_text(" ")).strip()


def tokens(title):
    return {w for w in re.findall(r"\w+", low(title)) if len(w) > 3}


def similar(a, b):
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return False
    return len(ta & tb) / len(ta | tb) >= 0.55


def entry_age_min(entry):
    """Haberin yaşı (dakika). Tarih yoksa None döner."""
    t = entry.get("published_parsed") or entry.get("updated_parsed")
    if not t:
        return None
    return (time.time() - timegm(t)) / 60


def urgency(title, summary, trust):
    text = low(f"{title} {summary}")
    if any(w in text for w in RED_WORDS):
        return "🔴 ACİL"
    if any(w in text for w in ORANGE_WORDS) or trust == 1:
        return "🟠 ÖNEMLİ"
    return "🟢 STANDART"


def is_rumor(title, summary):
    t = low(title)
    return any(w in t for w in RUMOR_WORDS)


def make_hashtags(text):
    t = low(text)
    tags = []
    for k, v in HASHTAGS.items():
        if k in t and v not in tags:
            tags.append(v)
    tags.append("#Futbol")
    return " ".join(tags[:6])


def summarize(text, n_sentences=3, limit=420):
    sentences = re.split(r"(?<=[.!?])\s+", text)
    out = " ".join(sentences[:n_sentences]).strip()
    return out[:limit].rsplit(" ", 1)[0] + "…" if len(out) > limit else out


def shorten(text, n=100):
    """Metni kelimenin ortasında kesmeden kısaltır."""
    if len(text) <= n:
        return text
    return text[:n].rsplit(" ", 1)[0].rstrip(",.;:-") + "…"


def _int(v):
    try:
        return int(float(v))
    except Exception:
        return 0


def uniq(seq):
    seen, out = set(), []
    for x in seq:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


# ---------------------------------------------------------------- medya: aday toplama
def is_video_url(u):
    path = urlparse(u).path.lower()
    return path.endswith((".mp4", ".m4v", ".mov")) and ".m3u8" not in u.lower()


def decode_gnews(url):
    """Google News yönlendirme linkini gerçek haber linkine çevirir."""
    try:
        from googlenewsdecoder import gnewsdecoder
        r = gnewsdecoder(url, interval=1)
        if r.get("status") and r.get("decoded_url"):
            return r["decoded_url"]
    except Exception as e:
        log.warning("Google News linki çözülemedi: %s", str(e)[:80])
    return None


def page_meta(url):
    """Haber sayfasındaki og:image / og:video bilgilerini alır."""
    out = {"images": [], "videos": []}
    try:
        r = requests.get(url, headers=UA, timeout=12)
        if not r.ok:
            return out
        soup = BeautifulSoup(r.text, "html.parser")

        def metas(*names):
            vals = []
            for n in names:
                tags = soup.find_all("meta", attrs={"property": n}) + \
                    soup.find_all("meta", attrs={"name": n})
                for t in tags:
                    c = t.get("content")
                    if c:
                        vals.append(urljoin(url, c))
            return vals

        out["images"] = metas("og:image", "og:image:secure_url", "twitter:image",
                              "twitter:image:src")
        out["videos"] = [v for v in metas("og:video", "og:video:url", "og:video:secure_url",
                                          "twitter:player:stream") if is_video_url(v)]
    except Exception as e:
        log.warning("Sayfa okunamadı: %s", str(e)[:80])
    return out


def rss_media_candidates(entry):
    imgs, vids = [], []
    for m in entry.get("media_content", []) or []:
        url = m.get("url")
        if not url:
            continue
        typ = ((m.get("type") or "") + (m.get("medium") or "")).lower()
        if "video" in typ or is_video_url(url):
            if is_video_url(url) or "mp4" in typ:
                vids.append(url)
        else:
            imgs.append((_int(m.get("width")), url))
    for m in entry.get("media_thumbnail", []) or []:
        if m.get("url"):
            imgs.append((_int(m.get("width")), m["url"]))
    for l in entry.get("links", []) or []:
        if l.get("rel") == "enclosure" and l.get("href"):
            typ = (l.get("type") or "").lower()
            if "video" in typ and is_video_url(l["href"]):
                vids.append(l["href"])
            elif "image" in typ:
                imgs.append((0, l["href"]))
    chunks = [entry.get("summary", "") or ""]
    for c in entry.get("content", []) or []:
        chunks.append(c.get("value", "") or "")
    for chunk in chunks:
        for src in re.findall(r'<img[^>]+(?:data-src|src)="([^"]+)"', chunk):
            imgs.append((0, src))
    imgs.sort(key=lambda x: -x[0])
    return [u for _, u in imgs], vids


def upgrade_urls(u):
    """Küçük resim URL'sinin büyük sürümünü de dener (olmazsa orijinal kalır)."""
    out = []
    u2 = re.sub(r"(ichef\.bbci\.co\.uk/(?:ace/)?(?:standard|news)/)\d+/", r"\g<1>1024/", u)
    out.append(u2)
    u3 = re.sub(r"-\d{2,4}x\d{2,4}(\.(?:jpe?g|png|webp))", r"\1", u)
    out.append(u3)
    if "i.guim.co.uk" in u:
        out.append(re.sub(r"width=\d+", "width=1200", u))
    out.append(u)
    return uniq(out)


def download(url, max_mb, referer=None, timeout=20):
    headers = dict(UA)
    headers["Accept"] = "*/*"
    if referer:
        headers["Referer"] = referer
    limit = max_mb * 1024 * 1024
    try:
        with requests.get(url, headers=headers, stream=True, timeout=timeout) as r:
            if not r.ok:
                return None
            clen = _int(r.headers.get("Content-Length"))
            if clen and clen > limit:
                return None
            buf = bytearray()
            for chunk in r.iter_content(65536):
                buf += chunk
                if len(buf) > limit:
                    return None
            return bytes(buf)
    except Exception:
        return None


# ---------------------------------------------------------------- medya: kalite kontrol
def check_image(data, url=""):
    """Kaliteliyse (bytes, w, h) döndürür, değilse None."""
    if Image is None or not data or len(data) < MIN_IMG_BYTES:
        return None
    name = os.path.basename(urlparse(url).path).lower()
    if any(w in name for w in BAD_FILE_WORDS):
        return None
    try:
        im = Image.open(io.BytesIO(data))
        fmt = (im.format or "").upper()
        im.load()
    except Exception:
        return None
    w, h = im.size
    if w < MIN_IMG_W or h < MIN_IMG_H:
        return None
    ratio = w / h
    if ratio < 0.6 or ratio > 2.4:
        return None
    try:  # boş / tek renkli resimleri ele
        stat = ImageStat.Stat(im.convert("L"))
        if stat.stddev[0] < 12:
            return None
    except Exception:
        pass
    # Telegram sınırları: w+h <= 10000, dosya <= 10MB
    if fmt in ("JPEG", "PNG") and len(data) <= 9 * 1024 * 1024 and (w + h) <= 10000:
        return data, w, h
    try:
        im = im.convert("RGB")
        if max(w, h) > 2560:
            scale = 2560 / max(w, h)
            im = im.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=92)
        return buf.getvalue(), im.size[0], im.size[1]
    except Exception:
        return None


def probe_video(data):
    """ffprobe varsa {'w','h','codec','dur'} döndürür, yoksa None."""
    if not shutil.which("ffprobe"):
        return None
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4") as f:
            f.write(data)
            f.flush()
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height,codec_name:format=duration",
                 "-of", "json", f.name],
                capture_output=True, text=True, timeout=30,
            )
        info = json.loads(out.stdout)
        s = info["streams"][0]
        return {
            "w": _int(s.get("width")), "h": _int(s.get("height")),
            "codec": s.get("codec_name", ""),
            "dur": float(info.get("format", {}).get("duration") or 0),
        }
    except Exception:
        return {"w": 0, "h": 0, "codec": "", "dur": 0, "bad": True}


def check_video(data):
    """Kaliteliyse (bytes, w, h) döndürür, değilse None."""
    if not data or len(data) < 500 * 1024:
        return None
    info = probe_video(data)
    if info is None:  # ffprobe yok: doğrulanamadı, sadece boyuta güven
        log.warning("ffprobe yok, video çözünürlüğü doğrulanamadı")
        return data, None, None
    if info.get("bad"):
        return None
    if info["h"] < MIN_VIDEO_H or info["codec"] != "h264":
        return None
    if info["dur"] and info["dur"] > MAX_VIDEO_SEC:
        return None
    return data, info["w"], info["h"]


def pick_image(cands, referer):
    best = None
    for url in cands:
        data = download(url, 12, referer)
        res = check_image(data, url) if data else None
        if not res:
            continue
        if best is None or res[1] * res[2] > best[1] * best[2]:
            best = res
        if res[1] >= 1280:  # yeterince büyük, aramayı bitir
            break
    return best


def pick_video(cands, referer):
    for url in cands:
        data = download(url, MAX_VIDEO_MB, referer, timeout=60)
        res = check_video(data) if data else None
        if res:
            return res
    return None


def get_media(item):
    """Haber için kaliteli (photo, video) döndürür. Her biri (bytes, w, h) veya None."""
    e = item["entry"]
    page_url = item["link"]
    if item["gnews"]:
        real = decode_gnews(page_url)
        if real:
            page_url = real
            item["link"] = real
        else:
            page_url = ""

    meta = page_meta(page_url) if page_url and "news.google.com" not in page_url \
        else {"images": [], "videos": []}
    rss_imgs, rss_vids = rss_media_candidates(e)

    img_cands = []
    for u in uniq(meta["images"] + rss_imgs):
        img_cands += upgrade_urls(u)
    img_cands = uniq(img_cands)[:10]
    vid_cands = uniq(meta["videos"] + rss_vids)[:3]

    referer = page_url or None
    photo = pick_image(img_cands, referer) if img_cands else None
    video = pick_video(vid_cands, referer) if vid_cands else None
    return photo, video


# ---------------------------------------------------------------- çeviri
_tr_cache = {}
_fail = {"claude": 0, "gtx": 0, "mymemory": 0}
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


def translate(text, lang="en"):
    if LANG != "tr" or not text or lang == "tr":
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
def tg(method, files=None, **payload):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    for attempt in range(3):
        try:
            r = requests.post(url, data=payload, files=files, timeout=120)
            if r.status_code == 429:
                time.sleep(r.json().get("parameters", {}).get("retry_after", 5))
                continue
            if not r.ok:
                log.warning("Telegram %s hata: %s", method, r.text[:200])
            return r.ok, r.text
        except Exception as e:
            log.warning("Telegram hata (%s): %s", attempt + 1, e)
            time.sleep(2)
    return False, "failed"


def build_caption(item, title, summ, limit):
    esc = html.escape
    footer = (f"📰 <a href=\"{esc(item['link'])}\">{esc(item['source'])}</a>\n"
              f"{item['tags']}")

    def make(s):
        parts = [item["urgency"], f"<b>{esc(title)}</b>"]
        if s:
            parts.append(esc(s))
        parts.append(footer)
        return "\n\n".join(parts)

    cap = make(summ)
    while len(cap) > limit and summ:
        summ = shorten(summ, len(summ) - 60) if len(summ) > 60 else ""
        cap = make(summ)
    return cap


def send_signal(item):
    lang = item["lang"]
    title = shorten(translate(item["title"], lang))
    summ = translate(item["summary"], lang) if item["summary"] else ""
    photo, video = item.get("photo"), item.get("video")

    if photo or video:
        cap = build_caption(item, title, summ, 1024)
        if photo and video:
            media = [
                {"type": "photo", "media": "attach://p", "caption": cap, "parse_mode": "HTML"},
                {"type": "video", "media": "attach://v", "supports_streaming": True},
            ]
            if video[1] and video[2]:
                media[1]["width"], media[1]["height"] = video[1], video[2]
            ok, _ = tg("sendMediaGroup",
                       files={"p": ("photo.jpg", photo[0]), "v": ("video.mp4", video[0])},
                       chat_id=CHAT_ID, media=json.dumps(media))
            if ok:
                return True
        if video:
            extra = {}
            if video[1] and video[2]:
                extra = {"width": video[1], "height": video[2]}
            ok, _ = tg("sendVideo", files={"video": ("video.mp4", video[0])},
                       chat_id=CHAT_ID, caption=cap, parse_mode="HTML",
                       supports_streaming="true", **extra)
            if ok:
                return True
        if photo:
            ok, _ = tg("sendPhoto", files={"photo": ("photo.jpg", photo[0])},
                       chat_id=CHAT_ID, caption=cap, parse_mode="HTML")
            if ok:
                return True

    if REQUIRE_MEDIA:
        return False
    cap = build_caption(item, title, summ, 4096)
    ok, resp = tg("sendMessage", chat_id=CHAT_ID, text=cap, parse_mode="HTML",
                  disable_web_page_preview=False)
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
    for f in FEEDS:
        try:
            feed = fetch_feed(f["url"])
            if not feed.entries:
                log.warning("Boş/erişilemeyen kaynak: %s", f["name"])
                continue
            for e in feed.entries[:25]:
                link = e.get("link", "")
                uid = e.get("id") or link
                if not uid or uid in seen:
                    continue
                title = clean_text(e.get("title", ""))
                if f["gnews"]:
                    title = re.sub(r"\s+-\s+[^-]{2,40}$", "", title)
                if not title:
                    continue
                items.append({
                    "uid": uid, "title": title, "link": link, "source": f["name"],
                    "trust": f["trust"], "lang": f["lang"], "gnews": f["gnews"],
                    "entry": e,
                })
        except Exception as ex:
            log.error("%s taranamadı: %s", f["name"], ex)
    return items


def main():
    if not TOKEN or not CHAT_ID:
        raise SystemExit("TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID gerekli")

    state = load_state()
    first_run = not state.get("initialized")
    items = collect(state)
    log.info("%d yeni aday haber (first_run=%s)", len(items), first_run)

    def sort_key(i):
        age = entry_age_min(i["entry"])
        return (i["trust"], age if age is not None else 10**9)

    items.sort(key=sort_key)

    sent = 0
    for it in items:
        state["seen"].append(it["uid"])
        e = it["entry"]

        if first_run and not SEND_ON_FIRST_RUN:
            continue

        age = entry_age_min(e)
        if age is None:
            log.info("Tarihsiz haber atlandı: %s", it["title"])
            continue
        if age > MAX_AGE_MIN:
            continue

        summary_raw = "" if it["gnews"] else clean_text(e.get("summary", ""))
        if is_rumor(it["title"], summary_raw):
            log.info("Spekülasyon elendi: %s", it["title"])
            continue
        if any(similar(it["title"], t) for t in state["titles"]):
            log.info("Tekrar haber elendi: %s", it["title"])
            continue
        if sent >= MAX_SEND_PER_RUN:
            continue

        photo, video = get_media(it)
        log.info("Medya [%s]: foto=%s video=%s", it["title"][:40],
                 f"{photo[1]}x{photo[2]}" if photo else "yok",
                 f"{video[1]}x{video[2]}" if video else "yok")
        if REQUIRE_MEDIA and not (photo or video):
            continue

        it.update({
            "summary": summarize(summary_raw),
            "urgency": urgency(it["title"], summary_raw, it["trust"]),
            "photo": photo,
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
