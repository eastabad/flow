#!/usr/bin/env python3
import os
import sys
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from option_scoring import build_option_input_from_sources, calculate_option_score  # type: ignore


def parse_json_line(line: str):
    try:
        return json.loads(line)
    except Exception:
        try:
            cleaned = line.replace('NaN', 'null').replace('Infinity', 'null').replace('-Infinity', 'null')
            return json.loads(cleaned)
        except Exception:
            return None


def main():
    log_dir = Path(os.getenv('LOG_DIR', str(ROOT / 'logs')))
    flow_file = log_dir / 'flow.cheddar.realtime.jsonl'
    all_file = log_dir / 'score.cheddar.realtime.all.jsonl'

    try:
        n = int(os.getenv('BACKFILL_N', '500'))
    except Exception:
        n = 500

    if not flow_file.exists():
        print('no flow file', file=sys.stderr)
        return 2

    lines = [ln for ln in flow_file.read_text(encoding='utf-8', errors='ignore').splitlines() if ln.strip()]
    pick = lines[-n:]
    out = []
    for ln in pick:
        flow = parse_json_line(ln)
        if not isinstance(flow, dict):
            continue
        try:
            scr = calculate_option_score(build_option_input_from_sources(flow, None))
        except Exception:
            scr = {}
        out.append({'stage': 'flow_only', 'flow': flow, **(scr or {})})

    if out:
        all_file.parent.mkdir(parents=True, exist_ok=True)
        with all_file.open('a', encoding='utf-8') as fp:
            for obj in out:
                fp.write(json.dumps(obj, ensure_ascii=False) + '\n')
    print(json.dumps({'written': len(out)}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)


