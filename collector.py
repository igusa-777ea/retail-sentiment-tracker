#!/usr/bin/env python3
"""Retail sentiment collector.

One run fetches, for 9 FX pairs and Gold (XAUUSD):
  - Myfxbook Community Outlook long %   (official API, credentials from env vars)
  - Dukascopy SWFX Sentiment Index long % (widget API, no account)
  - Latest completed H1 close (bid) from Dukascopy tick data (.bi5)

and appends one row per pair to data/sentiment.csv.
Missing values are written as empty fields; nothing is interpolated.
Standard library only.

Sources / endpoints (verified 2026-12-12):
  Myfxbook : official API: GET /api/login.json then /api/get-community-outlook.json
             Credentials come from MYFXBOOK_EMAIL / MYFXBOOK_PASSWORD env vars.
             If either is unset, Myfxbook is skipped (empty fields).
             Session ids and credentials are never logged.
  Dukascopy sentiment:
             Widget shell https://freeserv.dukascopy.com/2.0/?path=
             realtime_sentiment_index/index&liquidity=consumers&type=swfx
             embeds an API URI of the form
             https://freeserv.dukascopy.com/2.0/api/?group=quotes
               &method=realtimeSentimentIndex&enabled=true&key=<key>
             The key is read from the shell page at runtime (it may
             rotate); liquidity=consumers&type=swfx must be appended.
             Response: JSON list of {"title": "USD/JPY", "long": "26.84",
             "short": "73.16", ...} covering all 10 instruments with the
             long/short breakdown (no net-value conversion needed).
             A Referer header is required (403 without it).
  Dukascopy ticks:
             https://datafeed.dukascopy.com/datafeed/{SYMBOL}/{YYYY}/
             {MM}/{DD}/{HH}h_ticks.bi5   -- MM is 0-based (Dec = 11),
             HH is the UTC hour. Body is LZMA-alone compressed;
             decompressed records are 20 bytes, big-endian:
             int32 ms offset in hour, int32 ask, int32 bid,
             float32 ask volume, float32 bid volume.
             Price divisor: 1000 for JPY-quoted pairs and XAUUSD, 100000 otherwise.
"""

import csv
import json
import lzma
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

PAIRS = [
    'USDJPY', 'EURJPY', 'GBPJPY', 'AUDJPY', 'EURUSD',
    'GBPUSD', 'AUDUSD', 'EURAUD', 'GBPAUD', 'XAUUSD',
]

JST = timezone(timedelta(hours=9))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(BASE_DIR, "data", "sentiment.csv")
CSV_HEADER = ["timestamp_jst", "pair", "myfxbook_long_pct",
              "dukascopy_long_pct", "price_close"]

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def http_get(url, referer=None, timeout=30):
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- Myfxbook

def _valid_pair_pct(short_pct, long_pct):
    return (0 <= short_pct <= 100 and 0 <= long_pct <= 100
            and 97 <= short_pct + long_pct <= 103)


def parse_myfxbook_api(payload):
    if not isinstance(payload, dict):
        return {}
    symbols = payload.get("symbols", [])
    if not isinstance(symbols, list):
        return {}
    result = {}
    for sym in symbols:
        if not isinstance(sym, dict) or "name" not in sym or "longPercentage" not in sym:
            continue
        name = str(sym["name"]).replace("/", "")
        if name in PAIRS:
            try:
                long_pct = float(sym["longPercentage"])
                if 0 <= long_pct <= 100:
                    result[name] = long_pct
            except (ValueError, TypeError):
                continue
    return result


