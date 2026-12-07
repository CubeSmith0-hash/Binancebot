import asyncio
import json
import logging
import math
import os
import time
from collections import defaultdict, deque
import requests
import websockets

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler()],
)

# ---------------------------------------------------------------------------
# KONFİGÜRASYON VE EŞİK DEĞERLERİ
# ---------------------------------------------------------------------------
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "YOUR_TELEGRAM_CHAT_ID")

# Taranacak Bitget USDT-M Sembolleri
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT"]

# Parametreler
LARGE_TRADE_THRESHOLD_USD = 50000.0  # Balina işlemi eşiği ($)
WALL_THRESHOLD_RATIO = 3.5           # Ortalama hacme göre Wall çarpanı
MIN_CONFLUENCE_SCORE = 70            # Sinyal tetikleme eşiği (0 - 100)
WS_URL = "wss://ws.bitget.com/v2/ws/public"

# ---------------------------------------------------------------------------
# ORDERFLOW METRIC ENGINE
# ---------------------------------------------------------------------------
class OrderflowEngine:
    def __init__(self, symbol):
        self.symbol = symbol

        # Orderbook State
        self.bids = {}  # price -> size
        self.asks = {}  # price -> size

        # Trades & CVD State
        self.trades_history = deque(maxlen=5000)
        self.cvd_session = 0.0

        # Price Trackers for Divergence / Sweeps
        self.price_history = deque(maxlen=3600)
        self.cvd_history = deque(maxlen=3600)

        # Footprint / Volume Profile (Price Level -> {'buy': float, 'sell': float})
        self.volume_profile = defaultdict(lambda: {"buy": 0.0, "sell": 0.0})

    def update_orderbook(self, bids_data, asks_data):
        for price, size in bids_data:
            p, s = float(price), float(size)
            if s == 0:
                self.bids.pop(p, None)
            else:
                self.bids[p] = s

        for price, size in asks_data:
            p, s = float(price), float(size)
            if s == 0:
                self.asks.pop(p, None)
            else:
                self.asks[p] = s

    def process_trade(self, price, size, side, timestamp):
        p, s = float(price), float(size)
        trade_usd = p * s
        delta = s if side == "buy" else -s

        self.cvd_session += delta
        now = time.time()

        self.trades_history.append({
            "price": p,
            "size": s,
            "usd": trade_usd,
            "side": side,
            "delta": delta,
            "time": now,
        })

        self.price_history.append((now, p))
        self.cvd_history.append((now, self.cvd_session))

        if side == "buy":
            self.volume_profile[p]["buy"] += s
        else:
            self.volume_profile[p]["sell"] += s

    def compute_obi(self):
        sorted_bids = sorted(self.bids.items(), key=lambda x: x[0], reverse=True)
        sorted_asks = sorted(self.asks.items(), key=lambda x: x[0])

        if not sorted_bids or not sorted_asks:
            return {"obi_5": 0, "obi_10": 0, "obi_20": 0, "weighted_obi": 0}

        def calc_ratio(top_n):
            b_vol = sum(size for _, size in sorted_bids[:top_n])
            a_vol = sum(size for _, size in sorted_asks[:top_n])
            total = b_vol + a_vol
            return (b_vol - a_vol) / total if total > 0 else 0

        w_bid, w_ask = 0.0, 0.0
        for i, ((_, b_s), (_, a_s)) in enumerate(zip(sorted_bids[:20], sorted_asks[:20])):
            weight = 1.0 / math.sqrt(i + 1)
            w_bid += b_s * weight
            w_ask += a_s * weight

        w_total = w_bid + w_ask
        weighted_obi = (w_bid - w_ask) / w_total if w_total > 0 else 0

        return {
            "obi_5": calc_ratio(5),
            "obi_10": calc_ratio(10),
            "obi_20": calc_ratio(20),
            "weighted_obi": weighted_obi,
        }

    def compute_aggressor_and_whales(self):
        now = time.time()
        recent_trades = [t for t in self.trades_history if now - t["time"] <= 300]

        if not recent_trades:
            return {"buy_sell_ratio": 1.0, "whales": []}

        buy_vol = sum(t["size"] for t in recent_trades if t["side"] == "buy")
        sell_vol = sum(t["size"] for t in recent_trades if t["side"] == "sell")

        ratio = buy_vol / sell_vol if sell_vol > 0 else (buy_vol if buy_vol > 0 else 1.0)
        whales = [t for t in recent_trades if t["usd"] >= LARGE_TRADE_THRESHOLD_USD]

        return {"buy_sell_ratio": ratio, "whales": whales}

    def compute_profile_hvn_lvn(self):
        if not self.volume_profile:
            return {"hvn": None, "lvn": None}

        totals = {p: v["buy"] + v["sell"] for p, v in self.volume_profile.items()}
        sorted_levels = sorted(totals.items(), key=lambda x: x[1], reverse=True)

        hvn = sorted_levels[0][0] if sorted_levels else None
        lvn = sorted_levels[-1][0] if sorted_levels else None

        return {"hvn": hvn, "lvn": lvn}

    def detect_absorption_and_sweeps(self):
        now = time.time()
        recent_1m = [t for t in self.trades_history if now - t["time"] <= 60]
        if len(recent_1m) < 10:
            return {"absorption": None, "sweep": None}

        prices = [t["price"] for t in recent_1m]
        max_p, min_p = max(prices), min(prices)

        buy_vol = sum(t["size"] for t in recent_1m if t["side"] == "buy")
        sell_vol = sum(t["size"] for t in recent_1m if t["side"] == "sell")

        absorption = None
        if prices[-1] >= max_p and sell_vol > buy_vol * 1.8:
            absorption = "Sell Absorption (Bearish Reversal Risk)"
        elif prices[-1] <= min_p and buy_vol > sell_vol * 1.8:
            absorption = "Buy Absorption (Bullish Reversal Risk)"

        sweep = None
        if len(self.price_history) > 30:
            p_30s_ago = self.price_history[-30][1]
            p_now = prices[-1]
            price_change = (p_now - p_30s_ago) / p_30s_ago

            if price_change > 0.004 and sell_vol > buy_vol * 1.5:
                sweep = "Liquidity Sweep High (Bearish Stop Hunt)"
            elif price_change < -0.004 and buy_vol > sell_vol * 1.5:
                sweep = "Liquidity Sweep Low (Bullish Stop Hunt)"

        return {"absorption": absorption, "sweep": sweep}

    def detect_orderbook_walls(self):
        if not self.bids or not self.asks:
            return {"bid_wall": None, "ask_wall": None}

        avg_bid_size = sum(self.bids.values()) / max(len(self.bids), 1)
        avg_ask_size = sum(self.asks.values()) / max(len(self.asks), 1)

        bid_wall = [(p, s) for p, s in self.bids.items() if s > avg_bid_size * WALL_THRESHOLD_RATIO]
        ask_wall = [(p, s) for p, s in self.asks.items() if s > avg_ask_size * WALL_THRESHOLD_RATIO]

        return {"bid_wall": bid_wall, "ask_wall": ask_wall}

    def detect_cvd_divergence(self):
        if len(self.price_history) < 300 or len(self.cvd_history) < 300:
            return None

        recent_p = [p for _, p in list(self.price_history)[-300:]]
        recent_cvd = [c for _, c in list(self.cvd_history)[-300:]]

        if recent_p[-1] > max(recent_p[:-30]) and recent_cvd[-1] < max(recent_cvd[:-30]):
            return "Bearish CVD Divergence"

        if recent_p[-1] < min(recent_p[:-30]) and recent_cvd[-1] > min(recent_cvd[:-30]):
            return "Bullish CVD Divergence"

        return None

