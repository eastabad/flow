#!/usr/bin/env python3
import os
import sys
import json
import time
from pathlib import Path
from typing import Optional, List

try:
    from dotenv import load_dotenv  # type: ignore
except Exception:  # pragma: no cover
    def load_dotenv(*args, **kwargs):
        return None

from pool_db import ensure_db, add_flow_entry
from cheddarflow import LOG_DIR

USAGE = """
Simulate real-time by inserting the last N flows from logs into the DB (flow_entry) with current timestamps.

Usage:
  simulate_flows_to_db.py [--count N] [--sleep SEC]

Defaults:
  --count 10
  --sleep 0.3   (delay between inserts)

Sources searched (in order):
  /Users/easton/logs/flow.cheddar.realtime.jsonl
  logs/flow.cheddar.realtime.jsonl (repo)
  /Users/easton/logs/score.cheddar.realtime.all.jsonl (fallback; will pick .flow field if present)
"""


def read_last_jsonl(p: Path, n: int) -> List[dict]:
    if not p.exists():
        return []
    lines = [ln for ln in p.read_text(encoding='utf-8', errors='ignore').splitlines() if ln.strip()]
    out: List[dict] = []
    import re
    for ln in lines[-n:]:
        try:
            # sanitize non-JSON tokens like NaN
            s = re.sub(r"\bNaN\b", "null", ln)
            obj = json.loads(s)
            # if it's a scored line with embedded flow, extract
            if isinstance(obj, dict) and 'flow' in obj and isinstance(obj['flow'], dict):
                out.append(obj['flow'])
            else:
                out.append(obj)
        except Exception:
            continue
    return out


def main(argv: List[str]) -> int:
    load_dotenv()
    count = 10
    delay = 0.3
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == '--count' and i+1 < len(argv):
            try: count = int(argv[i+1])
            except Exception: count = 10
            i += 2; continue
        if a == '--sleep' and i+1 < len(argv):
            try: delay = float(argv[i+1])
            except Exception: delay = 0.3
            i += 2; continue
        if a in ('-h','--help'):
            print(USAGE); return 0
        i += 1

    # locate source file
    candidates = [
        Path('/Users/easton/logs/flow.cheddar.realtime.jsonl'),
        LOG_DIR / 'flow.cheddar.realtime.jsonl',
        Path('/Users/easton/logs/score.cheddar.realtime.all.jsonl'),
    ]
    src: Optional[Path] = next((p for p in candidates if p.exists()), None)
    if not src:
        print('No source flow jsonl file found');
        return 2

    flows = read_last_jsonl(src, count)
    if not flows:
        print('No flows to insert')
        return 3

    conn = ensure_db(LOG_DIR / 'pool.db')
    inserted = 0
    for f in flows:
        try:
            add_flow_entry(conn, f, source='sim')
            inserted += 1
            time.sleep(max(0.0, delay))
        except Exception as e:
            print(f'insert error: {e}', file=sys.stderr)
            continue
    print(json.dumps({'inserted': inserted, 'source': str(src)}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    try:
        rc = main(sys.argv)
    except KeyboardInterrupt:
        print('\nInterrupted')
        rc = 130
    sys.exit(rc)
