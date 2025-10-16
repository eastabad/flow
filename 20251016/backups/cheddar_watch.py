#!/usr/bin/env python3
import os
import sys
import asyncio
from pathlib import Path
from typing import Optional, Set

# Optional dotenv
try:
    from dotenv import load_dotenv  # type: ignore
except Exception:  # pragma: no cover
    def load_dotenv(*args, **kwargs):
        return None

from cheddarflow import CheddarFlowScraper, LOG_DIR, log
from index_universe import universe_set
from whitelist_store import load_whitelist, DEFAULT_WHITELIST

USAGE = """
Usage:
  cheddar_watch.py [--symbols CSV] [--min-algo N] [--seconds N]

Environment variables:
  CHEDDAR_EMAIL / FLOW_EMAIL
  CHEDDAR_PASS  / FLOW_PASS
  HEADLESS        default 1
  LOG_DIR         default logs/
  WATCH_SYMBOLS   CSV list of tickers (overrides --symbols)
  WATCH_MIN_ALGO  float threshold (overrides --min-algo)
  WATCH_SECONDS   seconds to watch, 0=run forever (overrides --seconds)
  WATCH_DUMP_INITIAL  if '1', append current table snapshot on start
  CHEDDAR_REALTIME_URL  override realtime URL (default is the options-order-flow?professional_subscription=)
  WATCH_INDEXES    CSV of index universes to include (e.g., SP500,NQ100). When set, only these symbols pass.
  INDEX_DATA_DIR   Directory containing sp500.txt and/or nasdaq100.txt (one ticker per line). Defaults to ./data
  WATCH_WHITELIST_FILE  Path to whitelist.json (editable by the web UI). Defaults to ./data/whitelist.json
  WATCH_FETCH_DETAILS   '1' to fetch Order details for accepted rows

Output:
  Appends real-time flow entries to {LOG_DIR}/flow.cheddar.realtime.jsonl
"""


def parse_symbols(value: Optional[str]) -> Optional[Set[str]]:
    if not value:
        return None
    syms = {s.strip().upper() for s in str(value).split(',') if s.strip()}
    return syms or None


async def main(argv: list) -> int:
    load_dotenv()
    # Args
    sym_arg = None
    min_algo_arg: Optional[float] = None
    seconds_arg: Optional[float] = None
    indexes_arg = None
    try:
        if '--symbols' in argv:
            sym_arg = argv[argv.index('--symbols')+1]
        if '--indexes' in argv:
            indexes_arg = argv[argv.index('--indexes')+1]
        if '--min-algo' in argv:
            min_algo_arg = float(argv[argv.index('--min-algo')+1])
        if '--seconds' in argv:
            seconds_arg = float(argv[argv.index('--seconds')+1])
    except Exception:
        pass

    email = os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')
    password = os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')
    if not email or not password:
        print('Missing credentials. Set CHEDDAR_EMAIL/CHEDDAR_PASS or FLOW_EMAIL/FLOW_PASS')
        return 2
    headless = (os.getenv('HEADLESS','1').strip() == '1')

    # Filters
    allowed_symbols = parse_symbols(os.getenv('WATCH_SYMBOLS') or sym_arg) or set()
    # Index universes (SP500/NQ100)
    idx_cfg = os.getenv('WATCH_INDEXES') or indexes_arg
    if idx_cfg:
        idx_names = [s.strip() for s in str(idx_cfg).split(',') if s.strip()]
        idx_syms = universe_set(idx_names)
        if idx_syms:
            allowed_symbols = (allowed_symbols or set()) | idx_syms
    # Whitelist file (dynamic)
    wl_path = Path(os.getenv('WATCH_WHITELIST_FILE') or (Path(__file__).resolve().parent.parent / 'data' / 'whitelist.json'))
    try:
        wl_syms = load_whitelist(wl_path)
    except Exception:
        wl_syms = set(DEFAULT_WHITELIST)
    allowed_symbols = (allowed_symbols or set()) | set(wl_syms)
    if not allowed_symbols:
        allowed_symbols = None  # keep None to indicate no filter
    try:
        min_algo = float(os.getenv('WATCH_MIN_ALGO') or (min_algo_arg if min_algo_arg is not None else 0.0))
    except Exception:
        min_algo = 0.0
    try:
        seconds = float(os.getenv('WATCH_SECONDS') or (seconds_arg if seconds_arg is not None else 0.0))
    except Exception:
        seconds = 0.0

    out_file = (LOG_DIR if isinstance(LOG_DIR, Path) else Path(LOG_DIR)) / 'flow.cheddar.realtime.jsonl'
    out_file.parent.mkdir(parents=True, exist_ok=True)

    scraper = CheddarFlowScraper(email=email, password=password, headless=headless)
    try:
        await scraper.login()
        # Navigate explicitly to realtime stream URL if provided
        await scraper.goto_realtime(os.getenv('CHEDDAR_REALTIME_URL'))
        sym_info = (str(len(allowed_symbols)) if isinstance(allowed_symbols, set) else 'ALL')
        log(f'Realtime watch started: min_algo={min_algo}, symbols={sym_info}')
        # Run watch either for a fixed duration or forever
        async def runner():
            await scraper.watch(
                min_algo=min_algo,
                poll_seconds=1.0,
                allowed_symbols=allowed_symbols,
                out_path=out_file,
                dump_initial=os.getenv('WATCH_DUMP_INITIAL','0').strip()=='1',
                allowed_symbols_file=wl_path,
                fetch_details=(os.getenv('WATCH_FETCH_DETAILS','0').strip()=='1'),
                details_out_path=out_file.parent / 'flow.cheddar.details-realtime.jsonl',
                scoring_enable=(os.getenv('SCORING_ENABLE','0').strip()=='1'),
                scoring_filter_path=Path(os.getenv('SCORE_FILTER_FILE') or (out_file.parent.parent / 'data' / 'score_filters.json')),
                scoring_out_dir=out_file.parent,
            )
        if seconds and seconds > 0:
            # run for fixed time
            try:
                await asyncio.wait_for(runner(), timeout=seconds)
            except asyncio.TimeoutError:
                log('Watch timed out (seconds reached), exiting ...')
        else:
            await runner()
        return 0
    finally:
        await scraper.close()


if __name__ == '__main__':
    try:
        rc = asyncio.run(main(sys.argv))
    except KeyboardInterrupt:
        print('\nInterrupted by user')
        rc = 130
    sys.exit(rc)