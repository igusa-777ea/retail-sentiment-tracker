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


def fetch_h1_close(pair, hour_utc):
    url = ("https://datafeed.dukascopy.com/datafeed/{}/{:04d}/{:02d}/{:02d}/"
           "{:02d}h_ticks.bi5").format(
               pair, hour_utc.year, hour_utc.month - 1, hour_utc.day,
               hour_utc.hour)
    
    body = None
    for attempt in range(3):
        try:
            status, body = http_get(url, timeout=60)
            break
        except urllib.error.HTTPError as e:
            # HTTP 404 and HTTP 503 indicate no ticks during that hour, so return None immediately
            if e.code in (404, 503):
                return None
            if attempt < 2:
                time.sleep(1)
            else:
                raise RuntimeError(f"HTTPError {e.code} after retries") from e
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            if attempt < 2:
                time.sleep(1)
            else:
                raise RuntimeError(f"Network error {type(e).__name__} after retries") from e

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
    latest = now_utc.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    max_back = 96

    probe_close = None
    offset = 0
    try:
        while offset <= max_back:
            probe_close = fetch_h1_close("USDJPY", latest - timedelta(hours=offset))
            if probe_close is not None:
                break
            offset += 1
    except RuntimeError as e:
        log(f"price: probe failed due to RuntimeError: {e}")
        return {}

    if probe_close is None:
        log("price: no USDJPY ticks found within 96h; all prices missing")
        return {}

    prices = {"USDJPY": probe_close}
    for pair in PAIRS:
        if pair == "USDJPY":
            continue
        close = None
        try:
            for extra in range(0, 7):
                close = fetch_h1_close(pair, latest - timedelta(hours=offset + extra))
                if close is not None:
                    log(f"price {pair}: {close} (hour offset {extra}h)")
                    break
            if close is not None:
                prices[pair] = close
        except RuntimeError as e:
            log(f"price {pair}: fetch failed due to RuntimeError: {e}")
            continue

    log(f"price: {len(prices)}/{len(PAIRS)} pairs "
        f"(hour {(latest - timedelta(hours=offset)).isoformat()} UTC, "
        f"walk-back {offset}h)")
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


def main():
    now_utc = datetime.now(timezone.utc)
    timestamp_jst = now_utc.astimezone(JST).isoformat(timespec="seconds")

    myfxbook = fetch_myfxbook()
    dukascopy = fetch_dukascopy_sentiment()
    prices = fetch_prices(now_utc)

    os.makedirs(os.path.dirname(CSV_PATH), exist_ok=True)
    write_header = not os.path.exists(CSV_PATH) or os.path.getsize(CSV_PATH) == 0
    with open(CSV_PATH, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(CSV_HEADER)
        for pair in PAIRS:
            writer.writerow([
                timestamp_jst,
                pair,
                fmt_pct(myfxbook.get(pair)),
                fmt_pct(dukascopy.get(pair)),
                fmt_price(pair, prices.get(pair)),
            ])

    print(f"{timestamp_jst} appended {len(PAIRS)} rows "
          f"(myfxbook {len(myfxbook)}, dukascopy {len(dukascopy)}, "
          f"price {len(prices)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
