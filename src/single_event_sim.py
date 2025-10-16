#!/usr/bin/env python3
import os
import sys
import json
from pathlib import Path
from typing import Optional

# Optional dotenv
try:
    from dotenv import load_dotenv  # type: ignore
except Exception:  # pragma: no cover
    def load_dotenv(*args, **kwargs):
        return None

from cheddarflow import CheddarFlowScraper, LOG_DIR
from option_scoring import build_option_input_from_sources, calculate_option_score
from score_filter import load_config, evaluate

USAGE = """
Simulate a single new flow event: read one flow JSON from a log, open realtime page, fetch Order details for that row, run scoring, then apply filter.

Usage:
  single_event_sim.py --flow-file FILE [--index N] [--config CFG] [--headless 1|0]

Defaults:
  --index N     default: -1 (last line)
  --config CFG  default: $SCORE_FILTER_FILE or ./data/score_filters.json
  --headless    default: 1

Outputs:
  logs/sim.details.json (last written)
  logs/sim.result.json  (scoring + filter summary)
"""


def read_jsonl_line(p: Path, index: int) -> Optional[dict]:
    lines = [ln for ln in p.read_text(encoding='utf-8', errors='ignore').splitlines() if ln.strip()]
    if not lines:
        return None
    if index < 0:
        idx = len(lines) + index
    else:
        idx = index
    if idx < 0 or idx >= len(lines):
        return None
    try:
        return json.loads(lines[idx])
    except Exception:
        return None


def main(argv: list) -> int:
    load_dotenv()
    # args
    flow_path: Optional[str] = None
    index = -1
    cfg_path: Optional[str] = None
    headless = 1
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == '--flow-file' and i+1 < len(argv):
            flow_path = argv[i+1]; i += 2; continue
        if a == '--index' and i+1 < len(argv):
            try: index = int(argv[i+1])
            except Exception: index = -1
            i += 2; continue
        if a == '--config' and i+1 < len(argv):
            cfg_path = argv[i+1]; i += 2; continue
        if a == '--headless' and i+1 < len(argv):
            try: headless = int(argv[i+1])
            except Exception: headless = 1
            i += 2; continue
        if a in ('-h','--help'):
            print(USAGE); return 0
        i += 1
    if not flow_path:
        print(USAGE); return 2

    fpath = Path(flow_path)
    if not fpath.exists():
        print(f'Flow file not found: {fpath}')
        return 3
    flow = read_jsonl_line(fpath, index)
    if not flow:
        print('Cannot read specified flow record')
        return 4

    # config
    cfg_p = Path(cfg_path) if cfg_path else (Path(os.getenv('SCORE_FILTER_FILE') or (Path(__file__).resolve().parent.parent / 'data' / 'score_filters.json')))
    cfg = load_config(cfg_p)

    symbol = str(flow.get('symbol') or '').strip().upper()
    if not symbol:
        print('Flow record missing symbol')
        return 5

    # run browser to fetch details for the row
    email = os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')
    password = os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')
    if not email or not password:
        print('Missing credentials. Set CHEDDAR_EMAIL/CHEDDAR_PASS.')
        return 6

    scraper = CheddarFlowScraper(email=email, password=password, headless=(headless==1))
    details_obj = None
    try:
        import asyncio
        async def run():
            await scraper.login()
            await scraper.goto_realtime(os.getenv('CHEDDAR_REALTIME_URL'))
            await scraper.search_ticker(symbol)
            # Try precise match, then tokens fallback
            fields = {
                'symbol': symbol,
                'strike': str(flow.get('strike') or ''),
                'cp': str(flow.get('cp') or ''),
            }
            idx = await scraper.find_row_index_by_fields(fields, max_scrolls=30, nth=0)
            if idx < 0:
                tokens = [symbol]
                try:
                    s = flow.get('strike');
                    s_int = int(round(float(s))) if s is not None else None
                    tokens.append(str(s_int) if s_int is not None else str(s))
                except Exception:
                    pass
                cp = str(flow.get('cp') or '').upper()
                if cp:
                    tokens.append(cp)
                idx = await scraper.find_row_index(tokens, max_scrolls=30)
            if idx >= 0:
                d = await scraper.collect_details_for_row(idx)
            else:
                # fallback: first visible row
                d = None
                try:
                    lst = await scraper.collect_details_for_ticker(symbol, limit_rows=1)
                    if lst: d = lst[0]
                except Exception:
                    d = None
            return d
        details_obj = asyncio.run(run())
    finally:
        try:
            import asyncio
            asyncio.run(scraper.close())
        except Exception:
            pass

    # dump details for inspection
    det_path = LOG_DIR / 'sim.details.json'
    det_path.write_text(json.dumps(details_obj or {}, ensure_ascii=False, indent=2), encoding='utf-8')

    # score and filter
    opt_input = build_option_input_from_sources(flow, details_obj)
    score = calculate_option_score(opt_input)
    result = {
        'flow': flow,
        'score': score,
        'filter': evaluate(score, cfg),
    }
    out_path = LOG_DIR / 'sim.result.json'
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'Saved details -> {det_path}')
    print(f'Saved result  -> {out_path}')
    print('Filter passed:', result['filter'].get('passed'))
    return 0


if __name__ == '__main__':
    try:
        rc = main(sys.argv)
    except KeyboardInterrupt:
        print('\nInterrupted')
        rc = 130
    sys.exit(rc)