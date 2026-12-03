"""
King's Strategy — Multi-Pair Crypto Bot (Gate.io spot, 4H)
Scan: DOGE, ETH, SOL, XRP, BNB, ADA, TRX, GRAM
State: list-based positions, no sniper rule
Includes Detailed Daily Heartbeat
"""

import json, os, time, requests
from datetime import datetime, timezone

# ================= CONFIG =================
PAIRS = [
    "DOGE_USDT", "ETH_USDT", "SOL_USDT", "XRP_USDT", 
    "BNB_USDT", "ADA_USDT", "TRX_USDT", "GRAM_USDT"
]
DEFAULT_PAIR = "DOGE_USDT"

TF = "4h"
TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"]
STATE_FILE = "state.json"

TOTAL_SIZE_USD = 10.0  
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
def tg(msg):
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
    if not os.path.exists(STATE_FILE):
        return {"positions": [], "last_heartbeat": 0}
    with open(STATE_FILE) as f:
        state = json.load(f)
    state.setdefault("positions", [])
    state.setdefault("last_heartbeat", 0)
    old = state.pop("position", None)
    if old is not None:
        old.setdefault("pair", DEFAULT_PAIR)
        state["positions"].append(old)
        print(f"Migrated legacy position for {old['pair']}")
    return state

def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)

def fetch_candles(pair, limit=250):
    r = requests.get(f"{REST}/spot/candlesticks",
                     params={"currency_pair": pair, "interval": TF, "limit": limit},
                     timeout=20)
    r.raise_for_status()
    rows = r.json()
    out = []
    for row in rows:
        if len(row) >= 8 and row[7] is False:
            continue
        out.append({"t": int(row[0]), "v": float(row[1]),
                    "c": float(row[2]), "h": float(row[3]),
                    "l": float(row[4]), "o": float(row[5])})
    return out

# ================= ZONES / SMA =================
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

# ================= MANAGE ONE POSITION =================
def update_position(pos, latest):
    n = len(pos["entries"])
    price = latest["c"]
    pair = pos["pair"]

    # L2
    if n == 1 and price <= pos["l1_price"] * (1 - L2_DROP):
        size = TOTAL_SIZE_USD * LAYER_SIZES[1]
        pos["entries"].append({"layer": 2, "price": price,
                               "size_usd": size, "ts": time.time()})
        pos["avg_price"] = weighted_avg(pos["entries"])
        tp = pos["avg_price"] * (1 + TP_PCT)
        tg(f"🔵 *L2 ADD* — `{pair}`\nPrice: `{price:.6f}`\nSize: `${size:.0f}` (30%)\n"
           f"New Avg: `{pos['avg_price']:.6f}`\nTP: `{tp:.6f}` (+8%)\nTime: {ts_now()}")
        return "updated"

    # L3
    if n == 2 and price <= pos["l1_price"] * (1 - L3_DROP):
        size = TOTAL_SIZE_USD * LAYER_SIZES[2]
        pos["entries"].append({"layer": 3, "price": price,
                               "size_usd": size, "ts": time.time()})
        pos["avg_price"] = weighted_avg(pos["entries"])
        pos["l3_price"] = price
        tp = pos["avg_price"] * (1 + TP_PCT)
        sl = price * (1 - SL_PCT)
        tg(f"🔵 *L3 ADD* — `{pair}`\nPrice: `{price:.6f}`\nSize: `${size:.0f}` (60%)\n"
           f"New Avg: `{pos['avg_price']:.6f}`\nTP: `{tp:.6f}` (+8%)\n"
           f"SL armed: `{sl:.6f}` (-3% below L3)\nTime: {ts_now()}")
        return "updated"

    # TP
    tp = pos["avg_price"] * (1 + TP_PCT)
    if price >= tp:
        pnl = (tp - pos["avg_price"]) / pos["avg_price"] * 100
        tg(f"✅ *TAKE PROFIT* — `{pair}`\nPrice: `{price:.6f}`\n"
           f"Avg: `{pos['avg_price']:.6f}`\nGross: *+{pnl:.2f}%*\n"
           f"Layers: {n}/3\nTime: {ts_now()}")
        return "closed"

    # SL
    if "l3_price" in pos:
        sl = pos["l3_price"] * (1 - SL_PCT)
        if price <= sl:
            pnl = (price - pos["avg_price"]) / pos["avg_price"] * 100
            tg(f"🛑 *STOP LOSS* — `{pair}`\nPrice: `{price:.6f}`\n"
               f"Avg: `{pos['avg_price']:.6f}`\nNet: *{pnl:.2f}%*\nTime: {ts_now()}")
            return "closed"

    return "open"

