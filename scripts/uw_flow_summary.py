#!/usr/bin/env python3
import os
import sys
import json
import argparse
from uw_client import fetch_flow_per_strike, summarize_flow_per_strike

def main():
    ap = argparse.ArgumentParser(description="Summarize UnusualWhales flow-per-strike by call/put ratios")
    ap.add_argument("ticker", help="Ticker symbol, e.g., AAPL")
    ap.add_argument("--date", dest="date", default=os.getenv("UW_DATE",""), help="YYYY-MM-DD trading date (optional)")
    args = ap.parse_args()

    rows = fetch_flow_per_strike(args.ticker, args.date or None)
    if not rows:
        print("No data returned (check UW_API_TOKEN and endpoint)", file=sys.stderr)
        sys.exit(2)
    summary = summarize_flow_per_strike(rows)
    print(json.dumps(summary or {}, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        raise
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
