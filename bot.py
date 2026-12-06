"""
King's Strategy — Multi-Pair Crypto Bot (Gate.io spot, 4H)
Multi-position + heartbeat w/ chart + diagnostics + optional execution
Alert-only signals when max_positions reached (not tracked as positions)
"""

import json, os, time, hmac, hashlib, requests
from decimal import Decimal, ROUND_DOWN
from datetime import datetime, timezone

# ================= CONFIG =================
PAIRS = ["DOGE_USDT", "ETH_USDT", "SOL_USDT", "XRP_USDT", "BNB_USDT", "ADA_USDT", "TRX_USDT", "GRAM_USDT"]
DEFAULT_PAIR = "DOGE_USDT"

TF = "4h"
TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"]
STATE_FILE = "state.json"
CONFIG_FILE = "config.json"

GATE_API_KEY = os.environ.get("GATE_API_KEY", "")
GATE_API_SECRET = os.environ.get("GATE_API_SECRET", "")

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

AUTO_EXECUTE_LAYERS = False
CANCEL_IF_PAST_PCT = 0.005
COOLDOWN_SECONDS = 4 * 3600          # failed-order cooldown (exec only)

REST = "https://api.gateio.ws/api/v4"

# ================= CONFIG / STATE =================
def load_config():
    default = {"trading_enabled": False, "max_positions": 1}
    if not os.path.exists(CONFIG_FILE):
        return default
    with open(CONFIG_FILE) as f:
        cfg = json.load(f)
    default.update(cfg)
    return default

def load_state():
    if not os.path.exists(STATE_FILE):
        return {"positions": [], "last_heartbeat": 0,
                "cooldowns": {}, "alert_history": {}}
    with open(STATE_FILE) as f:
        state = json.load(f)
    state.setdefault("positions", [])
    state.setdefault("last_heartbeat", 0)
    state.setdefault("cooldowns", {})
    state.setdefault("alert_history", {})
    old = state.pop("position", None)
    if old is not None:
        old.setdefault("pair", DEFAULT_PAIR)
        state["positions"].append(old)
        print(f"Migrated legacy position for {old['pair']}")
    return state

def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)

# ================= TELEGRAM =================
def tg(msg):
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": msg, "parse_mode": "Markdown"},
            timeout=10,
        )
    except Exception as e:
        print(f"telegram error: {e}")

def tg_photo(caption, photo_path):
    try:
        with open(photo_path, "rb") as f:
            requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto",
                data={"chat_id": TG_CHAT_ID, "caption": caption, "parse_mode": "Markdown"},
                files={"photo": f}, timeout=30,
            )
    except Exception as e:
        print(f"telegram photo error: {e} — text fallback")
        tg(caption)

def ts_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

# ================= CHARTS =================
def build_chart(candles, title, lines, out_path="/tmp/chart.png"):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import mplfinance as mpf
    import pandas as pd

    df = pd.DataFrame(candles[-80:])
    df["t"] = pd.to_datetime(df["t"], unit="s", utc=True)
    df = df.set_index("t")
    df = df.rename(columns={"o": "Open", "h": "High", "l": "Low", "c": "Close"})

    fig, axes = mpf.plot(df, type="candle", style="yahoo",
                         title=title, returnfig=True, figsize=(12, 6))
    ax = axes[0]
    for price, color, label, ls in lines:
        if price is None:
            continue
        ax.axhline(price, color=color, linestyle=ls, linewidth=1.2, label=label)
    ax.legend(loc="upper left", fontsize=9)
    fig.savefig(out_path, dpi=100, bbox_inches="tight")
    plt.close(fig)
    return out_path

# ================= GATE.IO SIGNING =================
def gen_sign(method, url_path, query_string, body_string, timestamp):
    body_hash = hashlib.sha512(body_string.encode()).hexdigest()
    sign_str = f"{method}\n{url_path}\n{query_string}\n{body_hash}\n{timestamp}"
    return hmac.new(GATE_API_SECRET.encode(), sign_str.encode(), hashlib.sha512).hexdigest()

