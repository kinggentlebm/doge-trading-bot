import requests
import time
from datetime import datetime, timezone

PAIR = "XRP_USDT"  # Change to DOGE_USDT, SOL_USDT, etc.
REST = "https://api.gateio.ws/api/v4"
STARTING_CAPITAL = 10.0
FEE_RATE = 0.002

# Strategy Params
SMA_LEN = 50
SNR_LOOKBACK = 100
SNR_SWING_WIN = 3
SNR_CLUSTER_TOL = 0.005
SNR_MIN_TOUCHES = 2
TOUCH_TOL_UP = 0.005
TOUCH_TOL_DOWN = 0.015
SL_BUFFER_PCT = 0.001
FALLBACK_RR = 3.0
MIN_RR = 2.5
L2_DROP = 0.02
L3_DROP = 0.05
LAYER_SIZES = [0.10, 0.30, 0.60]

def fetch_gateio(pair, interval, limit=1000):
    print(f"Fetching {limit} {interval} candles...")
    out = []
    to = int(time.time())
    while len(out) < limit:
        req_limit = min(1000, limit - len(out))
        r = requests.get(f"{REST}/spot/candlesticks", params={"currency_pair": pair, "interval": interval, "limit": req_limit, "to": to}, timeout=20)
        if r.status_code != 200: break
        rows = r.json()
        if not rows: break
        batch = []
        for row in rows:
            if len(row) >= 8 and row[7] is False: continue
            batch.append({"t": int(row[0]), "c": float(row[2]), "h": float(row[3]), "l": float(row[4]), "o": float(row[5])})
        if not batch: break
        batch.sort(key=lambda x: x["t"])
        out = batch + out
        to = batch[0]["t"] - 1
        time.sleep(0.1)
    return out

def compute_sma(candles, n):
    if len(candles) < n: return None
    return sum(c["c"] for c in candles[-n:]) / n

def detect_zones(candles, side):
    key = "l" if side == "low" else "h"
    vals = [c[key] for c in candles]
    w = SNR_SWING_WIN
    swings = []
    for i in range(w, len(vals) - w):
        win = vals[i-w:i+w+1]
        if side == "low" and vals[i] == min(win): swings.append(vals[i])
        elif side == "high" and vals[i] == max(win): swings.append(vals[i])
    if not swings: return []
    swings.sort()
    clusters = []
    for s in swings:
        if clusters and abs(s - clusters[-1][-1]) / clusters[-1][-1] <= SNR_CLUSTER_TOL: clusters[-1].append(s)
        else: clusters.append([s])
    return [sum(c)/len(c) for c in clusters if len(c) >= SNR_MIN_TOUCHES]

def is_bullish_confirm(c, prev, zone):
    if not (c["l"] <= zone * (1 + TOUCH_TOL_UP) and c["l"] >= zone * (1 - TOUCH_TOL_DOWN)): return False
    if c["c"] <= c["o"]: return False
    body = abs(c["c"] - c["o"])
    lower_wick = min(c["o"], c["c"]) - c["l"]
    return (lower_wick >= body * 0.5 or (prev is not None and c["c"] > prev["h"] and c["o"] <= prev["c"]))

