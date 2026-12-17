#!/usr/bin/env python3
"""One-off OHLC backfill: Yahoo 60m/60d for 9 pairs, Twelve Data 5000 for gold.
Writes data/ohlc.csv (bar_start_jst,pair,open,high,low,close), completed bars only.
"""
import csv, datetime, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collector as c

now_utc = datetime.datetime.now(datetime.timezone.utc)
target_ts = int((now_utc.replace(minute=0, second=0, microsecond=0)
                 - datetime.timedelta(hours=1)).timestamp())
rows = {}
if os.path.exists(c.OHLC_PATH):
    with open(c.OHLC_PATH, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            rows[(row["bar_start_jst"], row["pair"])] = row

def add(ts, pair, o, h, l, cl):
    if ts > target_ts or None in (o, h, l, cl):
        return
    bar = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).astimezone(c.JST)
    key = (bar.isoformat(timespec="seconds"), pair)
    rows[key] = {"bar_start_jst": key[0], "pair": pair,
                 "open": c.fmt_price(pair, o), "high": c.fmt_price(pair, h),
                 "low": c.fmt_price(pair, l), "close": c.fmt_price(pair, cl)}

for pair in [p for p in c.PAIRS if p != "XAUUSD"]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{pair}=X?interval=60m&range=60d"
    status, body = c.http_get(url)
    assert status == 200, (pair, status)
    result = json.loads(body)["chart"]["result"][0]
    q = result["indicators"]["quote"][0]
    n0 = len(rows)
    for i, ts in enumerate(result["timestamp"]):
        add(ts, pair, q["open"][i], q["high"][i], q["low"][i], q["close"][i])
    print(pair, "added", len(rows) - n0)

api_key = os.environ["TWELVEDATA_API_KEY"]
url = ("https://api.twelvedata.com/time_series?symbol=XAU/USD&interval=1h"
       f"&outputsize=5000&timezone=UTC&apikey={api_key}")
status, body = c.http_get(url)
assert status == 200, status
data = json.loads(body)
assert data.get("status") != "error", data.get("message")
n0 = len(rows)
for val in data["values"]:
    t = datetime.datetime.strptime(val["datetime"], "%Y-%m-%d %H:%M:%S")
    ts = int(t.replace(tzinfo=datetime.timezone.utc).timestamp())
    add(ts, "XAUUSD", float(val["open"]), float(val["high"]),
        float(val["low"]), float(val["close"]))
print("XAUUSD added", len(rows) - n0)

os.makedirs(os.path.dirname(c.OHLC_PATH), exist_ok=True)
with open(c.OHLC_PATH, "w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=c.OHLC_HEADER)
    w.writeheader()
    for key in sorted(rows):
        w.writerow(rows[key])
print("total", len(rows))