def gate_private_request(method, path, query="", body=None):
    body_str = json.dumps(body, separators=(",", ":")) if body is not None else ""
    ts = str(int(time.time()))
    sign = gen_sign(method, path, query, body_str, ts)
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "KEY": GATE_API_KEY,
        "SIGN": sign,
        "Timestamp": ts,
    }
    url = f"https://api.gateio.ws{path}"
    if query:
        url += f"?{query}"
    return requests.request(method, url, headers=headers, data=body_str, timeout=20)

def get_spot_balance(currency="USDT"):
    q = f"currency={currency}"
    try:
        r = gate_private_request("GET", "/api/v4/spot/accounts", query=q)
    except Exception as e:
        return None, f"balance fetch network error: {e}"
    if r.status_code != 200:
        return None, f"balance fetch HTTP {r.status_code}: {r.text[:200]}"
    try:
        data = r.json()
    except Exception:
        return None, "balance fetch returned non-JSON"
    for item in data:
        if item.get("currency") == currency:
            return float(item.get("available", 0)), None
    return 0.0, None

def get_pair_meta(pair):
    try:
        r = requests.get(f"{REST}/spot/currency_pairs/{pair}", timeout=15)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        print(f"meta fetch error {pair}: {e}")
    return None

def place_limit_order(pair, side, price, size_usd):
    meta = get_pair_meta(pair)
    if meta is None:
        return None, "could not fetch pair metadata"
    min_quote = float(meta.get("min_quote_amount") or 0)
    min_base = float(meta.get("min_base_amount") or 0)
    amount_prec = int(meta.get("amount_precision", 8))
    price_prec = int(meta.get("precision", 8))
    if size_usd < min_quote:
        return None, (f"size ${size_usd:.2f} below Gate.io API minimum "
                      f"${min_quote:.2f} (min_quote_amount)")
    amount = (Decimal(str(size_usd)) / Decimal(str(price))).quantize(
        Decimal(10) ** -amount_prec, rounding=ROUND_DOWN)
    price_d = Decimal(str(price)).quantize(
        Decimal(10) ** -price_prec, rounding=ROUND_DOWN)
    if amount <= 0:
        return None, f"computed amount {amount} is zero after precision rounding"
    if Decimal(str(min_base)) > 0 and amount < Decimal(str(min_base)):
        return None, f"amount {amount} below min_base_amount {min_base}"
    body = {
        "currency_pair": pair,
        "type": "limit",
        "side": side,
        "price": str(price_d),
        "amount": str(amount),
        "time_in_force": "gtc",
        "text": "t-kingbot",
    }
    try:
        r = gate_private_request("POST", "/api/v4/spot/orders", body=body)
    except Exception as e:
        return None, f"network error: {e}"
    if r.status_code not in (200, 201):
        return None, f"HTTP {r.status_code}: {r.text[:300]}"
    data = r.json()
    return data.get("id"), None

def get_order(pair, order_id):
    q = f"currency_pair={pair}"
    try:
        r = gate_private_request("GET", f"/api/v4/spot/orders/{order_id}", query=q)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        print(f"get_order error: {e}")
    return None

def cancel_order(pair, order_id):
    q = f"currency_pair={pair}"
    try:
        r = gate_private_request("DELETE", f"/api/v4/spot/orders/{order_id}", query=q)
        return r.status_code in (200, 204)
    except Exception as e:
        print(f"cancel_order error: {e}")
        return False