def fetch_myfxbook():
    email = os.environ.get("MYFXBOOK_EMAIL")
    password = os.environ.get("MYFXBOOK_PASSWORD")
    if not email or not password:
        log("myfxbook: Missing MYFXBOOK_EMAIL or MYFXBOOK_PASSWORD environment variables.")
        return {}
    
    # Authenticate to get session
    login_params = urllib.parse.urlencode({"email": email, "password": password})
    login_url = f"https://www.myfxbook.com/api/login.json?{login_params}"
    try:
        status, body = http_get(login_url, timeout=30)
        if status != 200:
            log(f"myfxbook login failed with status code {status}")
            return {}
        data = json.loads(body.decode("utf-8", errors="replace"))
        if not data.get("error", False) and "session" in data:
            session = data["session"]
        else:
            log(f"myfxbook login failed: {data.get('message', 'No session key in response')}")
            return {}
    except Exception as e:
        log(f"myfxbook login exception: {type(e).__name__}")
        return {}

    # Fetch sentiment data
    outlook_url = f"https://www.myfxbook.com/api/get-community-outlook.json?session={urllib.parse.quote(session)}"
    try:
        status, body = http_get(outlook_url, timeout=30)
        if status != 200:
            log(f"myfxbook fetch failed with status code {status}")
            return {}
        payload = json.loads(body.decode("utf-8", errors="replace"))
        if payload.get("error", False):
            log(f"myfxbook fetch returned error: {payload.get('message', '')}")
            return {}
        result = parse_myfxbook_api(payload)
        log(f"myfxbook: API parsed {len(result)}/{len(PAIRS)} pairs")
        return result
    except Exception as e:
        log(f"myfxbook fetch exception: {type(e).__name__}")
        return {}


# --------------------------------------------------------------- Dukascopy

DUKA_SHELL_URL = (
    "https://freeserv.dukascopy.com/2.0/?path=realtime_sentiment_index/index"
    "&liquidity=consumers&type=swfx&sort=volume&order=asc"
    "&showPairs=true&showCurrencies=false&availableInstruments=l%3A&lang=en"
)
DUKA_SHELL_REFERER = "https://www.dukascopy.com/swiss/english/marketwatch/sentiment/"
# Fallback only; the live key is read from the shell page each run.
DUKA_FALLBACK_API = (
    "https://freeserv.dukascopy.com/2.0/api/?group=quotes"
    "&method=realtimeSentimentIndex&enabled=true&key=bsq3l3p5lc8w4s0c"
)


def fetch_dukascopy_sentiment():
    api_url = DUKA_FALLBACK_API
    try:
        _, body = http_get(DUKA_SHELL_URL, referer=DUKA_SHELL_REFERER, timeout=30)
        m = re.search(r"uri:\s*'([^']*realtimeSentimentIndex[^']*)'",
                      body.decode("utf-8", errors="replace"))
        if m:
            api_url = m.group(1)
    except Exception as e:  # noqa: BLE001
        log(f"dukascopy sentiment: shell fetch failed ({e}); using fallback API URL")

    sep = "&" if "?" in api_url else "?"
    url = api_url + sep + "liquidity=consumers&type=swfx"
    try:
        status, body = http_get(url, referer=DUKA_SHELL_URL, timeout=30)
        data = json.loads(body.decode("utf-8", errors="replace"))
    except Exception as e:  # noqa: BLE001
        log(f"dukascopy sentiment: fetch failed: {e}")
        return {}
    if not isinstance(data, list):
        log(f"dukascopy sentiment: unexpected response: {str(data)[:200]}")
        return {}

    result = {}
    for item in data:
        title = str(item.get("title", "")).replace("/", "")
        if title in PAIRS:
            try:
                long_pct = float(item["long"])
                short_pct = float(item["short"])
            except (KeyError, TypeError, ValueError):
                continue
            if _valid_pair_pct(short_pct, long_pct):
                result[title] = long_pct
    log(f"dukascopy sentiment: HTTP {status}, "
        f"parsed {len(result)}/{len(PAIRS)} pairs")
    return result


# ------------------------------------------------------------------- price

def price_divisor(pair):
    if pair == "XAUUSD":
        return 1000
    return 1000 if pair.endswith("JPY") else 100000


def fetch_h1_close(pair, hour_utc, deadline=None):
    # Fetch H1 close from Dukascopy. Network errors/503 are retried up to 5 times.
    import time
    import urllib.request
    import urllib.error
    import lzma
    import struct

    if deadline is not None and time.time() > deadline:
        return None

    url = ("https://datafeed.dukascopy.com/datafeed/{}/{:04d}/{:02d}/{:02d}/"
           "{:02d}h_ticks.bi5").format(
               pair, hour_utc.year, hour_utc.month - 1, hour_utc.day,
               hour_utc.hour)

    retries = 5
    delay = 2
    body = None
    for attempt in range(retries):
        if deadline is not None and time.time() > deadline:
            return None
        try:
            status, body = http_get(url, timeout=15)
            break
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            log(f"[{pair}] HTTPError {e.code} at {hour_utc.isoformat()} (Attempt {attempt+1}/{retries})")
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            log(f"[{pair}] Network error {type(e).__name__} at {hour_utc.isoformat()} (Attempt {attempt+1}/{retries})")

        if attempt < retries - 1:
            if deadline is not None and (time.time() + delay) > deadline:
                return None
            time.sleep(delay)
            delay *= 2

    if not body:
        return None

    try:
        data = lzma.decompress(body, format=lzma.FORMAT_ALONE)
    except lzma.LZMAError:
        return None

    n = len(data) // 20
    if n == 0:
        return None

    try:
        _ms, _ask, bid, _av, _bv = struct.unpack_from(">IIIff", data, (n - 1) * 20)
        return bid / price_divisor(pair)
    except Exception:
        return None


