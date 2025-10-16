#!/usr/bin/env python3
import os
import sys
import json
import asyncio
from pathlib import Path
from typing import Optional, List, Dict, Any

from dotenv import load_dotenv

from cheddarflow import CheddarFlowScraper, LOG_DIR, log
from option_scoring import build_option_input_from_sources, calculate_option_score
from score_filter import load_config, evaluate

USAGE = """
Batch score first N flow rows with per-row details fetching (sequential, no bulk details).

Usage:
  batch_score_details.py --flow-file FILE [--limit N] [--start M] [--config CFG] [--headless 1|0]

Defaults:
  --limit N    default: 30
  --start M    default: 0 (0-based)
  --config     default: $SCORE_FILTER_FILE or ./data/score_filters.json
  --headless   default: 1

Outputs:
  logs/batch.score.all.jsonl  (all scored)
  logs/batch.score.pass.jsonl (filtered pass)
  logs/batch.summary.json     (summary of passes)
"""


def read_jsonl_slice(p: Path, start: int, limit: int) -> List[dict]:
    out: List[dict] = []
    try:
        lines = [ln for ln in p.read_text(encoding='utf-8', errors='ignore').splitlines() if ln.strip()]
    except Exception:
        return out
    end = min(len(lines), start + limit)
    for i in range(start, end):
        try:
            out.append(json.loads(lines[i]))
        except Exception:
            continue
    return out


async def process_one(scraper: CheddarFlowScraper, flow: dict) -> Dict[str, Any]:
    # Navigate to ticker and fetch the matching row's details
    symbol = str(flow.get('symbol') or '').strip().upper()
    details_obj = None
    try:
        await scraper.search_ticker(symbol)
        fields = {
            'symbol': symbol,
            'strike': str(flow.get('strike') or ''),
            'cp': str(flow.get('cp') or ''),
        }
        idx = await scraper.find_row_index_by_fields(fields, max_scrolls=30, nth=0)
        if idx < 0:
            tokens = [symbol]
            try:
                s = flow.get('strike')
                s_int = int(round(float(s))) if s is not None else None
                tokens.append(str(s_int) if s_int is not None else str(s))
            except Exception:
                pass
            cp = str(flow.get('cp') or '').upper()
            if cp:
                tokens.append(cp)
            idx = await scraper.find_row_index(tokens, max_scrolls=30)
        if idx >= 0:
            details_obj = await scraper.collect_details_for_row(idx)
    except Exception:
        details_obj = None

    # Build score and evaluate
    opt_input = build_option_input_from_sources(flow, details_obj)
    score = calculate_option_score(opt_input)
    return {'flow': flow, 'score': score}


async def amain(argv: List[str]) -> int:
    load_dotenv()
    # args
    flow_path: Optional[str] = None
    limit = 30
    start = 0
    cfg_path: Optional[str] = None
    headless = 1

    i = 1
    while i < len(argv):
        a = argv[i]
        if a == '--flow-file' and i+1 < len(argv):
            flow_path = argv[i+1]; i += 2; continue
        if a == '--limit' and i+1 < len(argv):
            try: limit = int(argv[i+1])
            except Exception: limit = 30
            i += 2; continue
        if a == '--start' and i+1 < len(argv):
            try: start = int(argv[i+1])
            except Exception: start = 0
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

    # load flows slice
    flows = read_jsonl_slice(fpath, start, limit)
    if not flows:
        print('No flows in specified slice')
        return 4

    # config
    cfg_p = Path(cfg_path) if cfg_path else (Path(os.getenv('SCORE_FILTER_FILE') or (Path(__file__).resolve().parent.parent / 'data' / 'score_filters.json')))
    cfg = load_config(cfg_p)

    email = os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')
    password = os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')
    if not email or not password:
        print('Missing credentials. Set CHEDDAR_EMAIL/CHEDDAR_PASS.')
        return 6

    scraper = CheddarFlowScraper(email=email, password=password, headless=(headless==1))
    out_dir = LOG_DIR
    all_fp = out_dir / 'batch.score.all.jsonl'
    pass_fp = out_dir / 'batch.score.pass.jsonl'
    summary_fp = out_dir / 'batch.summary.json'
    passes: List[Dict[str, Any]] = []

    try:
        await scraper.login()
        await scraper.goto_realtime(os.getenv('CHEDDAR_REALTIME_URL'))
        # process sequentially
        for idx, flow in enumerate(flows, start=start):
            try:
                res = await process_one(scraper, flow)
                score = res['score']
                filt = evaluate(score, cfg)
                result_row = {**score, 'filter': filt, 'flow': flow}
                # write ALL
                try:
                    with open(all_fp, 'a', encoding='utf-8') as afp:
                        afp.write(json.dumps(result_row, ensure_ascii=False) + '\n')
                except Exception:
                    pass
                if filt.get('passed'):
                    try:
                        with open(pass_fp, 'a', encoding='utf-8') as pfp:
                            pfp.write(json.dumps(result_row, ensure_ascii=False) + '\n')
                    except Exception:
                        pass
                    passes.append(result_row)
                log(f"Scored {idx}: passed={bool(filt.get('passed'))} symbol={flow.get('symbol')} time={flow.get('time')}")
            except Exception as e:
                log(f"Process error at idx={idx}: {e}")
                continue
        # summary
        summary = [{
            'symbol': r['flow'].get('symbol'),
            'time': r['flow'].get('time'),
            'exp': r['flow'].get('expiration'),
            'strike': r['flow'].get('strike'),
            'cp': r['flow'].get('cp'),
            'score': r.get('total_score'),
            'signal': (r.get('filter') or {}).get('signal_level'),
            'order_type': r['flow'].get('order_type'),
            'premium': r['flow'].get('premium'),
            'tags': (r.get('filter') or {}).get('tags')
        } for r in passes]
        summary_fp.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({'total': len(flows), 'passed': len(passes), 'items': summary}, ensure_ascii=False, indent=2))
        return 0
    finally:
        try:
            await scraper.close()
        except Exception:
            pass


if __name__ == '__main__':
    try:
        rc = asyncio.run(amain(sys.argv))
    except KeyboardInterrupt:
        print('\nInterrupted')
        rc = 130
    sys.exit(rc)