# ================= DATA / MATH (UNCHANGED) =================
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

    if n == 1 and price <= pos["l1_price"] * (1 - L2_DROP):
        size = TOTAL_SIZE_USD * LAYER_SIZES[1]
        pos["entries"].append({"layer": 2, "price": price,
                               "size_usd": size, "ts": time.time()})
        pos["avg_price"] = weighted_avg(pos["entries"])
        tp = pos["avg_price"] * (1 + TP_PCT)
        tg(f"🔵 *L2 ADD* — `{pair}`\nPrice: `{price:.6f}`\nSize: `${size:.0f}` (30%)\n"
           f"New Avg: `{pos['avg_price']:.6f}`\nTP: `{tp:.6f}` (+8%)\nTime: {ts_now()}")
        return "updated"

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

    tp = pos["avg_price"] * (1 + TP_PCT)
    if price >= tp:
        pnl = (tp - pos["avg_price"]) / pos["avg_price"] * 100
        tg(f"✅ *TAKE PROFIT* — `{pair}`\nPrice: `{price:.6f}`\n"
           f"Avg: `{pos['avg_price']:.6f}`\nGross: *+{pnl:.2f}%*\n"
           f"Layers: {n}/3\nTime: {ts_now()}")
        return "closed"

    if "l3_price" in pos:
        sl = pos["l3_price"] * (1 - SL_PCT)
        if price <= sl:
            pnl = (price - pos["avg_price"]) / pos["avg_price"] * 100
            tg(f"🛑 *STOP LOSS* — `{pair}`\nPrice: `{price:.6f}`\n"
               f"Avg: `{pos['avg_price']:.6f}`\nNet: *{pnl:.2f}%*\nTime: {ts_now()}")
            return "closed"

    return "open"

# ================= RECONCILE PENDING ORDERS =================
def reconcile_order(pos, current_price):
    oid = pos.get("order_id")
    pair = pos["pair"]
    if not oid:
        return "filled"
    o = get_order(pair, oid)
    if o is None:
        return "error"
    status = o.get("status")
    if status == "closed":
        pos["filled"] = True
        pos.pop("order_id", None)
        pos.pop("order_status", None)
        return "filled"
    if status == "cancelled":
        return "cancelled"
    if status == "open":
        if pos["dir"] == "buy":
            if current_price > pos["l1_price"] * (1 + CANCEL_IF_PAST_PCT):
                if cancel_order(pair, oid):
                    return "cancelled"
        return "pending"
    return "pending"

# ================= NEW ENTRY SCAN =================
def scan_for_entry(pair, candles):
    if len(candles) < SMA_LEN + SNR_LOOKBACK:
        print(f"  {pair}: not enough candles ({len(candles)})")
        return None
    sma50 = compute_sma(candles, SMA_LEN)
    if sma50 is None:
        print(f"  {pair}: SMA50 not computable")
        return None

    latest = candles[-1]
    supports = detect_supports(candles[-SNR_LOOKBACK:])

    if latest["c"] <= sma50:
        print(f"  {pair}: below SMA50 (downtrend)")
        return None

    if not supports:
        print(f"  {pair}: no support zones found")
        return None

    touched_any = False
    for sup in supports:
        if sup >= latest["c"]:
            continue
        touched = (latest["l"] <= sup * (1 + TOUCH_TOL_UP)
                   and latest["l"] >= sup * (1 - TOUCH_TOL_DOWN)
                   and latest["c"] >= sup)
        if touched:
            touched_any = True
            size = TOTAL_SIZE_USD * LAYER_SIZES[0]
            return {
                "pair": pair,
                "l1_price": latest["c"],
                "support": sup,
                "entries": [{"layer": 1, "price": latest["c"],
                             "size_usd": size, "ts": time.time()}],
                "avg_price": latest["c"],
                "dir": "buy",
                "filled": False,
            }

    if not touched_any:
        print(f"  {pair}: no support zone touched")
    return None