# ---------------------------------------------------------------------------
# SCORING & SIGNAL GENERATOR ENGINE
# ---------------------------------------------------------------------------
def calculate_confluence_score(engine: OrderflowEngine):
    obi = engine.compute_obi()
    aggressor = engine.compute_aggressor_and_whales()
    abs_sweep = engine.detect_absorption_and_sweeps()
    divergence = engine.detect_cvd_divergence()

    score = 50
    signals = []

    w_obi = obi["weighted_obi"]
    score += w_obi * 20

    ratio = aggressor["buy_sell_ratio"]
    if ratio > 1.5:
        score += min(15, (ratio - 1) * 10)
    elif ratio < 0.66:
        score -= min(15, (1 / ratio - 1) * 10)

    if abs_sweep["absorption"] == "Buy Absorption (Bullish Reversal Risk)":
        score += 15
        signals.append("Buy Absorption")
    elif abs_sweep["absorption"] == "Sell Absorption (Bearish Reversal Risk)":
        score -= 15
        signals.append("Sell Absorption")

    if abs_sweep["sweep"] == "Liquidity Sweep Low (Bullish Stop Hunt)":
        score += 15
        signals.append("Sweep Low (Bullish)")
    elif abs_sweep["sweep"] == "Liquidity Sweep High (Bearish Stop Hunt)":
        score -= 15
        signals.append("Sweep High (Bearish)")

    if divergence == "Bullish CVD Divergence":
        score += 15
        signals.append("Bullish Divergence")
    elif divergence == "Bearish CVD Divergence":
        score -= 15
        signals.append("Bearish Divergence")

    score = max(0, min(100, score))

    signal_type = "NEUTRAL"
    if score >= 80:
        signal_type = "Strong Long"
    elif score >= 68:
        signal_type = "Weak Long / Absorption Long"
    elif score <= 20:
        signal_type = "Strong Short"
    elif score <= 32:
        signal_type = "Weak Short / Absorption Short"

    return round(score, 2), signal_type, signals