def fetch_prices(now_utc):
    # Fetch prices for all PAIRS independently within a soft time budget of 480 seconds.
    import time
    from datetime import timedelta

    start_time = time.time()
    budget = 480.0
    deadline = start_time + budget

    latest = now_utc.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    prices = {}
    found_pairs = set()

    for offset in range(97):
        if len(found_pairs) == len(PAIRS):
            break
        if time.time() > deadline:
            log("price: time budget exceeded during fetch")
            break

        target_hour = latest - timedelta(hours=offset)
        for pair in PAIRS:
            if pair in found_pairs:
                continue
            if time.time() > deadline:
                break

            close = fetch_h1_close(pair, target_hour, deadline=deadline)
            if close is not None:
                prices[pair] = close
                found_pairs.add(pair)
                log(f"price {pair}: {close} (hour offset {offset}h)")

    log(f"price: {len(prices)}/{len(PAIRS)} pairs found")
    return prices


# --------------------------------------------------------------------- main

def fmt_pct(v):
    return "" if v is None else f"{v:.2f}"


def fmt_price(pair, value):
    if value is None:
        return ""
    if pair.endswith("JPY") or pair == "XAUUSD":
        return f"{value:.3f}"
    return f"{value:.5f}"


def _hour_key(ts_str):
    # Extracts YYYY-MM-DD HH from ISO / spaced timestamp strings
    try:
        ts_clean = ts_str.replace("T", " ").strip()
        parts = ts_clean.split()
        if len(parts) >= 2:
            date_part = parts[0]
            time_part = parts[1]
            hour_part = time_part.split(":")[0]
            return f"{date_part} {hour_part}"
    except Exception:
        pass
    return ts_str

def _apply_backfill(rows, current_key, prev_key, prices, myfxbook, dukascopy):
    # Fills missing (empty) cells in existing rows with retrieved values
    filled_count = 0
    for row in rows:
        if len(row) < 5:
            continue
        ts = row[0]
        pair = row[1]
        m_pct = row[2]
        d_pct = row[3]
        p_close = row[4]

        row_key = _hour_key(ts)
        if row_key == current_key or row_key == prev_key:
            # Fill price
            if (not p_close or p_close.strip() == "") and prices and prices.get(pair) is not None:
                row[4] = fmt_price(pair, prices.get(pair))
                filled_count += 1
            # Fill myfxbook
            if (not m_pct or m_pct.strip() == "") and myfxbook and myfxbook.get(pair) is not None:
                row[2] = fmt_pct(myfxbook.get(pair))
                filled_count += 1
            # Fill dukascopy
            if (not d_pct or d_pct.strip() == "") and dukascopy and dukascopy.get(pair) is not None:
                row[3] = fmt_pct(dukascopy.get(pair))
                filled_count += 1
    return filled_count