# ================= NEW ENTRY SCAN =================
def scan_for_entry(pair, candles):
    if len(candles) < SMA_LEN + SNR_LOOKBACK:
        return None
    sma50 = compute_sma(candles, SMA_LEN)
    if sma50 is None:
        return None

    latest = candles[-1]
    supports = detect_supports(candles[-SNR_LOOKBACK:])

    if latest["c"] <= sma50:
        return None

    for sup in supports:
        if sup >= latest["c"]:
            continue
        touched = (latest["l"] <= sup * (1 + TOUCH_TOL_UP)
                   and latest["l"] >= sup * (1 - TOUCH_TOL_DOWN)
                   and latest["c"] >= sup)
        if touched:
            size = TOTAL_SIZE_USD * LAYER_SIZES[0]
            return {
                "pair": pair,
                "l1_price": latest["c"],
                "support": sup,
                "entries": [{"layer": 1, "price": latest["c"],
                             "size_usd": size, "ts": time.time()}],
                "avg_price": latest["c"],
            }
    return None

# ================= MAIN =================
def main():
    print(f"[{ts_now()}] Multi-pair scan")
    state = load_state()
    print(f"Open positions: {[p['pair'] for p in state['positions']]}")

    # --- DETAILED DAILY HEARTBEAT ---
    last_hb = state.get("last_heartbeat", 0)
    now = time.time()
    if now - last_hb > 86400: 
        pos_lines = []
        if not state["positions"]:
            pos_lines.append("No open trades.")
        else:
            for p in state["positions"]:
                pair = p["pair"]
                avg_price = p["avg_price"]
                layers = len(p["entries"])
                try:
                    current_candles = fetch_candles(pair, limit=1)
                    current_price = current_candles[-1]["c"] if current_candles else avg_price
                    pnl = ((current_price - avg_price) / avg_price) * 100
                    pos_lines.append(f"• {pair}: {layers}/3 Layers | Avg: {avg_price:.4f} | Now: {current_price:.4f} | PnL: {pnl:+.2f}%")
                except:
                    pos_lines.append(f"• {pair}: {layers}/3 Layers | Avg: {avg_price:.4f} (Fetch failed)")

        status_report = "\n".join(pos_lines)
        tg(f"💓 *Crypto Bot Heartbeat*\n"
           f"Status: Scanning {len(PAIRS)} pairs.\n"
           f"*Open Trades:*\n{status_report}\n"
           f"Time: {ts_now()}")
        state["last_heartbeat"] = now
        save_state(state)
    # -----------------------

    # --- 1. Manage open positions ---
    still_open = []
    closed_this_run = set()
    for pos in state["positions"]:
        pair = pos["pair"]
        try:
            candles = fetch_candles(pair)
        except Exception as e:
            print(f"  {pair}: fetch failed ({e}) — keeping position")
            still_open.append(pos)
            continue
        if not candles:
            still_open.append(pos)
            continue
        status = update_position(pos, candles[-1])
        if status == "closed":
            closed_this_run.add(pair)
        else:
            still_open.append(pos)
    state["positions"] = still_open

    # --- 2. Scan for new entries ---
    open_pairs = {p["pair"] for p in state["positions"]} | closed_this_run
    for pair in PAIRS:
        if pair in open_pairs:
            print(f"  {pair}: skipped (already open / just closed)")
            continue
        
        print(f"  Scanning {pair}...")
        
        try:
            candles = fetch_candles(pair)
        except Exception as e:
            print(f"  {pair}: fetch failed ({e})")
            continue
        new_pos = scan_for_entry(pair, candles)
        if new_pos is None:
            continue
        state["positions"].append(new_pos)
        l2_trigger = new_pos["l1_price"] * (1 - L2_DROP)
        tg(f"🟢 *L1 ENTRY* — `{pair}`\n"
           f"Support: `{new_pos['support']:.6f}`\n"
           f"Entry: `{new_pos['l1_price']:.6f}`\n"
           f"Size: `${TOTAL_SIZE_USD * LAYER_SIZES[0]:.0f}` (10%)\n"
           f"Next: L2 @ `{l2_trigger:.6f}` (-2%)\n"
           f"TP: `{new_pos['l1_price'] * 1.08:.6f}` (+8%)\n"
           f"Time: {ts_now()}")

    save_state(state)
    print(f"Saved. Open positions now: {[p['pair'] for p in state['positions']]}")

if __name__ == "__main__":
    main()
