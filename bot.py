"""
DOGE/USDT SNR + Trend Filter + Martingale — GitHub Actions REST Version
State is persisted by committing state.json back to the repository.
"""

import json, os, time, requests
from datetime import datetime, timezone

# ================= CONFIG =================
PAIR = "DOGE_USDT"
TF = "4h"
TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"]
STATE_FILE = "state.json"

TOTAL_SIZE_USD = 1000.0
LAYER_SIZES = [0.10, 0.30, 0.60]
L2_DROP = 0.02
L3_DROP = 0.05
TP_PCT = 0.08
SL_PCT = 0.03

SMA_LEN = 50
SNR_LOOKBACK = 100
SNR_SWING_WIN = 3
SNR_CLUSTER_TOL = 0.005
SNR_MIN_TOUCHES = 2
TOUCH_TOL_UP = 0.005
TOUCH_TOL_DOWN = 0.015

REST = "https://api.gateio.ws/api/v4"

# ================= HELPERS =================
def tg(msg: str):
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": msg, "parse_mode": "Markdown"},
            timeout=10,
        )
    except Exception as e:
        print(f"telegram error: {e}")

def ts_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    return {"position": None}

def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)

def fetch_candles(limit=250):
    url = f"{REST}/spot/candlesticks"
    params = {"currency_pair": PAIR, "interval": TF, "limit": limit}
    resp = requests.get(url, params=params, timeout=20)
    resp.raise_for_status()
    rows = resp.json()
    candles = []
    for r in rows:
        if len(r) >= 8 and r[7] is False:
            continue  # skip forming candle
        candles.append({
            "t": int(r[0]), "v": float(r[1]), "c": float(r[2]),
            "h": float(r[3]), "l": float(r[4]), "o": float(r[5]),
        })
    return candles

def compute_sma(candles, n):
    if len(candles) < n:
        return None
    return sum(c["c"] for c in candles[-n:]) / n

def detect_supports(candles):
    lows = [c["l"] for c in candles]
    w = SNR_SWING_WIN
    swings = []
    for i in range(w, len(lows) - w):
        if lows[i] == min(lows[i-w:i+w+1]):
            swings.append(lows[i])
    swings.sort()
    clusters = []
    for s in swings:
        if clusters and (s - clusters[-1][-1]) / clusters[-1][-1] <= SNR_CLUSTER_TOL:
            clusters[-1].append(s)
        else:
            clusters.append([s])
    return [sum(c)/len(c) for c in clusters if len(c) >= SNR_MIN_TOUCHES]

def weighted_avg(entries):
    total = sum(e["size_usd"] for e in entries)
    return sum(e["price"] * e["size_usd"] for e in entries) / total

# ================= CORE LOGIC =================
def check_l1_entry(latest_candle, sma50, supports, state):
    if state["position"] is not None or sma50 is None:
        return False
    if latest_candle["c"] <= sma50:
        return False
    for sup in supports:
        if sup >= latest_candle["c"]:
            continue
        touched = (latest_candle["l"] <= sup * (1 + TOUCH_TOL_UP)
                   and latest_candle["l"] >= sup * (1 - TOUCH_TOL_DOWN)
                   and latest_candle["c"] >= sup)
        if touched:
            size = TOTAL_SIZE_USD * LAYER_SIZES[0]
            state["position"] = {
                "l1_price": latest_candle["c"],
                "support": sup,
                "entries": [{"layer": 1, "price": latest_candle["c"],
                             "size_usd": size, "ts": time.time()}],
                "avg_price": latest_candle["c"],
            }
            l2_trigger = latest_candle["c"] * (1 - L2_DROP)
            tg(f"🟢 *L1 ENTRY* — `{PAIR}`\n"
               f"Support: `{sup:.6f}`\n"
               f"Entry: `{latest_candle['c']:.6f}`\n"
               f"Size: `${size:.0f}` (10%)\n"
               f"Next: L2 @ `{l2_trigger:.6f}` (-2%)\n"
               f"TP: `{latest_candle['c']*1.08:.6f}` (+8%)\n"
               f"Time: {ts_now()}")
            return True
    return False