def run_backtest():
    candles_4h = fetch_gateio(PAIR, "4h", 500)
    candles_1h = fetch_gateio(PAIR, "1h", 1500)
    candles_5m = fetch_gateio(PAIR, "5m", 4000)

    if not candles_4h or not candles_1h or not candles_5m:
        print("Data fetch failed.")
        return

    print(f"\nData Loaded: {len(candles_4h)}x4H | {len(candles_1h)}x1H | {len(candles_5m)}x5m")
    print(f"Period: {datetime.fromtimestamp(candles_1h[0]['t'], tz=timezone.utc).strftime('%Y-%m-%d')} to {datetime.fromtimestamp(candles_1h[-1]['t'], tz=timezone.utc).strftime('%Y-%m-%d')}\n")

    # Align 5m data to 1H blocks
    # We iterate through 5m candles and check the corresponding 1H/4H state
    
    capital = STARTING_CAPITAL
    in_trade = False
    direction = "buy"
    entries = []
    sl = 0
    tp = 0
    
    trades = []

    # Pre-process 4H SMA
    for i in range(len(candles_4h)):
        candles_4h[i]["sma50"] = compute_sma(candles_4h[:i+1], SMA_LEN)

    for i in range(SNR_LOOKBACK, len(candles_1h)):
        current_1h = candles_1h[i]
        ts_1h = current_1h["t"]
        
        # Find the 4H candle that closed before this 1H candle
        prev_4h = None
        for c4 in candles_4h:
            if c4["t"] + 14400 <= ts_1h:
                prev_4h = c4
            else: break
        
        if prev_4h is None or prev_4h["sma50"] is None: continue
        
        # Check if we are in a trade
        if in_trade:
            # Look at all 5m candles within this 1H block
            block_5m = [c for c in candles_5m if c["t"] >= ts_1h and c["t"] < ts_1h + 3600]
            for c5 in block_5m:
                # Check SL/TP first
                if direction == "buy":
                    if c5["l"] <= sl:
                        loss = sum(e["usd"] for e in entries) - sum((e["usd"] / e["price"]) * sl for e in entries)
                        fee = sum(e["usd"] for e in entries) * FEE_RATE * 2
                        capital -= (loss + fee)
                        trades.append({"out": "SL", "pnl": -loss})
                        in_trade = False; break
                    if c5["h"] >= tp:
                        profit = sum((e["usd"] / e["price"]) * tp for e in entries) - sum(e["usd"] for e in entries)
                        fee = sum(e["usd"] for e in entries) * FEE_RATE * 2
                        capital += (profit - fee)
                        trades.append({"out": "TP", "pnl": profit})
                        in_trade = False; break
                
                # Check L2/L3
                if direction == "buy":
                    if len(entries) == 1 and c5["l"] <= entries[0]["price"] * (1 - L2_DROP):
                        size = (STARTING_CAPITAL) * LAYER_SIZES[1] # Simplified, assuming standard size for backtest
                        entries.append({"price": c5["c"], "usd": size})
                    elif len(entries) == 2 and c5["l"] <= entries[0]["price"] * (1 - L3_DROP):
                        size = (STARTING_CAPITAL) * LAYER_SIZES[2]
                        entries.append({"price": c5["c"], "usd": size})
            
            if in_trade: continue # Skip entry logic if we are still in trade
        
        # Entry Logic
        if prev_4h["c"] > prev_4h["sma50"]: # 4H Uptrend
            h1_window = candles_1h[i - SNR_LOOKBACK:i]
            supports = detect_zones(h1_window, "low")
            resistances = detect_zones(h1_window, "high")
            
            if supports:
                # Check this 1H block's 5m candles for trigger
                block_5m = [c for c in candles_5m if c["t"] >= ts_1h and c["t"] < ts_1h + 3600]
                for j, c5 in enumerate(block_5m):
                    prev_5m = block_5m[j-1] if j > 0 else None
                    
                    touched_sup = None
                    for sup in supports:
                        if c5["l"] <= sup * (1 + TOUCH_TOL_UP) and c5["l"] >= sup * (1 - TOUCH_TOL_DOWN):
                            touched_sup = sup; break
                    
                    if touched_sup and is_bullish_confirm(c5, prev_5m, touched_sup):
                        entry_price = c5["c"]
                        calc_sl = touched_sup * (1 - SL_BUFFER_PCT)
                        if calc_sl >= entry_price: continue
                        
                        above = [r for r in resistances if r > entry_price]
                        calc_tp = min(above) if above else entry_price + (entry_price - calc_sl) * FALLBACK_RR
                        rr = (calc_tp - entry_price) / (entry_price - calc_sl)
                        
                        if rr >= MIN_RR:
                            in_trade = True
                            direction = "buy"
                            sl = calc_sl
                            tp = calc_tp
                            entries = [{"price": entry_price, "usd": STARTING_CAPITAL * LAYER_SIZES[0]}]
                            break # Stop checking this 1H block
    
    wins = len([t for t in trades if t["out"] == "TP"])
    losses = len([t for t in trades if t["out"] == "SL"])
    
    print(f"=== BACKTEST RESULTS ({PAIR}) ===")
    print(f"Total Trades: {len(trades)}")
    print(f"Wins: {wins} | Losses: {losses}")
    if len(trades) > 0:
        print(f"Win Rate: {(wins/len(trades))*100:.2f}%")
    print(f"Final Balance: ${capital:.2f}")
    print(f"Net Profit: {((capital - STARTING_CAPITAL) / STARTING_CAPITAL) * 100:.2f}%")

if __name__ == "__main__":
    run_backtest()