# ---------------------------------------------------------------------------
# TELEGRAM BILDİRİM BOTU
# ---------------------------------------------------------------------------
def send_telegram_message(message):
    if TELEGRAM_BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        logging.info(f"[TELEGRAM SIMULATION]\n{message}")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "Markdown"}
    try:
        requests.post(url, json=payload, timeout=5)
    except Exception as e:
        logging.error(f"Telegram mesaj hatasi: {e}")

# ---------------------------------------------------------------------------
# BITGET WEBSOCKET STREAM HANDLER
# ---------------------------------------------------------------------------
async def run_orderflow_bot():
    engines = {sym: OrderflowEngine(sym) for sym in SYMBOLS}
    last_signal_time = {sym: 0 for sym in SYMBOLS}

    async for ws in websockets.connect(WS_URL):
        try:
            logging.info("Bitget WebSocket bağlantısı kuruldu.")

            args = []
            for sym in SYMBOLS:
                args.append({"instType": "USDT-FUTURES", "channel": "books15", "instId": sym})
                args.append({"instType": "USDT-FUTURES", "channel": "trade", "instId": sym})

            await ws.send(json.dumps({"op": "subscribe", "args": args}))

            async for message in ws:
                data = json.loads(message)

                if "arg" not in data or "data" not in data:
                    continue

                inst_id = data["arg"]["instId"]
                channel = data["arg"]["channel"]
                engine = engines.get(inst_id)

                if not engine:
                    continue

                if channel == "books15":
                    for book in data["data"]:
                        engine.update_orderbook(book.get("bids", []), book.get("asks", []))

                elif channel == "trade":
                    for trade in data["data"]:
                        engine.process_trade(
                            trade["price"],
                            trade["size"],
                            trade["side"],
                            trade.get("ts", time.time() * 1000),
                        )

                score, signal_type, drivers = calculate_confluence_score(engine)
                now = time.time()

                if signal_type != "NEUTRAL" and (now - last_signal_time[inst_id] > 30):
                    last_signal_time[inst_id] = now
                    obi = engine.compute_obi()
                    msg = (
                        f"🚨 *BITGET ORDERFLOW SİNYALİ* 🚨\n\n"
                        f"📌 *Sembol:* `{inst_id}`\n"
                        f"🎯 *Sinyal Türü:* `{signal_type}`\n"
                        f"📊 *Confluence Skoru:* `{score}/100`\n"
                        f"⚖️ *Weighted OBI:* `{round(obi['weighted_obi'], 3)}`\n"
                        f"🌊 *CVD Session:* `{round(engine.cvd_session, 2)}`\n"
                        f"🔍 *Tetikleyiciler:* `{', '.join(drivers) if drivers else 'Metrik Akışı'}`"
                    )
                    send_telegram_message(msg)

        except websockets.ConnectionClosed:
            logging.warning("WebSocket bağlantısı koptu. Tekrar bağlanılıyor...")
            await asyncio.sleep(2)
        except Exception as e:
            logging.error(f"Beklenmeyen hata: {e}")
            await asyncio.sleep(5)

if __name__ == "__main__":
    asyncio.run(run_orderflow_bot())
