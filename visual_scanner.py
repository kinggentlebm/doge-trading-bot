import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import mplfinance as mpf
import pandas as pd
from datetime import datetime, timezone
import os
import traceback

# ================= CONFIG =================
PAIR = "XRP_USDT"  # Change to DOGE_USDT, SOL_USDT, etc. for other coins
TF = "4h"
SMA_LEN = 50
SNR_LOOKBACK = 100
SNR_SWING_WIN = 3
SNR_CLUSTER_TOL = 0.005
SNR_MIN_TOUCHES = 2
REST = "https://api.gateio.ws/api/v4"

TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"]

def tg_photo(caption, photo_path):
    try:
        with open(photo_path, "rb") as f:
            requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto",
                data={"chat_id": TG_CHAT_ID, "caption": caption, "parse_mode": "Markdown"},
                files={"photo": f}, timeout=30,
            )
    except Exception as e:
        print(f"telegram photo error: {e}")

def fetch_candles(pair, limit=250):
    print(f"Fetching live {TF} data for {pair}...")
    r = requests.get(f"{REST}/spot/candlesticks",
                     params={"currency_pair": pair, "interval": TF, "limit": limit},
                     timeout=20)
    r.raise_for_status()
    rows = r.json()
    out = []
    for row in rows:
        if len(row) >= 8 and row[7] is False:
            continue
        out.append({"t": int(row[0]), "c": float(row[2]), "h": float(row[3]),
                    "l": float(row[4]), "o": float(row[5])})
    return out

def compute_sma(candles, n):
    if len(candles) < n: return None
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

# ================= RUN SCANNER =================
try:
    candles = fetch_candles(PAIR)
    if not candles:
        print("No data found.")
        exit()

    sma50 = compute_sma(candles, SMA_LEN)
    supports = detect_supports(candles[-SNR_LOOKBACK:])
    latest_price = candles[-1]["c"]

    trend_str = "UPTREND 📈" if latest_price > sma50 else "DOWNTREND 📉"

    # Build the chart
    df = pd.DataFrame(candles[-80:])
    df["t"] = pd.to_datetime(df["t"], unit="s", utc=True)
    df = df.set_index("t")
    df = df.rename(columns={"o": "Open", "h": "High", "l": "Low", "c": "Close"})

    all_closes = [c["c"] for c in candles]
    sma_series = pd.Series(all_closes).rolling(window=SMA_LEN).mean()
    df["SMA50"] = sma_series[-80:].values

    fig, axes = mpf.plot(df, type="candle", style="yahoo",
                         title=f"{PAIR} — 4H Visual Setup",
                         mav=(50,), returnfig=True, figsize=(12, 6))
    ax = axes[0]

    for i, sup in enumerate(supports):
        ax.axhline(sup, color="orange", linestyle=":", linewidth=1.5, label=f"Support {sup:.4f}" if i == 0 else "")

    ax.legend(loc="upper left", fontsize=9)

    # Save to temp path
    save_path = "/tmp/visual_chart.png"
    fig.savefig(save_path, dpi=100, bbox_inches="tight")
    plt.close(fig)

    caption = (f"📊 *Visual Scan: {PAIR}*\n"
               f"Latest Price: `{latest_price:.6f}`\n"
               f"50 SMA: `{sma50:.6f}`\n"
               f"Trend: *{trend_str}*\n"
               f"Support Zones Found: `{len(supports)}`\n"
               f"Time: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}")
    
    tg_photo(caption, save_path)
    print("Chart generated and sent to Telegram successfully!")

except Exception as e:
    print("\n❌ CRASHED! Here is the error:")
    traceback.print_exc()
