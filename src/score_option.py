#!/usr/bin/env python3
import os
import sys
import json
from pathlib import Path
from typing import Optional

# Optional dotenv (no-op if missing)
try:
    from dotenv import load_dotenv  # type: ignore
except Exception:  # pragma: no cover
    def load_dotenv(*args, **kwargs):
        return None

from glob import glob
from option_scoring import calculate_option_score, build_option_input_from_sources

USAGE = """
Usage:
  score_option.py TICKER [--details-file PATH] [--flow-file PATH]
If files are not provided, it will try:
  details: logs/flow.cheddar.details-<TICKER>.jsonl (last line)
  flow:    logs/flow.cheddar.query-<TICKER>.jsonl (last line)
Fallback: it will search logs/ for the latest matching files.
"""


def _read_last_json_line(p: Path) -> Optional[dict]:
    try:
        if not p.exists():
            return None
        lines = [ln for ln in p.read_text(encoding='utf-8', errors='ignore').splitlines() if ln.strip()]
        if not lines:
            return None
        last = lines[-1]
        return json.loads(last)
    except Exception:
        return None


def _latest_match(patterns) -> Optional[Path]:
    try:
        matches = []
        for pat in patterns:
            matches.extend(glob(pat))
        if not matches:
            return None
        matches = sorted(matches, key=lambda p: Path(p).stat().st_mtime, reverse=True)
        return Path(matches[0])
    except Exception:
        return None


def main(argv: list) -> int:
    load_dotenv()
    if len(argv) < 2:
        print(USAGE)
        return 2
    ticker = argv[1].strip().upper()
    # Args
    details_path = None
    flow_path = None
    try:
        if '--details-file' in argv:
            i = argv.index('--details-file')
            details_path = argv[i+1]
        if '--flow-file' in argv:
            i = argv.index('--flow-file')
            flow_path = argv[i+1]
    except Exception:
        pass

    root = Path(__file__).resolve().parent.parent
    log_dir = root / 'logs'
    log_dir.mkdir(parents=True, exist_ok=True)

    if not details_path:
        default_details = log_dir / f'flow.cheddar.details-{ticker}.jsonl'
        if default_details.exists():
            details_path = str(default_details)
        else:
            # Fallback search
            cand = _latest_match([
                str(log_dir / f'flow.cheddar.details-{ticker}*.jsonl'),
                str(log_dir / f'*details*{ticker}*.jsonl'),
            ])
            details_path = str(cand) if cand else None

    if not flow_path:
        default_flow = log_dir / f'flow.cheddar.query-{ticker}.jsonl'
        if default_flow.exists():
            flow_path = str(default_flow)
        else:
            cand = _latest_match([
                str(log_dir / f'flow.cheddar.query-{ticker}*.jsonl'),
                str(log_dir / f'*query*{ticker}*.jsonl'),
            ])
            flow_path = str(cand) if cand else None

    details = _read_last_json_line(Path(details_path)) if details_path else None
    flow = _read_last_json_line(Path(flow_path)) if flow_path else None

    if not details and not flow:
        print('No details or flow JSON found. Provide --details-file and/or --flow-file.')
        return 3

    option_input = build_option_input_from_sources(flow, details)
    result = calculate_option_score(option_input)

    print(f"【Symbol】{result['symbol']}")
    print(f"【信号强度】{result['signal_level']}")
    print(f"【总分】{result['total_score']}")
    print(f"【连续OI增仓天数】{result['trend_days']}")
    print("【分析要点】")
    for note in result['analysis_notes']:
        print(" -", note)

    # Also dump JSON result file for integration
    out_path = log_dir / f'score.{ticker}.json'
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f"Saved result -> {out_path}")

    return 0


if __name__ == '__main__':
    try:
        rc = main(sys.argv)
    except KeyboardInterrupt:
        print('\nInterrupted by user')
        rc = 130
    sys.exit(rc)