def main():
    import datetime
    import csv

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    now_jst = now_utc.astimezone(JST)
    timestamp_jst = now_jst.isoformat(timespec="seconds")

    current_hour_key = f"{now_jst.strftime('%Y-%m-%d')} {now_jst.strftime('%H')}"
    prev_jst = now_jst - datetime.timedelta(hours=1)
    prev_hour_key = f"{prev_jst.strftime('%Y-%m-%d')} {prev_jst.strftime('%H')}"

    # Read existing CSV
    rows = []
    header = None
    csv_exists = os.path.exists(CSV_PATH) and os.path.getsize(CSV_PATH) > 0

    if csv_exists:
        with open(CSV_PATH, "r", encoding="utf-8") as f:
            reader = csv.reader(f)
            try:
                header = next(reader)
                rows = list(reader)
            except StopIteration:
                csv_exists = False

    current_hour_rows = [row for row in rows if len(row) >= 2 and _hour_key(row[0]) == current_hour_key]
    has_current_hour = len(current_hour_rows) > 0
    
    current_missing_cell = any((len(row) < 5 or any(not cell.strip() for cell in row[2:5])) for row in current_hour_rows)
    
    prev_hour_rows = [row for row in rows if len(row) >= 2 and _hour_key(row[0]) == prev_hour_key]
    prev_missing_cell = any((len(row) < 5 or any(not cell.strip() for cell in row[2:5])) for row in prev_hour_rows)

    # C-3-c: Everything is full. No actions needed.
    if has_current_hour and len(current_hour_rows) >= 10 and not current_missing_cell and not prev_missing_cell:
        log("[main] Current hour and previous hour are complete. Exiting.")
        return 0

    # Setup data placeholders
    myfxbook = None
    dukascopy = None
    prices = None

    # Determine what needs fetching
    need_all_fetch = (not has_current_hour) or (len(current_hour_rows) < 10)
    need_backfill = has_current_hour and (current_missing_cell or prev_missing_cell)

    # Check if we should try backfilling myfxbook sentiment
    # limit rule: current hour fill (jst.minute >= 57), previous hour fill (jst.minute < 12)
    try_myfxbook_fill = False
    if need_backfill:
        current_missing_mfx = any((len(row) < 5 or not row[2].strip()) for row in current_hour_rows)
        prev_missing_mfx = any((len(row) < 5 or not row[2].strip()) for row in prev_hour_rows)
        if current_missing_mfx and now_jst.minute >= 57:
            try_myfxbook_fill = True
        if prev_missing_mfx and now_jst.minute < 12:
            try_myfxbook_fill = True

    # Execute fetches
    if need_all_fetch:
        try:
            myfxbook = fetch_myfxbook()
        except Exception as e:
            log(f"[main] fetch_myfxbook error: {e}. continuing...")
            myfxbook = {}
        dukascopy = fetch_dukascopy_sentiment()
        prices = fetch_prices(now_utc)
    else:
        # We only backfill
        prices = fetch_prices(now_utc)
        dukascopy = fetch_dukascopy_sentiment()
        if try_myfxbook_fill:
            try:
                myfxbook = fetch_myfxbook()
            except Exception as e:
                log(f"[main] fetch_myfxbook error: {e}. continuing...")
                myfxbook = {}

    if need_backfill:
        filled = _apply_backfill(rows, current_hour_key, prev_hour_key, prices, myfxbook, dukascopy)
        if filled > 0:
            log(f"[main] Backfilled {filled} cells. Saving changes.")
            with open(CSV_PATH, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                if header:
                    writer.writerow(header)
                writer.writerows(rows)
        else:
            log("[main] Backfill executed, but no cells were modified.")

    if need_all_fetch:
        os.makedirs(os.path.dirname(CSV_PATH), exist_ok=True)
        write_header = not os.path.exists(CSV_PATH) or os.path.getsize(CSV_PATH) == 0
        
        existing_pairs_for_hour = {row[1] for row in current_hour_rows}
        new_rows_count = 0
        
        with open(CSV_PATH, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            if write_header:
                writer.writerow(CSV_HEADER)
            for pair in PAIRS:
                if pair in existing_pairs_for_hour:
                    continue
                m_val = myfxbook.get(pair) if myfxbook else None
                d_val = dukascopy.get(pair) if dukascopy else None
                p_val = prices.get(pair) if prices else None
                
                writer.writerow([
                    timestamp_jst,
                    pair,
                    fmt_pct(m_val),
                    fmt_pct(d_val),
                    fmt_price(pair, p_val),
                ])
                new_rows_count += 1
        log(f"[main] Added {new_rows_count} missing records to {CSV_PATH}")
        
        # Double-check backfill for prev_hour if anything was missing
        if prev_missing_cell:
            with open(CSV_PATH, "r", encoding="utf-8") as f:
                reader = csv.reader(f)
                header = next(reader)
                rows = list(reader)
            filled = _apply_backfill(rows, current_hour_key, prev_hour_key, prices, myfxbook, dukascopy)
            if filled > 0:
                with open(CSV_PATH, "w", newline="", encoding="utf-8") as f:
                    writer = csv.writer(f)
                    writer.writerow(header)
                    writer.writerows(rows)
                log(f"[main] Finalized standard run and filled {filled} cells for {prev_hour_key}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