def check_layer_updates(latest_candle, state):
    pos = state["position"]
    if pos is None:
        return False
    n = len(pos["entries"])
    price = latest_candle["c"]

    # L2
    if n == 1 and price <= pos["l1_price"] * (1 - L2_DROP):
        size = TOTAL_SIZE_USD * LAYER_SIZES[1]
        pos["entries"].append({"layer": 2, "price": price,
                               "size_usd": size, "ts": time.time()})
        pos["avg_price"] = weighted_avg(pos["entries"])
        tp = pos["avg_price"] * (1 + TP_PCT)
        tg(f"🔵 *L2 ADD* — `{PAIR}`\nPrice: `{price:.6f}`\nSize: `${size:.0f}` (30%)\n"
           f"New Avg: `{pos['avg_price']:.6f}`\nTP: `{tp:.6f}` (+8%)\nTime: {ts_now()}")
        return True

    # L3
    if n == 2 and price <= pos["l1_price"] * (1 - L3_DROP):
        size = TOTAL_SIZE_USD * LAYER_SIZES[2]
        pos["entries"].append({"layer": 3, "price": price,
                               "size_usd": size, "ts": time.time()})
        pos["avg_price"] = weighted_avg(pos["entries"])
        pos["l3_price"] = price
        tp = pos["avg_price"] * (1 + TP_PCT)
        sl = price * (1 - SL_PCT)
        tg(f"🔵 *L3 ADD* — `{PAIR}`\nPrice: `{price:.6f}`\nSize: `${size:.0f}` (60%)\n"
           f"New Avg: `{pos['avg_price']:.6f}`\nTP: `{tp:.6f}` (+8%)\n"
           f"SL armed: `{sl:.6f}` (-3% below L3)\nTime: {ts_now()}")
        return True

    # TP
    tp = pos["avg_price"] * (1 + TP_PCT)
    if price >= tp:
        pnl = (tp - pos["avg_price"]) / pos["avg_price"] * 100
        tg(f"✅ *TAKE PROFIT* — `{PAIR}`\nPrice: `{price:.6f}`\n"
           f"Avg: `{pos['avg_price']:.6f}`\nGross: *+{pnl:.2f}%*\n"
           f"Layers: {n}/3\nTime: {ts_now()}")
        state["position"] = None
        return True

    # SL (only after L3)
    if "l3_price" in pos:
        sl = pos["l3_price"] * (1 - SL_PCT)
        if price <= sl:
            pnl = (price - pos["avg_price"]) / pos["avg_price"] * 100
            tg(f"🛑 *STOP LOSS* — `{PAIR}`\nPrice: `{price:.6f}`\n"
               f"Avg: `{pos['avg_price']:.6f}`\nNet: *{pnl:.2f}%*\nTime: {ts_now()}")
            state["position"] = None
            return True

    return False

# ================= MAIN =================
def main():
    print(f"[{ts_now()}] Fetching candles...")
    candles = fetch_candles(250)
    if len(candles) < SMA_LEN:
        print("Not enough candles, exiting.")
        return

    latest = candles[-1]
    sma50 = compute_sma(candles, SMA_LEN)
    supports = detect_supports(candles[-SNR_LOOKBACK:])

    print(f"Latest close: {latest['c']:.6f} | SMA50: {sma50:.6f} | Supports: {len(supports)}")

    state = load_state()
    print(f"Loaded state: position={'Yes' if state['position'] else 'None'}")

    if state["position"] is not None:
        changed = check_layer_updates(latest, state)
    else:
        changed = check_l1_entry(latest, sma50, supports, state)

    if changed:
        save_state(state)
        print("State updated and saved to state.json")
    else:
        print("No state change.")

if __name__ == "__main__":
    main()
