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

from option_scoring import build_option_input_from_sources, calculate_option_score
from score_filter import load_config, evaluate

USAGE = """
Re-apply scoring filter to an existing JSONL file.

Usage:
  reapply_filter.py --in FILE [--config CFG] [--out-dir DIR]

Notes:
- FILE can be flow.cheddar.realtime.jsonl (flow lines) OR a scored file where lines already contain total_score (will only re-filter, no re-score).
- CFG defaults to $SCORE_FILTER_FILE or data/score_filters.json (repo default layout).
- Outputs:
  - DIR/score.refilter.all.jsonl   (all scored records)
  - DIR/score.refilter.pass.jsonl  (records passing current filter)
"""


def main(argv: list) -> int:
    load_dotenv()
    # args
    in_path: Optional[str] = None
    out_dir: Optional[str] = None
    cfg_path: Optional[str] = None
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == '--in' and i+1 < len(argv):
            in_path = argv[i+1]; i += 2; continue
        if a == '--config' and i+1 < len(argv):
            cfg_path = argv[i+1]; i += 2; continue
        if a == '--out-dir' and i+1 < len(argv):
            out_dir = argv[i+1]; i += 2; continue
        if a in ('-h','--help'):
            print(USAGE); return 0
        i += 1
    if not in_path:
        print(USAGE); return 2

    in_p = Path(in_path)
    if not in_p.exists():
        print(f"Input file not found: {in_p}")
        return 3
    if not out_dir:
        out_dir = str(in_p.parent)
    out_d = Path(out_dir)
    out_d.mkdir(parents=True, exist_ok=True)

    # config
    cfg_p = Path(cfg_path) if cfg_path else (Path(os.getenv('SCORE_FILTER_FILE') or (Path(__file__).resolve().parent.parent / 'data' / 'score_filters.json')))
    cfg = load_config(cfg_p)

    out_all = out_d / 'score.refilter.all.jsonl'
    out_pass = out_d / 'score.refilter.pass.jsonl'

    all_cnt = 0
    pass_cnt = 0

    with in_p.open('r', encoding='utf-8', errors='ignore') as fp, \
         out_all.open('w', encoding='utf-8') as oa, \
         out_pass.open('w', encoding='utf-8') as op:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            # If already scored (has total_score), re-filter only
            if isinstance(obj, dict) and ('total_score' in obj or ('flow' in obj and 'total_score' in obj)):
                scr = obj if 'total_score' in obj else {k: v for k, v in obj.items() if k != 'flow'}
                flow = obj.get('flow') if isinstance(obj, dict) else None
            else:
                # Flow-only: compute score
                flow = obj
                opt_input = build_option_input_from_sources(flow, None)
                scr = calculate_option_score(opt_input)
                scr = {**scr, 'flow': flow}
            # write ALL
            oa.write(json.dumps(scr, ensure_ascii=False) + '\n')
            all_cnt += 1
            # apply filter
            try:
                res = evaluate(scr, cfg)
                if res.get('passed'):
                    op.write(json.dumps({**scr, 'filter': res}, ensure_ascii=False) + '\n')
                    pass_cnt += 1
            except Exception:
                # If evaluate fails, skip pass writing
                pass

    print(f"Re-filtered {all_cnt} lines; passed {pass_cnt}.\nAll -> {out_all}\nPass -> {out_pass}")
    return 0


if __name__ == '__main__':
    try:
        rc = main(sys.argv)
    except KeyboardInterrupt:
        print('\nInterrupted')
        rc = 130
    sys.exit(rc)