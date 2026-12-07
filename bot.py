#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bitget USDT-M Futures - Gercek Zamanli Orderflow Sinyal Botu
------------------------------------------------------------
Veri : Bitget public WebSocket v2 (instType=USDT-FUTURES)
       - "books"  : tam orderbook (snapshot + update)
       - "trade"  : trade-by-trade, side = taker (agresor) yonu
Cikti: Konsol + signals.jsonl + (opsiyonel) Telegram

Skor sistemi: her metrik 0-100 (50 = notr, >50 long, <50 short).
Event metrikleri (absorption, sweep, divergence) ayrica 0-100 "strength" uretir.
"""
import asyncio
import json
import math
import os
import statistics
import time
import traceback
from collections import defaultdict, deque
from dataclasses import dataclass

import aiohttp
import websockets

WS_URL = "wss://ws.bitget.com/v2/ws/public"


# ----------------------------------------------------------------- config
def _env(key, default, cast=float):
    v = os.getenv(key)
    return default if v is None or v.strip() == "" else cast(v)


def _scale_map(raw):
    out = {}
    for part in raw.split(","):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip().upper()] = float(v)
    return out


class Cfg:
    symbols = [s.strip().upper() for s in
               _env("SYMBOLS", "BTCUSDT,ETHUSDT,SOLUSDT", str).split(",") if s.strip()]
    # esikler (USD notional). SCALE_OVERRIDES ornek: "BTCUSDT:2,SOLUSDT:0.3"
    whale_usd = _env("WHALE_USD", 100_000)
    wall_usd = _env("WALL_USD", 150_000)
    scale = _scale_map(_env("SCALE_OVERRIDES", "", str))
    # sinyal
    min_conf = _env("MIN_CONFLUENCE", 58)        # weak sinyal esigi
    strong_conf = _env("STRONG_CONFLUENCE", 68)  # strong sinyal esigi
    event_min = _env("EVENT_MIN_STRENGTH", 60)   # sweep/absorption/divergence esigi
    agree_weak = _env("AGREE_WEAK", 3, int)      # skoru >=60 / <=40 olan min metrik sayisi
    agree_strong = _env("AGREE_STRONG", 5, int)
    cooldown = _env("COOLDOWN_SEC", 300)
    warmup_min = _env("WARMUP_MIN", 10)
    # metrik parametreleri
    fp_bps = _env("FOOTPRINT_BPS", 2.0)          # footprint fiyat kovasi (bps)
    profile_bars = _env("PROFILE_BARS", 60, int)  # profil icin 1m bar sayisi
    wall_mult = _env("WALL_MULT", 5.0)           # wall = medyan seviye buyuklugunun kati
    wall_age = _env("WALL_MIN_AGE_SEC", 10)
    abs_delta = _env("ABS_DELTA", 0.25)
    abs_vol = _env("ABS_VOL_MULT", 1.5)
    abs_move = _env("ABS_MOVE_ATR", 0.15)
    sweep_lb = _env("SWEEP_LOOKBACK", 30, int)
    div_min = _env("DIV_MIN", 0.02)
    spike_mult = _env("SPIKE_MULT", 2.5)
    # calisma
    interval = _env("ANALYZE_INTERVAL", 1.0)
    status_sec = _env("STATUS_SEC", 60)
    run_seconds = _env("RUN_SECONDS", 0)         # 0 = sonsuz
    reconnect_sec = _env("RECONNECT_SEC", 1800)
    tg_token = _env("TELEGRAM_BOT_TOKEN", "", str)
    tg_chat = _env("TELEGRAM_CHAT_ID", "", str)
    signals_file = _env("SIGNALS_FILE", "signals.jsonl", str)
    trade_keep_ms = 330_000

    def whale(self, sym):
        return self.whale_usd * self.scale.get(sym, 1.0)

    def wall(self, sym):
        return self.wall_usd * self.scale.get(sym, 1.0)


CFG = Cfg()

WEIGHTS = {"obi": .12, "cvd": .15, "aggr": .12, "profile": .06, "absorb": .10,
           "sweep": .08, "walls": .07, "div": .08, "spike": .08, "mtf": .14}
SHORT = {"obi": "OBI", "cvd": "CVD", "aggr": "AGR", "profile": "PRF", "absorb": "ABS",
         "sweep": "SWP", "walls": "WAL", "div": "DIV", "spike": "VOL", "mtf": "MTF"}


def log(*a):
    print(time.strftime("%H:%M:%S", time.gmtime()), *a, flush=True)


def clip(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def score_from_ratio(r, gain=1.0):
    return 50.0 + 50.0 * clip(r * gain, -1, 1)


def fmt(p):
    return f"{p:.8g}"


def nice_step(x):
    if x <= 0:
        return 0.01
    e = 10 ** math.floor(math.log10(x))
    m = x / e
    return e * (1 if m < 1.5 else 2 if m < 3.5 else 5 if m < 7.5 else 10)


@dataclass
class M:
    score: float = 50.0     # 0-100 (50 notr)
    strength: float = 0.0   # event gucu 0-100
    dir: int = 0            # event yonu +1 long / -1 short
    note: str = ""


# ----------------------------------------------------------------- state
class Bar:
    __slots__ = ("t", "o", "h", "l", "c", "buy", "sell", "cvd", "fp")

    def __init__(self, t, price, track_fp):
        self.t = t
        self.o = self.h = self.l = self.c = price
        self.buy = self.sell = 0.0
        self.cvd = 0.0
        self.fp = defaultdict(lambda: [0.0, 0.0]) if track_fp else None

    @property
    def vol(self):
        return self.buy + self.sell

    @property
    def delta(self):
        return self.buy - self.sell


class Sym:
    def __init__(self, name):
        self.name = name
        self.bids, self.asks = {}, {}
        self.book_ts = 0.0
        self.book_ok = False
        self.trades = deque()      # (ts_ms, price, size, is_buy)
        self.whales = deque()      # (ts_ms, notional, is_buy)
        self.bars = {60: deque(maxlen=400), 300: deque(maxlen=200), 900: deque(maxlen=100)}
        self.sess_buy = self.sess_sell = 0.0
        self.sess_day = None
        self.last = None
        self.last_trade_ts = 0
        self.seen, self.seen_q = set(), deque()
        self.step = None
        self.walls = {}
        self.wall_events = deque()  # (ts, dir, usd)
        self.start = time.time()
        self.cooldown = {}
        self.obi_ema = None
        self.prof = (0.0, None)
        self.last_status = 0.0

    # -- trades
    def on_trade(self, ts, price, size, is_buy, tid):
        if tid:
            if tid in self.seen:
                return
            self.seen.add(tid)
            self.seen_q.append(tid)
            if len(self.seen_q) > 5000:
                self.seen.discard(self.seen_q.popleft())
        day = ts // 86_400_000
        if day != self.sess_day:
            self.sess_day = day
            self.sess_buy = self.sess_sell = 0.0
        if is_buy:
            self.sess_buy += size
        else:
            self.sess_sell += size
        self.last, self.last_trade_ts = price, ts
        if self.step is None:
            self.step = nice_step(price * CFG.fp_bps / 1e4)
        self.trades.append((ts, price, size, is_buy))
        cut = ts - CFG.trade_keep_ms
        while self.trades and self.trades[0][0] < cut:
            self.trades.popleft()
        if price * size >= CFG.whale(self.name):
            self.whales.append((ts, price * size, is_buy))
        cut = ts - 900_000
        while self.whales and self.whales[0][0] < cut:
            self.whales.popleft()
        cvd = self.sess_buy - self.sess_sell
        for tf, dq in self.bars.items():
            t0 = ts // (tf * 1000) * (tf * 1000)
            if not dq or t0 > dq[-1].t:
                dq.append(Bar(t0, price, tf == 60))
            b = dq[-1]
            b.c = price
            if price > b.h:
                b.h = price
            if price < b.l:
                b.l = price
            if is_buy:
                b.buy += size
            else:
                b.sell += size
            b.cvd = cvd
            if b.fp is not None:
                b.fp[round(price / self.step)][0 if is_buy else 1] += size

    # -- orderbook
    def on_book(self, action, bids, asks):
        if action == "snapshot":
            self.bids.clear()
            self.asks.clear()
        for side, rows in ((self.bids, bids), (self.asks, asks)):
            for row in rows:
                p, q = float(row[0]), float(row[1])
                if q == 0:
                    side.pop(p, None)
                else:
                    side[p] = q
        for side, rev in ((self.bids, True), (self.asks, False)):
            if len(side) > 400:
                keep = set(sorted(side, reverse=rev)[:250])
                for p in [p for p in side if p not in keep]:
                    del side[p]
        self.book_ts = time.time()
        self.book_ok = bool(self.bids and self.asks)

    def top(self, n):
        return (sorted(self.bids.items(), reverse=True)[:n],
                sorted(self.asks.items())[:n])


# ----------------------------------------------------------------- helpers
def wstats(s, now_ms, sec):
    cut = now_ms - sec * 1000
    buy = sell = 0.0
    hi, lo = -1e18, 1e18
    first = last = None
    n = 0
    for ts, p, sz, ib in reversed(s.trades):
        if ts < cut:
            break
        n += 1
        if last is None:
            last = p
        first = p
        if ib:
            buy += sz
        else:
            sell += sz
        hi = max(hi, p)
        lo = min(lo, p)
    return {"n": n, "buy": buy, "sell": sell, "vol": buy + sell, "delta": buy - sell,
            "first": first, "last": last, "hi": hi, "lo": lo}


def calc_atr(s):
    b = list(s.bars[60])[:-1][-14:]
    v = statistics.mean(x.h - x.l for x in b) if len(b) >= 5 else 0.0
    return max(v, (s.last or 0) * 0.0003, 1e-12)


# ----------------------------------------------------------------- metrics
def m_obi(s):
    b, a = s.top(20)
    if len(b) < 5 or len(a) < 5:
        return M()

    def imb(n):
        bv = sum(x[1] for x in b[:n])
        av = sum(x[1] for x in a[:n])
        return (bv - av) / (bv + av) if bv + av > 0 else 0.0

    i5, i10, i20 = imb(5), imb(10), imb(20)
    wb = sum(x[1] / (1 + 0.5 * i) for i, x in enumerate(b))
    wa = sum(x[1] / (1 + 0.5 * i) for i, x in enumerate(a))
    wi = (wb - wa) / (wb + wa) if wb + wa > 0 else 0.0
    raw = 0.2 * i5 + 0.2 * i10 + 0.2 * i20 + 0.4 * wi
    s.obi_ema = raw if s.obi_ema is None else 0.7 * s.obi_ema + 0.3 * raw
    return M(score_from_ratio(s.obi_ema, 1.5), note=f"obi5={i5:+.2f} obi10={i10:+.2f} obi20={i20:+.2f} w={wi:+.2f}")


def m_cvd(s):
    bars = list(s.bars[60])

    def ratio(n):
        bb = bars[-n:]
        v = sum(x.vol for x in bb)
        return (sum(x.delta for x in bb) / v if v > 0 else 0.0), sum(x.delta for x in bb)

    r5, d5 = ratio(5)
    r15, d15 = ratio(15)
    r60, d60 = ratio(60)
    sv = s.sess_buy + s.sess_sell
    rs = (s.sess_buy - s.sess_sell) / sv if sv > 0 else 0.0
    r = 0.4 * r5 + 0.3 * r15 + 0.2 * r60 + 0.1 * rs
    return M(score_from_ratio(r, 3), note=f"CVD 5m={d5:+.1f} 15m={d15:+.1f} 1h={d60:+.1f} sess={s.sess_buy - s.sess_sell:+.1f}")


def m_aggr(s, ctx, now_ms):
    w60, w300 = ctx["w60"], ctx["w300"]
    p60 = w60["delta"] / w60["vol"] if w60["vol"] > 0 else 0.0
    p300 = w300["delta"] / w300["vol"] if w300["vol"] > 0 else 0.0
    cut = now_ms - 300_000
    wb = sum(x[1] for x in s.whales if x[0] >= cut and x[2])
    ws = sum(x[1] for x in s.whales if x[0] >= cut and not x[2])
    if wb + ws > 0:
        wi = (wb - ws) / (wb + ws)
        r = 0.35 * p60 + 0.3 * p300 + 0.35 * wi
    else:
        wi = 0.0
        r = 0.5 * p60 + 0.5 * p300
    br = w60["buy"] / w60["sell"] if w60["sell"] > 0 else float("inf")
    return M(score_from_ratio(r, 2.5), note=f"buy/sell60s={br:.2f} whale buy={wb:,.0f}$ sell={ws:,.0f}$")


def get_profile(s, now):
    if now - s.prof[0] < 5:
        return s.prof[1]
    agg = defaultdict(float)
    for b in list(s.bars[60])[-CFG.profile_bars:]:
        for k, (bv, sv) in b.fp.items():
            agg[k] += bv + sv
    prof = None
    if len(agg) >= 8:
        kmin, kmax = min(agg), max(agg)
        if kmax - kmin <= 400:
            ks = list(range(kmin, kmax + 1))
            vols = [agg.get(k, 0.0) for k in ks]
            med = statistics.median(vols) or 1e-12
            poc = ks[vols.index(max(vols))]
            hvn, lvn = [], []
            for i, k in enumerate(ks):
                win = vols[max(0, i - 2): i + 3]
                if vols[i] >= 1.5 * med and vols[i] == max(win):
                    hvn.append(k)
                elif 0 < i < len(ks) - 1 and vols[i] <= 0.5 * med and vols[i] == min(win):
                    lvn.append(k)
            prof = {"poc": poc, "hvn": hvn, "lvn": lvn}
    s.prof = (now, prof)
    return prof


def m_profile(s, now):
    p = get_profile(s, now)
    if not p or s.last is None:
        return M()
    k0 = round(s.last / s.step)
    buy = sell = 0.0
    for b in list(s.bars[60])[-5:]:
        for k, (bv, sv) in b.fp.items():
            if abs(k - k0) <= 3:
                buy += bv
                sell += sv
    tot = buy + sell
    r = (buy - sell) / tot if tot > 0 else 0.0
    near = lambda arr: any(abs(k - k0) <= 2 for k in arr)
    mult, tag = 1.0, "-"
    if near(p["lvn"]):
        mult, tag = 1.3, "LVN"      # dusuk hacim: hizli hareket / momentum
    elif near(p["hvn"]):
        mult, tag = 0.7, "HVN"      # yuksek hacim: kabul / yavaslama
    bias = 0.1 if k0 > p["poc"] else -0.1 if k0 < p["poc"] else 0.0
    r = clip(r * mult + bias, -1, 1)
    return M(score_from_ratio(r, 2),
             note=f"POC={fmt(p['poc'] * s.step)} near={tag} HVN={[fmt(k * s.step) for k in p['hvn'][:3]]} LVN={[fmt(k * s.step) for k in p['lvn'][:3]]}")


def m_absorb(s, ctx):
    w, w60, atr = ctx["w120"], ctx["w60"], ctx["atr"]
    closed = list(s.bars[60])[:-1][-20:]
    if w["n"] < 20 or len(closed) < 5 or w["vol"] <= 0:
        return M()
    avg2 = 2 * statistics.mean(x.vol for x in closed)
    if avg2 <= 0:
        return M()
    vr = w["vol"] / avg2
    dr = w["delta"] / w["vol"]
    move = (w["last"] - w["first"]) / atr
    a = min(1, abs(dr) / 0.5)
    b = min(1, max(vr - 1, 0) / 2)
    d, st, note = 0, 0.0, ""
    if dr <= -CFG.abs_delta and vr >= CFG.abs_vol and move >= -CFG.abs_move:
        c = clip((move + CFG.abs_move) / (CFG.abs_move + 0.5), 0, 1)
        d, st = 1, 35 * a + 30 * b + 35 * c
        note = f"SELL absorption dr={dr:+.2f} vol={vr:.1f}x move={move:+.2f}ATR"
    elif dr >= CFG.abs_delta and vr >= CFG.abs_vol and move <= CFG.abs_move:
        c = clip((-move + CFG.abs_move) / (CFG.abs_move + 0.5), 0, 1)
        d, st = -1, 35 * a + 30 * b + 35 * c
        note = f"BUY absorption dr={dr:+.2f} vol={vr:.1f}x move={move:+.2f}ATR"
    else:  # exhaustion: fiyat gidiyor ama delta sonuyor
        prior = w["delta"] - w60["delta"]
        if move > 0.5 and prior > 0 and w60["delta"] < 0.3 * prior:
            d, st, note = -1, 40.0, "buy exhaustion"
        elif move < -0.5 and prior < 0 and w60["delta"] > 0.3 * prior:
            d, st, note = 1, 40.0, "sell exhaustion"
    return M(50 + d * st / 2, st, d, note)


def m_sweep(s, ctx):
    b = list(s.bars[60])
    N = CFG.sweep_lb
    if len(b) < N // 2 + 4 or s.last is None:
        return M()
    ref, rec = b[-(N + 3):-3], b[-3:]
    atr, px = ctx["atr"], s.last
    ph, pl = max(x.h for x in ref), min(x.l for x in ref)
    rh, rl = max(x.h for x in rec), min(x.l for x in rec)
    avg = statistics.mean(x.vol for x in ref)
    vr = sum(x.vol for x in rec) / (3 * avg) if avg > 0 else 0.0
    w = ctx["w30"]
    dr30 = w["delta"] / w["vol"] if w["vol"] > 0 else 0.0
    best = M()
    if rh > ph and (rh - ph) >= 0.05 * atr and px < ph - 0.1 * atr:   # ust likidite suprulup geri donuldu
        st = 35 * min(1, (ph - px) / atr / 0.4) + 30 * min(1, max(vr - 0.5, 0) / 1.5) + 35 * clip(-dr30 * 2, 0, 1)
        best = M(50 - st / 2, st, -1, f"sweep HIGH {fmt(ph)} -> reclaim, vol={vr:.1f}x d30={dr30:+.2f}")
    if rl < pl and (pl - rl) >= 0.05 * atr and px > pl + 0.1 * atr:   # alt likidite suprulup geri donuldu
        st = 35 * min(1, (px - pl) / atr / 0.4) + 30 * min(1, max(vr - 0.5, 0) / 1.5) + 35 * clip(dr30 * 2, 0, 1)
        if st > best.strength:
            best = M(50 + st / 2, st, 1, f"sweep LOW {fmt(pl)} -> reclaim, vol={vr:.1f}x d30={dr30:+.2f}")
    return best


def update_walls(s, now):
    b, a = s.top(20)
    if len(b) < 5 or len(a) < 5:
        return
    cur = {}
    for side, lv in (("B", b), ("A", a)):
        med = statistics.median(x[1] for x in lv)
        for p, sz in lv:
            if sz >= CFG.wall_mult * med and p * sz >= CFG.wall(s.name):
                cur[(side, p)] = sz
    for key, sz in cur.items():
        w = s.walls.get(key)
        if w is None:
            s.walls[key] = {"sz": sz, "t": now, "peak": sz}
        else:
            w["sz"] = sz
            w["peak"] = max(w["peak"], sz)
    for key, w in list(s.walls.items()):
        if key in cur:
            continue
        side, p = key
        left = (s.bids if side == "B" else s.asks).get(p, 0.0)
        pulled = left < 0.3 * w["peak"]
        consumed = s.last is not None and ((side == "B" and s.last <= p) or (side == "A" and s.last >= p))
        if now - w["t"] >= CFG.wall_age and pulled and not consumed:
            # bid wall cekildi -> bearish, ask wall cekildi -> bullish (spoof / destek kaybi)
            s.wall_events.append((now, -1 if side == "B" else 1, p * w["peak"]))
        del s.walls[key]
    while s.wall_events and now - s.wall_events[0][0] > 60:
        s.wall_events.popleft()


def m_walls(s, now):
    b, a = s.top(1)
    if not b or not a:
        return M()
    mid = (b[0][0] + a[0][0]) / 2
    bu = sum(p * w["sz"] for (sd, p), w in s.walls.items() if sd == "B" and mid - p <= mid * 0.005)
    au = sum(p * w["sz"] for (sd, p), w in s.walls.items() if sd == "A" and p - mid <= mid * 0.005)
    r = (bu - au) / (bu + au) if bu + au > 0 else 0.0
    ev = 0.0
    for ts, d, usd in s.wall_events:
        if now - ts <= 30:
            ev += d * min(1.0, usd / (2 * CFG.wall(s.name)))
    ev = clip(ev, -1, 1)
    return M(score_from_ratio(0.5 * r + 0.6 * ev, 1.0),
             note=f"bidWall={bu:,.0f}$ askWall={au:,.0f}$ pulled30s={ev:+.2f}")


def _div(s, tf, N, atr):
    b = list(s.bars[tf])
    if len(b) < N + 2 or s.last is None:
        return 0, 0.0, ""
    prev, cur = b[-(N + 1):-1], b[-1]
    vol = sum(x.vol for x in prev) + cur.vol
    if vol <= 0:
        return 0, 0.0, ""
    ih = max(range(len(prev)), key=lambda i: prev[i].h)
    il = min(range(len(prev)), key=lambda i: prev[i].l)
    best = (0, 0.0, "")
    if cur.h >= prev[ih].h and s.last >= prev[ih].h - 0.5 * atr:
        gap = (prev[ih].cvd - cur.cvd) / vol
        if gap > CFG.div_min:
            best = (-1, min(100.0, 100 * gap / (3 * CFG.div_min)), f"BEARISH div {tf // 60}m: yeni high, CVD gap={gap:.3f}")
    if cur.l <= prev[il].l and s.last <= prev[il].l + 0.5 * atr:
        gap = (cur.cvd - prev[il].cvd) / vol
        if gap > CFG.div_min:
            st = min(100.0, 100 * gap / (3 * CFG.div_min))
            if st > best[1]:
                best = (1, st, f"BULLISH div {tf // 60}m: yeni low, CVD gap={gap:.3f}")
    return best


def m_div(s, ctx):
    best = (0, 0.0, "")
    for tf, n in ((60, 30), (300, 12), (900, 8)):
        r = _div(s, tf, n, ctx["atr"])
        if r[1] > best[1]:
            best = r
    d, st, note = best
    return M(50 + d * st / 2, st, d, note)


def m_spike(s, ctx):
    w = ctx["w60"]
    closed = list(s.bars[60])[:-1][-20:]
    if len(closed) < 5 or w["n"] < 5 or w["vol"] <= 0:
        return M()
    avg = statistics.mean(x.vol for x in closed)
    vr = w["vol"] / avg if avg > 0 else 0.0
    dr = w["delta"] / w["vol"]
    if vr < CFG.spike_mult or abs(dr) < 0.15:
        return M(50, note=f"vol60s={vr:.1f}x dr={dr:+.2f}")
    st = min(1.0, 0.5 + (vr - CFG.spike_mult) / (2 * CFG.spike_mult))
    conf = min(1.0, abs(dr) / 0.4)
    sign = 1 if dr > 0 else -1
    return M(50 + 50 * sign * st * conf, note=f"SPIKE vol60s={vr:.1f}x dr={dr:+.2f}")


def m_mtf(s):
    scs, parts = [], []
    for tf, n in ((60, 3), (300, 3), (900, 2)):
        b = list(s.bars[tf])[-n:]
        v = sum(x.vol for x in b)
        r = sum(x.delta for x in b) / v if v > 0 else 0.0
        sc = score_from_ratio(r, 3)
        scs.append(sc)
        parts.append(f"{tf // 60}m={sc:.0f}")
    mean = sum(scs) / len(scs)
    aligned = all(x >= 55 for x in scs) or all(x <= 45 for x in scs)
    final = clip(50 + (mean - 50) * (1.3 if aligned else 0.6), 0, 100)
    return M(final, note=" ".join(parts) + (" ALIGNED" if aligned else ""))


# ----------------------------------------------------------------- signals
def analyze(s, now, now_ms):
    ctx = {"w30": wstats(s, now_ms, 30), "w60": wstats(s, now_ms, 60),
           "w120": wstats(s, now_ms, 120), "w300": wstats(s, now_ms, 300), "atr": calc_atr(s)}
    update_walls(s, now)
    ms = {"obi": m_obi(s), "cvd": m_cvd(s), "aggr": m_aggr(s, ctx, now_ms),
          "profile": m_profile(s, now), "absorb": m_absorb(s, ctx), "sweep": m_sweep(s, ctx),
          "walls": m_walls(s, now), "div": m_div(s, ctx), "spike": m_spike(s, ctx), "mtf": m_mtf(s)}
    conf = sum(WEIGHTS[k] * ms[k].score for k in WEIGHTS)
    return ms, conf, ctx


def build_signals(ms, conf):
    out = []
    longs = sum(m.score >= 60 for m in ms.values())
    shorts = sum(m.score <= 40 for m in ms.values())
    mtf = ms["mtf"].score
    if conf >= CFG.strong_conf and longs >= CFG.agree_strong and mtf >= 58:
        out.append(("STRONG_LONG", conf))
    elif conf >= CFG.min_conf and longs >= CFG.agree_weak:
        out.append(("WEAK_LONG", conf))
    sc = 100 - conf
    if sc >= CFG.strong_conf and shorts >= CFG.agree_strong and mtf <= 42:
        out.append(("STRONG_SHORT", sc))
    elif sc >= CFG.min_conf and shorts >= CFG.agree_weak:
        out.append(("WEAK_SHORT", sc))
    for key, label in (("sweep", "LIQUIDITY_SWEEP"), ("absorb", "ABSORPTION"), ("div", "DIVERGENCE")):
        m = ms[key]
        if m.strength >= CFG.event_min and m.dir != 0:
            if m.dir > 0 and conf >= 45:
                out.append((f"{label}_LONG", m.strength))
            elif m.dir < 0 and conf <= 55:
                out.append((f"{label}_SHORT", m.strength))
    return out


class Notifier:
    def __init__(self):
        self.session = None

    async def send(self, text):
        if not (CFG.tg_token and CFG.tg_chat):
            return
        try:
            if self.session is None:
                self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
            url = f"https://api.telegram.org/bot{CFG.tg_token}/sendMessage"
            async with self.session.post(url, json={"chat_id": CFG.tg_chat, "text": text}) as r:
                if r.status != 200:
                    log("telegram hata", r.status, (await r.text())[:200])
        except Exception as e:
            log("telegram exception", repr(e))


async def emit(s, typ, sc, conf, ms, ctx, notif):
    now = time.time()
    if now - s.cooldown.get(typ, 0) < CFG.cooldown:
        return
    s.cooldown[typ] = now
    emoji = "🟢" if typ.endswith("LONG") else "🔴"
    scores = " ".join(f"{SHORT[k]}{ms[k].score:.0f}" for k in WEIGHTS)
    notes = [ms[k].note for k in ("sweep", "absorb", "div") if ms[k].strength >= CFG.event_min and ms[k].note]
    text = (f"{emoji} {typ.replace('_', ' ')} | {s.name}\n"
            f"Fiyat {fmt(s.last)}  Skor {sc:.0f}  Confluence {conf:.0f}  ATR {fmt(ctx['atr'])}\n"
            f"{scores}" + ("\n" + "\n".join(notes) if notes else ""))
    log("SIGNAL\n" + text)
    rec = {"ts": int(now), "symbol": s.name, "type": typ, "score": round(sc, 1), "confluence": round(conf, 1),
           "price": s.last, "atr": ctx["atr"], "scores": {k: round(ms[k].score, 1) for k in WEIGHTS},
           "notes": {k: ms[k].note for k in WEIGHTS if ms[k].note}}
    try:
        with open(CFG.signals_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        log("dosya yazma hatasi", repr(e))
    await notif.send(text)


async def analysis_loop(s, notif):
    while True:
        await asyncio.sleep(CFG.interval)
        try:
            now = time.time()
            now_ms = int(now * 1000)
            if (not s.book_ok or now - s.book_ts > 15 or s.last is None
                    or now_ms - s.last_trade_ts > 60_000):
                continue
            b, a = s.top(1)
            if not b or not a or b[0][0] >= a[0][0]:
                continue  # crossed/bozuk book
            ms, conf, ctx = analyze(s, now, now_ms)
            warm = (now - s.start) >= CFG.warmup_min * 60 and len(s.bars[60]) >= 20
            if now - s.last_status >= CFG.status_sec:
                s.last_status = now
                log(f"{s.name} px={fmt(s.last)} conf={conf:.1f} warm={warm} " +
                    " ".join(f"{SHORT[k]}{ms[k].score:.0f}" for k in WEIGHTS))
            if not warm:
                continue
            for typ, sc in build_signals(ms, conf):
                await emit(s, typ, sc, conf, ms, ctx, notif)
        except Exception:
            log("analysis hata", s.name, traceback.format_exc())


# ----------------------------------------------------------------- websocket
def handle(raw, syms):
    msg = json.loads(raw)
    if "event" in msg:
        if msg["event"] == "error":
            log("WS error:", msg)
        return
    arg, data = msg.get("arg"), msg.get("data")
    if not arg or not data:
        return
    s = syms.get(arg.get("instId"))
    if s is None:
        return
    ch = arg.get("channel")
    if ch == "books":
        d = data[0]
        s.on_book(msg.get("action", "update"), d.get("bids", []), d.get("asks", []))
    elif ch == "trade":
        for t in sorted(data, key=lambda x: int(x["ts"])):
            s.on_trade(int(t["ts"]), float(t["price"]), float(t["size"]),
                       t["side"] == "buy", t.get("tradeId"))


async def ping_loop(ws):
    while True:
        await asyncio.sleep(25)
        await ws.send("ping")


async def ws_loop(syms):
    backoff = 1
    while True:
        try:
            async with websockets.connect(WS_URL, ping_interval=None, max_size=None, open_timeout=15) as ws:
                args = []
                for n in syms:
                    args.append({"instType": "USDT-FUTURES", "channel": "books", "instId": n})
                    args.append({"instType": "USDT-FUTURES", "channel": "trade", "instId": n})
                for i in range(0, len(args), 20):
                    await ws.send(json.dumps({"op": "subscribe", "args": args[i:i + 20]}))
                    await asyncio.sleep(0.2)
                log("WS baglandi:", ",".join(syms))
                started, backoff = time.time(), 1
                pinger = asyncio.create_task(ping_loop(ws))
                try:
                    while True:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=30)
                        except asyncio.TimeoutError:
                            raise ConnectionError("30sn veri yok")
                        if raw == "pong":
                            continue
                        handle(raw, syms)
                        if time.time() - started > CFG.reconnect_sec:
                            log("planli yeniden baglanma (taze book snapshot)")
                            break
                finally:
                    pinger.cancel()
        except Exception as e:
            log("WS hata:", repr(e), f"-> {backoff}s sonra tekrar")
            for s in syms.values():
                s.book_ok = False
            await asyncio.sleep(backoff)
            backoff = min(30, backoff * 2)


async def main():
    syms = {n: Sym(n) for n in CFG.symbols}
    notif = Notifier()
    log(f"Bot basladi | semboller={CFG.symbols} min_conf={CFG.min_conf} strong={CFG.strong_conf} "
        f"warmup={CFG.warmup_min}dk telegram={'on' if CFG.tg_token else 'off'}")
    await notif.send(f"✅ Orderflow bot basladi: {', '.join(CFG.symbols)}")
    tasks = [ws_loop(syms)] + [analysis_loop(s, notif) for s in syms.values()]
    try:
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=CFG.run_seconds or None)
    except asyncio.TimeoutError:
        log("Sure doldu, temiz cikis (sonraki workflow devralir)")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
