#!/usr/bin/env python3
import os
import sys
import json
import asyncio
from pathlib import Path
from typing import Optional, List

# Optional dotenv
try:
    from dotenv import load_dotenv  # type: ignore
except Exception:  # pragma: no cover
    def load_dotenv(*args, **kwargs):
        return None

# Repo modules
from cheddarflow import CheddarFlowScraper, LOG_DIR, log
from option_scoring import build_option_input_from_sources, calculate_option_score

# Use the existing Discord embed builder for consistent formatting
sys.path.append(str((Path(__file__).resolve().parent.parent / 'scripts')))
try:
    from send_discord_embed import build_embed as build_discord_embed  # type: ignore
    from send_discord_embed import post_json as discord_post  # type: ignore
except Exception:
    build_discord_embed = None
    discord_post = None


def read_last_jsonl(p: Path, n: int) -> List[dict]:
    if not p.exists():
        return []
    lines = [ln for ln in p.read_text(encoding='utf-8', errors='ignore').splitlines() if ln.strip()]
    out: List[dict] = []
    for ln in lines[-n:]:
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


async def process_one(api: CheddarFlowScraper, flow: dict) -> dict:
    # Try API-first via configured GraphQL; normalize shape for scoring
    details = None
    try:
        raw = await api.fetch_details_via_api(str(flow.get('symbol')), float(flow.get('strike') or 0), str(flow.get('cp') or ''), str(flow.get('expiration') or ''))
        if isinstance(raw, dict):
            details = api._norm_details_from_gql(raw)
    except Exception:
        details = None

    if details is None:
        # Auto-resolve IDs then call details GQL
        cid = None
        tid = None
        try:
            cid = await api.resolve_contract_id(str(flow.get('symbol')), float(flow.get('strike') or 0), str(flow.get('cp') or ''), str(flow.get('expiration') or ''))
        except Exception:
            cid = None
        if cid is not None:
            try:
                tid = await api.resolve_trade_id(cid, flow)
            except Exception:
                tid = None
        url = os.getenv('CHEDDAR_GQL_URL', '').strip()
        dq = os.getenv('CHEDDAR_GQL_QUERY', '').strip()
        dop = os.getenv('CHEDDAR_GQL_OPERATION', '').strip() or None
        side_q = os.getenv('CHEDDAR_GQL_SIDE_DIST_QUERY', '').strip()
        side_op = os.getenv('CHEDDAR_GQL_SIDE_DIST_OPERATION', '').strip() or None
        if url and dq and (cid is not None or tid is not None):
            vars_obj2 = {}
            try:
                base = os.getenv('CHEDDAR_GQL_VARS_JSON', '').strip()
                if base:
                    j = json.loads(base)
                    if isinstance(j, dict):
                        vars_obj2.update(j)
            except Exception:
                pass
            if cid is not None:
                vars_obj2.setdefault('contractId', int(cid))
                filt = vars_obj2.get('filterBy') or {}
                filt['contractId'] = int(cid)
                # default date window: today (UTC/Eastern acceptable)
                try:
                    import datetime as dt
                    today = dt.datetime.utcnow().strftime('%Y-%m-%d')
                except Exception:
                    today = None
                if today:
                    filt.setdefault('date', {'gte': today, 'lte': today})
                vars_obj2['filterBy'] = filt
            if tid is not None:
                vars_obj2.setdefault('tradeId', tid)
            det_raw = await api._gql_post(url, dop, dq, vars_obj2)
            side_raw = None
            if side_q:
                try:
                    side_vars = {'filterBy': {'contractId': vars_obj2.get('contractId')}}
                    d = ((vars_obj2.get('filterBy') or {}).get('date') or {})
                    if isinstance(d, dict) and 'eq' in d:
                        side_vars['filterBy']['date'] = {'eq': d['eq']}
                    side_raw = await api._gql_post(url, side_op, side_q, side_vars)
                except Exception:
                    side_raw = None
            details = api._norm_details_from_gql(det_raw, side_raw)

    # UI fallback if still missing
    if details is None:
        try:
            await api.goto_realtime(os.getenv('CHEDDAR_REALTIME_URL'))
        except Exception:
            pass
        try:
            sym = str(flow.get('symbol') or '').strip().upper()
            if sym:
                try:
                    await api.search_ticker(sym)
                except Exception:
                    pass
            fields = {
                'symbol': sym,
                'strike': str(flow.get('strike') or ''),
                'cp': str(flow.get('cp') or ''),
            }
            idx = await api.find_row_index_by_fields(fields, max_scrolls=30, nth=0)
            if idx is not None and idx >= 0:
                details = await api.collect_details_for_row(idx)
        except Exception:
            pass

    # Build score
    opt_input = build_option_input_from_sources(flow, details)
    scr = calculate_option_score(opt_input)
    return {'flow': flow, 'score': scr, 'details_ok': bool(isinstance(details, dict) and len((details.get('history_table') or [])) > 0)}


