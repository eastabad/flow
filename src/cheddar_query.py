#!/usr/bin/env python3
import os
import sys
import asyncio
from pathlib import Path
from typing import List

from dotenv import load_dotenv
from cheddarflow import CheddarFlowScraper, OptionEntry, log, LOG_DIR

async def main() -> int:
    load_dotenv()
    ticker = (os.getenv('CHEDDAR_TICKER') or (sys.argv[1] if len(sys.argv) > 1 else '')).strip().upper()
    if not ticker:
        print('Usage: cheddar_query.py TICKER  (or set CHEDDAR_TICKER in env)')
        return 2
    email = os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')
    password = os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')
    if not email or not password:
        log('Missing credentials. Set CHEDDAR_EMAIL/CHEDDAR_PASS or FLOW_EMAIL/FLOW_PASS')
        return 2
    headless = os.getenv('HEADLESS','1').strip() == '1'

    scraper = CheddarFlowScraper(email=email, password=password, headless=headless)
    try:
        await scraper.login()
        await scraper.search_ticker(ticker)
        # 优先尝试滚动采集，确保不是仅限于首屏可见行
        rows = await scraper.collect_ticker_with_scroll(ticker, max_items=int(os.getenv('QUERY_MAX_ITEMS','10')))
        if len(rows) == 0:
            # 回退到单次DOM抓取（不滚动）
            rows = await scraper.collect_ticker_data(ticker, max_items=int(os.getenv('QUERY_MAX_ITEMS','10')))
        if len(rows) == 0:
            # 如果DOM仍为空，开启网络监听回退 20-30秒
            rows = await scraper.collect_network_ticker(ticker, seconds=float(os.getenv('QUERY_NET_SECONDS','25')), limit=int(os.getenv('QUERY_MAX_ITEMS','10')))
        out_file = LOG_DIR / f'flow.cheddar.query-{ticker}.jsonl'
        out_file.parent.mkdir(parents=True, exist_ok=True)
        import json
        with out_file.open('w', encoding='utf-8') as fp:
            for r in rows:
                fp.write(json.dumps(r.__dict__, ensure_ascii=False) + '\n')
        log(f'Query {ticker}: captured {len(rows)} rows -> {out_file}')
        # 可选：抓取每条记录的 Order details（前N条）
        if (os.getenv('QUERY_FETCH_DETAILS','0').strip() == '1'):
            try:
                det_count = int(os.getenv('QUERY_DETAILS_COUNT','5'))
            except Exception:
                det_count = 5
            details = await scraper.collect_details_for_ticker(ticker, limit_rows=det_count)
            det_file = LOG_DIR / f'flow.cheddar.details-{ticker}.jsonl'
            with det_file.open('w', encoding='utf-8') as fp:
                for d in details:
                    fp.write(json.dumps(d, ensure_ascii=False) + '\n')
            log(f'Details {ticker}: captured {len(details)} rows -> {det_file}')
        # Print a summary to stdout
        for i, r in enumerate(rows[:10], 1):
            log(f'[{i}] {r}')
        return 0
    finally:
        await scraper.close()

if __name__ == '__main__':
    try:
        rc = asyncio.run(main())
    except KeyboardInterrupt:
        print('\nInterrupted by user')
        rc = 130
    sys.exit(rc)
