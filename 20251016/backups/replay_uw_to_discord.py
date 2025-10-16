#!/usr/bin/env python3
import os
import sys
import json
from pathlib import Path

try:
    from dotenv import load_dotenv  # type: ignore
except Exception:
    def load_dotenv(*args, **kwargs):
        return None

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from option_scoring import build_option_input_from_sources, calculate_option_score
from uw_client import (
    fetch_intraday,
    to_details_like,
    fetch_flow_per_strike,
    summarize_flow_per_strike,
    fetch_contract_historic,
    historic_to_history_table,
)

def main():
    load_dotenv()
    root = Path(__file__).resolve().parents[1]
    flows_path = root / 'logs' / 'flow.cheddar.realtime.jsonl'
    if not flows_path.exists():
        print('No flows file found', file=sys.stderr)
        sys.exit(2)
    # read and scan from the tail to collect entries that have UW historic OI
    N = int(os.getenv('UW_REPLAY_N','5'))
    max_scan = int(os.getenv('UW_REPLAY_MAX_SCAN','200'))
    all_lines = [ln for ln in flows_path.read_text(encoding='utf-8', errors='ignore').splitlines() if ln.strip()]
    tail = list(reversed(all_lines[-max_scan:]))  # newest first
    flows: list = []
    discord_url = (os.getenv('CHEDDAR_OUT_WEBHOOK_DISCORD','').strip() or os.getenv('OUT_WEBHOOK_DISCORD','').strip())
    # build payloads and post
    posted = 0
    sys.path.append(str(root / 'scripts'))
    try:
        from send_discord_embed import build_embed, post_json
    except Exception:
        build_embed = None
        post_json = None
    res = []

    # Whether to force historic-only details (no intraday fallback)
    force_hist = (os.getenv('UW_FORCE_HISTORIC','1').strip() == '1')

    # Collect last N flows with available historic OI
    for ln in tail:
        try:
            f = json.loads(ln)
        except Exception:
            continue
        sym, exp, k, cp = str(f.get('symbol')).upper(), str(f.get('expiration')), f.get('strike'), str(f.get('cp')).upper()

        # 1) initial score (flow-only)
        try:
            scr1 = calculate_option_score(build_option_input_from_sources(f, None))
        except Exception:
            scr1 = {}

        # 2) UW details: historic required for OI series
        det = None
        rows = None
        try:
            rows = fetch_contract_historic(sym, exp, k, cp)
            det = historic_to_history_table(rows)
        except Exception:
            det = None
        if det is None and not force_hist:
            try:
                uw = fetch_intraday(sym, exp, k, cp)
                det = to_details_like(uw)
            except Exception:
                det = None

        # Only accept when historic details are available (ensure OI+- present)
        if not isinstance(det, dict) or not det.get('history_table'):
            continue

        # 3) Rescore with details
        try:
            scr2 = calculate_option_score(build_option_input_from_sources(f, det))
        except Exception:
            scr2 = {}

        # 4) Attach UW direction ratios (flow-per-strike)
        try:
            fps = fetch_flow_per_strike(sym)
            summ = summarize_flow_per_strike(fps or []) if fps else None
            if isinstance(summ, dict):
                scr2['uw_ratios'] = (summ.get('ratios') or {})
        except Exception:
            pass

        # 5) Extract OI+-/dates arrays from historic details for embed
        try:
            hist = list(det.get('history_table') or [])
            oi_dates = [str(x.get('date') or '') for x in hist]
            # Convert oi_delta like "+12"/"-3" to integers when possible
            oi_deltas = []
            for x in hist:
                v = str(x.get('oi_delta') or '0').replace('+','').replace(',','').strip()
                try:
                    oi_deltas.append(int(float(v)))
                except Exception:
                    oi_deltas.append(0)
        except Exception:
            oi_dates, oi_deltas = [], []

        obj = {'flow': f, 'score': scr2, 'oi_dates': oi_dates, 'oi_delta_series': oi_deltas, 'source': 'UW.historic'}

        # 6) Discord post (no filtering after rescore)
        code = 'skipped'
        if build_embed and discord_url and post_json:
            try:
                payload = build_embed(obj)
                code = post_json(discord_url, payload)
                if 200 <= int(code) < 300:
                    posted += 1
            except Exception:
                code = 'error'
        res.append({'contract': {'symbol': sym, 'expiration': exp, 'strike': k, 'cp': cp}, 'discord': (int(code) if isinstance(code, int) else code)})

        flows.append(f)
        if len(flows) >= N:
            break

    print(json.dumps({'posted': posted, 'count': len(flows), 'items': res}, ensure_ascii=False, indent=2))

if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)