# ================= MAIN =================
def main():
    cfg = load_config()
    trading_enabled = bool(cfg.get("trading_enabled", False))
    max_positions = int(cfg.get("max_positions", 1))

    if trading_enabled and (not GATE_API_KEY or not GATE_API_SECRET):
        print("trading_enabled=true but GATE_API_KEY/SECRET missing — falling back to alerts")
        trading_enabled = False

    print(f"[{ts_now()}] Multi-pair scan | trading_enabled={trading_enabled} | max_positions={max_positions}")
    state = load_state()
    print(f"Open positions: {[p['pair'] for p in state['positions']]}")

    # --- DETAILED DAILY HEARTBEAT (with chart if positions exist) ---
    last_hb = state.get("last_heartbeat", 0)
    now = time.time()
    if now - last_hb > 86400:
        pos_lines = []
        chart_jobs = []
        if not state["positions"]:
            pos_lines.append("No open trades.")
        else:
            for p in state["positions"]:
                pair = p["pair"]
                avg_price = p["avg_price"]
                layers = len(p["entries"])
                try:
                    current_candles = fetch_candles(pair, limit=100)
                    current_price = current_candles[-1]["c"] if current_candles else avg_price
                    pnl = ((current_price - avg_price) / avg_price) * 100
                    pos_lines.append(
                        f"• {pair}: {layers}/3 Layers | Avg: {avg_price:.4f} | "
                        f"Now: {current_price:.4f} | PnL: {pnl:+.2f}%")
                    chart_jobs.append((pair, current_candles, pnl, layers))
                except:
                    pos_lines.append(f"• {pair}: {layers}/3 Layers | Avg: {avg_price:.4f} (Fetch failed)")

        status_report = "\n".join(pos_lines)
        heartbeat_text = (f"💓 *Crypto Bot Heartbeat*\n"
                          f"Status: Scanning {len(PAIRS)} pairs.\n"
                          f"*Open Trades:*\n{status_report}\n"
                          f"Time: {ts_now()}")

        def _make_chart(pair, candles):
            pos = next((p for p in state["positions"] if p["pair"] == pair), None)
            if pos is None:
                return None
            tp_line = pos["avg_price"] * (1 + TP_PCT)
            return build_chart(
                candles,
                title=f"{pair} — Heartbeat ({TF})",
                lines=[
                    (pos["avg_price"], "blue", f"Avg {pos['avg_price']:.4f}", "--"),
                    (tp_line, "green", f"TP {tp_line:.4f}", "--"),
                ],
            )

        if not chart_jobs:
            tg(heartbeat_text)
        elif len(chart_jobs) == 1:
            pair, candles, pnl, layers = chart_jobs[0]
            try:
                chart_path = _make_chart(pair, candles)
                tg_photo(heartbeat_text, chart_path)
            except Exception as e:
                print(f"heartbeat chart failed: {e}")
                tg(heartbeat_text)
        else:
            tg(heartbeat_text)
            for pair, candles, pnl, layers in chart_jobs:
                try:
                    chart_path = _make_chart(pair, candles)
                    if chart_path is None:
                        continue
                    tg_photo(f"📊 `{pair}` — PnL {pnl:+.2f}% | {layers}/3 layers", chart_path)
                except Exception as e:
                    print(f"heartbeat chart failed for {pair}: {e}")

        state["last_heartbeat"] = now
        save_state(state)
    # -----------------------

    # --- 1. Manage / reconcile open positions ---
    still_open = []
    closed_this_run = set()
    for pos in state["positions"]:
        pair = pos["pair"]
        print(f"  Managing {pair}...")
        try:
            candles = fetch_candles(pair)
        except Exception as e:
            print(f"  {pair}: fetch failed ({e}) — keeping position")
            still_open.append(pos)
            continue
        if not candles:
            still_open.append(pos)
            continue

        current_price = candles[-1]["c"]

        if trading_enabled and pos.get("order_id"):
            rec = reconcile_order(pos, current_price)
            if rec == "cancelled":
                tg(f"🚫 *Order Cancelled* — `{pair}`\n"
                   f"Limit order did not fill and was cancelled.\nTime: {ts_now()}")
                closed_this_run.add(pair)
                continue
            if rec == "pending":
                print(f"  {pair}: order still pending")
                still_open.append(pos)
                continue
            if rec == "error":
                print(f"  {pair}: order status fetch failed — keeping")
                still_open.append(pos)
                continue

        if not pos.get("filled", True):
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
    slots = max_positions - len(state["positions"])

    print(f"  Available slots: {slots}/{max_positions}")

    for pair in PAIRS:
        print(f"  Scanning {pair}...")
        if pair in open_pairs:
            print(f"  {pair}: skipped (already open / just closed)")
            continue

        execute_this = trading_enabled and slots > 0
        alert_only_due_to_max = trading_enabled and slots <= 0

        # Execution cooldown: only when actually trying to place an order
        if execute_this:
            cd = state["cooldowns"].get(pair, 0)
            if time.time() - cd < COOLDOWN_SECONDS:
                print(f"  {pair}: cooldown active (order cooldown)")
                continue

        try:
            candles = fetch_candles(pair)
        except Exception as e:
            print(f"  {pair}: fetch failed ({e})")
            continue
        if not candles:
            continue

        # Alert-only dedup: one alert per pair per 4H candle
        if alert_only_due_to_max:
            if state["alert_history"].get(pair, 0) == candles[-1]["t"]:
                print(f"  {pair}: already alerted this candle — skipping")
                continue

        new_pos = scan_for_entry(pair, candles)
        if new_pos is None:
            continue

        l2_trigger = new_pos["l1_price"] * (1 - L2_DROP)
        tp_price = new_pos["l1_price"] * (1 + TP_PCT)
        order_size = TOTAL_SIZE_USD / max_positions

        exec_line = ""

        if execute_this:
            available, bal_err = get_spot_balance("USDT")
            if bal_err:
                print(f"  {pair}: balance check failed — {bal_err}")
                tg(f"❌ *Balance Check Failed* — `{pair}`\n{bal_err}\nTime: {ts_now()}")
                state["cooldowns"][pair] = time.time()
                save_state(state)
                continue

            if available < order_size:
                msg = (f"Insufficient USDT balance: "
                       f"${available:.2f} available, ${order_size:.2f} needed")
                print(f"  {pair}: {msg}")
                tg(f"❌ *Order Failed* — `{pair}`\n{msg}\nTime: {ts_now()}")
                state["cooldowns"][pair] = time.time()
                save_state(state)
                continue

            print(f"  {pair}: balance OK (${available:.2f} >= ${order_size:.2f}), placing order")
            oid, err = place_limit_order(pair, "buy", new_pos["l1_price"], order_size)
            if err:
                print(f"  {pair}: order failed — {err}")
                tg(f"❌ *Order Failed* — `{pair}`\n{err}\nTime: {ts_now()}")
                state["cooldowns"][pair] = time.time()
                save_state(state)
                continue
            new_pos["order_id"] = oid
            new_pos["order_status"] = "open"
            exec_line = f"\n✅ *Order Executed on Gate.io* (id `{oid}`)"
            print(f"  {pair}: order placed id={oid}")
            state["positions"].append(new_pos)
            slots -= 1

        elif alert_only_due_to_max:
            exec_line = f"\n⚠️ *Alert Only: Max positions reached* ({max_positions}/{max_positions})"
            state["alert_history"][pair] = candles[-1]["t"]
            print(f"  {pair}: max positions reached — alert only (not tracked)")
            # NOTE: intentionally NOT added to state["positions"]

        else:
            # trading_enabled=False — original alert-only behavior (tracked)
            new_pos["filled"] = True
            state["positions"].append(new_pos)

        caption = (f"🟢 *L1 ENTRY* — `{pair}`\n"
                   f"Support: `{new_pos['support']:.6f}`\n"
                   f"Entry: `{new_pos['l1_price']:.6f}`\n"
                   f"Size: `${order_size:.2f}`\n"
                   f"Next: L2 @ `{l2_trigger:.6f}` (-2%)\n"
                   f"TP: `{tp_price:.6f}` (+8%)\n"
                   f"Time: {ts_now()}{exec_line}")

        try:
            chart_path = build_chart(
                candles,
                title=f"{pair} — L1 Entry ({TF})",
                lines=[
                    (new_pos["support"], "orange", f"Support {new_pos['support']:.4f}", ":"),
                    (new_pos["l1_price"], "blue", f"Entry {new_pos['l1_price']:.4f}", "--"),
                    (tp_price, "green", f"TP {tp_price:.4f}", "--"),
                ],
            )
            tg_photo(caption, chart_path)
        except Exception as e:
            print(f"chart failed for {pair}: {e}")
            tg(caption)

    save_state(state)
    print(f"Saved. Open positions now: {[p['pair'] for p in state['positions']]}")

if __name__ == "__main__":
    main()
