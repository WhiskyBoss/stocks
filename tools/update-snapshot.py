#!/usr/bin/env python3
"""Fetch TWSE MIS quotes for every stock in index.html's STOCK_DB plus the
TAIEX/OTC indices, and write a trimmed same-origin snapshot to data.json.

The page uses data.json only as a fallback when every live fetch path
(direct MIS + CORS proxies) fails, and labels it with its quote date.
Run by .github/workflows/update-snapshot.yml; also runnable locally.
If MIS is unreachable (e.g. blocks the runner IP), falls back to the
TWSE/TPEx OpenAPI daily files so the snapshot still has real closes.
"""
import json
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEEP = ["c", "n", "ex", "z", "y", "o", "h", "l", "u", "w",
        "a", "b", "f", "g", "tv", "v", "d", "t", "m"]
UA = {"User-Agent": "Mozilla/5.0 (WhiskyBoss stocks snapshot updater)"}


def get_json(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def stock_db():
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    m = re.search(r"const STOCK_DB = \{(.*?)\n\};", html, re.S)
    pairs = re.findall(r"'([0-9A-Za-z]+)':\{[^}]*e:'(tse|otc)'", m.group(1))
    return pairs  # [(code, exchange), ...]


def fetch_mis(pairs):
    items, indices = {}, {}
    targets = [f"{ex}_{code}.tw" for code, ex in pairs] + ["tse_t00.tw", "otc_o00.tw"]
    for i in range(0, len(targets), 50):
        batch = targets[i:i + 50]
        url = ("https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch="
               + "|".join(batch) + "&json=1&delay=0")
        for attempt in range(3):
            try:
                data = get_json(url)
                for it in data.get("msgArray") or []:
                    trimmed = {k: it[k] for k in KEEP if k in it}
                    if it.get("c") in ("t00", "o00"):
                        indices[it["c"]] = trimmed
                    elif it.get("c"):
                        items[it["c"]] = trimmed
                break
            except Exception as e:
                print(f"MIS batch {i // 50} attempt {attempt + 1} failed: {e}", file=sys.stderr)
                time.sleep(2 * (attempt + 1))
        time.sleep(0.3)
    return items, indices


def roc_date(d):
    d = str(d)
    return f"{int(d[:3]) + 1911}-{d[3:5]}-{d[5:7]}"


def fetch_openapi(pairs):
    """Daily-close fallback: TWSE STOCK_DAY_ALL + TPEx mainboard quotes."""
    items = {}
    wanted = {code for code, _ in pairs}
    try:
        for r in get_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", 60):
            code = r.get("Code")
            if code not in wanted:
                continue
            try:
                close = float(r["ClosingPrice"]); change = float(r.get("Change") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            if close <= 0:
                continue
            items[code] = {
                "c": code, "n": r.get("Name", ""), "ex": "tse",
                "z": str(close), "y": str(round(close - change, 2)),
                "o": r.get("OpeningPrice", "-"), "h": r.get("HighestPrice", "-"),
                "l": r.get("LowestPrice", "-"), "u": "-", "w": "-",
                "a": "-", "b": "-", "f": "-", "g": "-", "tv": "-",
                "v": str(int(float(r.get("TradeVolume") or 0)) // 1000),
                "d": roc_date(r["Date"]).replace("-", ""), "t": "13:30:00",
            }
    except Exception as e:
        print(f"TWSE OpenAPI failed: {e}", file=sys.stderr)
    try:
        for r in get_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes", 60):
            code = r.get("SecuritiesCompanyCode")
            if code not in wanted or code in items:
                continue
            try:
                close = float(r["Close"]); change = float(str(r.get("Change") or "0").replace("+", ""))
            except (KeyError, TypeError, ValueError):
                continue
            if close <= 0:
                continue
            items[code] = {
                "c": code, "n": r.get("CompanyName", ""), "ex": "otc",
                "z": str(close), "y": str(round(close - change, 2)),
                "o": r.get("Open", "-"), "h": r.get("High", "-"),
                "l": r.get("Low", "-"), "u": "-", "w": "-",
                "a": "-", "b": "-", "f": "-", "g": "-", "tv": "-",
                "v": str(int(float(r.get("TradingShares") or 0)) // 1000),
                "d": roc_date(r["Date"]).replace("-", ""), "t": "13:30:00",
            }
    except Exception as e:
        print(f"TPEx OpenAPI failed: {e}", file=sys.stderr)
    return items


def main():
    pairs = stock_db()
    print(f"STOCK_DB: {len(pairs)} codes")
    items, indices = fetch_mis(pairs)
    missing = [(c, "otc" if ex == "tse" else "tse") for c, ex in pairs if c not in items]
    if missing:
        retry, _ = fetch_mis(missing)
        items.update(retry)
        print(f"MIS opposite-exchange retry: +{len(retry)} stocks")
    source = "TWSE MIS"
    print(f"MIS: {len(items)} stocks, {len(indices)} indices")
    if len(items) < 100:
        print("MIS mostly unreachable; falling back to OpenAPI daily closes")
        items = fetch_openapi(pairs)
        source = "TWSE/TPEx OpenAPI (daily close)"
        print(f"OpenAPI: {len(items)} stocks")
    if len(items) < 100:
        raise SystemExit(f"Snapshot would be near-empty ({len(items)}); refusing to overwrite data.json")

    dates = [it["d"] for it in items.values() if re.fullmatch(r"\d{8}", it.get("d") or "")]
    quote_date = None
    if dates:
        d = max(dates)
        quote_date = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
    snapshot = {
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "quoteDate": quote_date,
        "source": source,
        "indices": indices,
        "items": items,
    }
    out = ROOT / "data.json"
    out.write_text(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")),
                   encoding="utf-8")
    print(f"Wrote {out} ({out.stat().st_size} bytes), quoteDate={quote_date}, source={source}")


if __name__ == "__main__":
    main()