async def amain(argv: List[str]) -> int:
    load_dotenv()
    # get discord url
    discord_url = (os.getenv('CHEDDAR_OUT_WEBHOOK_DISCORD', '').strip()
                   or os.getenv('OUT_WEBHOOK_DISCORD', '').strip())
    if not discord_url:
        print('Discord webhook URL not set (CHEDDAR_OUT_WEBHOOK_DISCORD/OUT_WEBHOOK_DISCORD).')
        return 2

    # locate flows file: prefer /Users/easton/logs, fallback repo logs
    candidates = [
        Path('/Users/easton/logs/flow.cheddar.realtime.jsonl'),
        LOG_DIR / 'flow.cheddar.realtime.jsonl',
    ]
    flow_path: Optional[Path] = next((p for p in candidates if p.exists()), None)
    if not flow_path:
        print('No flow.cheddar.realtime.jsonl found in known locations.')
        return 3

    flows = read_last_jsonl(flow_path, 10)
    if not flows:
        print('No flow records parsed from flows file.')
        return 4

    email = os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')
    password = os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')
    if not email or not password:
        print('Missing credentials. Set CHEDDAR_EMAIL/CHEDDAR_PASS or FLOW_EMAIL/FLOW_PASS')
        return 5

    api = CheddarFlowScraper(email=email, password=password, headless=True)
    await api.login()
    # Navigate to realtime to enable network buffers (for resolve_trade_id fallback)
    try:
        await api.goto_realtime(os.getenv('CHEDDAR_REALTIME_URL'))
    except Exception:
        pass
    # Give network tap a brief moment then switch to app.cheddarflow.com origin for GraphQL CORS
    try:
        await asyncio.sleep(1.0)
    except Exception:
        pass
    try:
        await api.page.goto('https://app.cheddarflow.com/', {'waitUntil': 'domcontentloaded'})
    except Exception:
        pass
    sent = 0
    ok_cnt = 0
    try:
        for i, flow in enumerate(flows, start=1):
            try:
                res = await process_one(api, flow)
                ok_cnt += 1 if res.get('details_ok') else 0
                if build_discord_embed and discord_post:
                    payload = build_discord_embed(res)
                    code = discord_post(discord_url, payload)
                    log(f"Discord POST {code} line={i} details_ok={res.get('details_ok')}")
                    sent += 1
                else:
                    print(json.dumps(res, ensure_ascii=False))
            except Exception as e:
                log(f"replay error at idx={i}: {e}")
                continue
    finally:
        try:
            await api.close()
        except Exception:
            pass
    print(json.dumps({'sent': sent, 'details_ok_count': ok_cnt, 'total': len(flows)}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    try:
        rc = asyncio.run(amain(sys.argv))
    except KeyboardInterrupt:
        print('\nInterrupted')
        rc = 130
    sys.exit(rc)
