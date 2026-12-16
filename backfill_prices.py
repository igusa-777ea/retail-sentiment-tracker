import os
import csv
import urllib.request
import urllib.error
import json
import datetime

CSV_PATH = 'data/sentiment.csv'
PAIRS = ['USDJPY', 'EURJPY', 'GBPJPY', 'AUDJPY', 'EURUSD', 'GBPUSD', 'AUDUSD', 'EURAUD', 'GBPAUD', 'XAUUSD']
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

def http_get(url):
    req = urllib.request.Request(
        url,
        headers={'User-Agent': UA}
    )
    try:
        with urllib.request.urlopen(req) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        return 0, str(e).encode('utf-8')

def parse_jst_to_utc_bar_start(timestamp_str):
    dt_part = timestamp_str[:19]
    tz_part = timestamp_str[19:]
    dt = datetime.datetime.strptime(dt_part, "%Y-%m-%dT%H:%M:%S")
    if tz_part.startswith('+'):
        hours = int(tz_part[1:3])
        minutes = int(tz_part[4:6])
        dt = dt - datetime.timedelta(hours=hours, minutes=minutes)
    elif tz_part.startswith('-'):
        hours = int(tz_part[1:3])
        minutes = int(tz_part[4:6])
        dt = dt + datetime.timedelta(hours=hours, minutes=minutes)
    dt_truncated = dt.replace(minute=0, second=0, microsecond=0)
    bar_start_utc = dt_truncated - datetime.timedelta(hours=1)
    return bar_start_utc

def format_price(pair, price):
    if pair.endswith('JPY') or pair == 'XAUUSD':
        return f"{price:.3f}"
    else:
        return f"{price:.5f}"

def main():
    if not os.path.exists(CSV_PATH):
        print(f"Error: {CSV_PATH} not found.")
        return
    rows = []
    with open(CSV_PATH, mode='r', encoding='utf-8', newline='') as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        for row in reader:
            rows.append(row)
    missing_by_pair = {pair: [] for pair in PAIRS}
    for i, row in enumerate(rows):
        pair = row.get('pair')
        price_close = row.get('price_close', '').strip()
        if pair in PAIRS and not price_close:
            missing_by_pair[pair].append(i)
    total_missing = sum(len(indices) for indices in missing_by_pair.values())
    if total_missing == 0:
        print("No missing price_close cells found. Exiting.")
        return
    modified = False
    for pair, indices in missing_by_pair.items():
        if not indices:
            continue
        filled_count = 0
        unfilled_count = 0
        if pair != 'XAUUSD':
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{pair}=X?interval=60m&range=60d"
            status, body = http_get(url)
            close_dict = {}
            if status == 200:
                try:
                    data = json.loads(body.decode('utf-8'))
                    result = data.get('chart', {}).get('result', [])
                    if result:
                        timestamps = result[0].get('timestamp', [])
                        indicators = result[0].get('indicators', {}).get('quote', [{}])[0]
                        closes = indicators.get('close', [])
                        for ts, val in zip(timestamps, closes):
                            if ts is not None and val is not None:
                                close_dict[int(ts)] = float(val)
                except Exception as e:
                    print(f"Error parsing data for {pair}: {e}")
            for idx in indices:
                row = rows[idx]
                try:
                    target_dt = parse_jst_to_utc_bar_start(row['timestamp_jst'])
                    target_ts = int(target_dt.replace(tzinfo=datetime.timezone.utc).timestamp())
                    if target_ts in close_dict:
                        val = close_dict[target_ts]
                        rows[idx]['price_close'] = format_price(pair, val)
                        filled_count += 1
                        modified = True
                    else:
                        unfilled_count += 1
                except Exception:
                    unfilled_count += 1
        else:
            api_key = os.environ.get('TWELVEDATA_API_KEY')
            if not api_key:
                print("TWELVEDATA_API_KEY environment variable is not set. Skipping XAUUSD backfill.")
                unfilled_count = len(indices)
            else:
                url = f"https://api.twelvedata.com/time_series?symbol=XAU/USD&interval=1h&outputsize=5000&timezone=UTC&apikey={api_key}"
                status, body = http_get(url)
                close_dict = {}
                if status == 200:
                    try:
                        data = json.loads(body.decode('utf-8'))
                        values = data.get('values', [])
                        for item in values:
                            dt_str = item.get('datetime')
                            close_val = item.get('close')
                            if dt_str and close_val is not None:
                                close_dict[dt_str] = float(close_val)
                    except Exception as e:
                        print(f"Error parsing data for {pair}: {e}")
                for idx in indices:
                    row = rows[idx]
                    try:
                        target_dt = parse_jst_to_utc_bar_start(row['timestamp_jst'])
                        target_dt_str = target_dt.strftime("%Y-%m-%d %H:%M:%S")
                        if target_dt_str in close_dict:
                            val = close_dict[target_dt_str]
                            rows[idx]['price_close'] = format_price(pair, val)
                            filled_count += 1
                            modified = True
                        else:
                            unfilled_count += 1
                    except Exception:
                        unfilled_count += 1
        print(f"{pair}: Filled {filled_count} cell(s), Unfilled {unfilled_count} cell(s)")
    if modified:
        with open(CSV_PATH, mode='w', encoding='utf-8', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        print("CSV updated successfully.")
    else:
        print("No changes were made to the CSV.")

if __name__ == '__main__':
    main()
