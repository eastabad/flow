#!/usr/bin/env python3
import os
import sys
import asyncio
from pathlib import Path
from typing import List

from dotenv import load_dotenv
from cheddarflow import CheddarFlowScraper, log, LOG_DIR

USAGE = "Usage: cheddar_details.py TICKER [--index N] [--tokens STR] [--fields key=val,...] [--nth K]"

async def main(argv: List[str]) -> int:
    load_dotenv()
    # Args
    if len(argv) < 2:
        print(USAGE)
        return 2
    ticker = argv[1].strip().upper()
    # Options
    row_index = None
    tokens: List[str] = []
    fields = {}
    nth = 0
    try:
        if '--index' in argv:
            i = argv.index('--index')
            row_index = int(argv[i+1])
        if '--tokens' in argv:
            i = argv.index('--tokens')
            tokens = [t.strip() for t in argv[i+1].split(',') if t.strip()]
        if '--fields' in argv:
            i = argv.index('--fields')
            kvs = argv[i+1]
            for part in kvs.split(','):
                if '=' in part:
                    k,v2 = part.split('=',1)
                    fields[k.strip()] = v2.strip()
        if '--nth' in argv:
            i = argv.index('--nth')
            nth = int(argv[i+1])
    except Exception:
        pass
    # Env fallbacks
    if row_index is None and not fields:
        v = os.getenv('DETAILS_ROW_INDEX')
        if v and v.strip().isdigit():
            row_index = int(v.strip())
    if not tokens and not fields:
        v = os.getenv('DETAILS_FILTER') or ''
        tokens = [t.strip() for t in v.split(',') if t.strip()]
    if not fields:
        env_kv = os.getenv('DETAILS_FIELDS') or ''
        for part in env_kv.split(','):
            if '=' in part:
                k,v2 = part.split('=',1)
                fields[k.strip()] = v2.strip()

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
        # Row resolution
        idx: int
        if row_index is not None:
            idx = int(row_index)
        elif fields:
            idx = await scraper.find_row_index_by_fields(fields, nth=nth)
            if idx < 0:
                log(f"No row matched fields={fields}. Aborting.")
                return 3
        else:
            if not tokens:
                log('No --index / --fields / --tokens provided. Defaulting to index 0')
                idx = 0
            else:
                idx = await scraper.find_row_index(tokens)
                if idx < 0:
                    log(f"No row matched tokens={tokens}. Aborting.")
                    return 3
        details = await scraper.collect_details_for_row(idx)
        if not details:
            log(f"Failed to open details for row {idx}")
            return 4
        # Save
        p = LOG_DIR / f'flow.cheddar.details-{ticker}.jsonl'
        p.parent.mkdir(parents=True, exist_ok=True)
        import json
        with p.open('a', encoding='utf-8') as fp:
            fp.write(json.dumps(details, ensure_ascii=False) + '\n')
        # Print summary: Ask & Above if present
        trade = details.get('trade') or {}
        ask = trade.get('ask') or {}
        above = trade.get('above') or {}
        log(f"Details row {idx} saved -> {p}")
        if ask:
            log(f"Ask: {ask.get('amount')} ({ask.get('percent')})")
        if above:
            log(f"Above: {above.get('amount')} ({above.get('percent')})")
        return 0
    finally:
        await scraper.close()

if __name__ == '__main__':
    try:
        rc = asyncio.run(main(sys.argv))
    except KeyboardInterrupt:
        print("\nInterrupted by user")
        rc = 130
    sys.exit(rc)
