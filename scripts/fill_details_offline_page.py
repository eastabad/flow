#!/usr/bin/env python3
import os
import sys
import json
import time
import argparse
import base64, gzip, zlib
from pathlib import Path
from typing import Optional, Dict, Any, Tuple, List

try:
    from dotenv import load_dotenv  # type: ignore
except Exception:  # pragma: no cover
    def load_dotenv(*args, **kwargs):
        return None

from cheddarflow import CheddarFlowScraper, LOG_DIR, log
from pool_db import ensure_db, get_undetailed_flows_recent, add_flow_details_row


def _scan_int_contract_id(obj: Any) -> Optional[int]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in ("contractid", "id") and isinstance(v, (int, float)):
                try:
                    return int(v)
                except Exception:
                    pass
            got = _scan_int_contract_id(v)
            if got is not None:
                return got
    elif isinstance(obj, list):
        for it in obj:
            got = _scan_int_contract_id(it)
            if got is not None:
                return got
    return None


def _best_trade_id(obj: Any, ref: Dict[str, Any]) -> Optional[str]:
    cand = None
    def score(tr: Dict[str, Any]) -> int:
        s = 0
        try:
            fp = ref.get('fill_price'); tp = tr.get('price')
            if fp is not None and tp is not None:
                if abs(float(tp) - float(fp)) <= 0.05 * (float(fp) or 1.0):
                    s += 3
            fs = ref.get('contracts'); ts = tr.get('size')
            if fs and ts and int(fs) == int(ts):
                s += 2
            pr = ref.get('premium'); pp = tr.get('premium')
            if pr and pp and int(pr) == int(pp):
                s += 1
        except Exception:
            pass
        return s
    def visit(o: Any):
        nonlocal cand
        if isinstance(o, dict):
            if ('id' in o) and isinstance(o.get('id'), str):
                if ('size' in o) or ('price' in o) or ('premium' in o):
                    if (cand is None) or (score(o) > score(cand)):
                        cand = o
            for v in o.values():
                visit(v)
        elif isinstance(o, list):
            for it in o:
                visit(it)
    visit(obj)
    return (cand or {}).get('id') if cand else None


async def _resolve_contract_id(sc: CheddarFlowScraper, gql_url: str, symbol: str, strike: Optional[float], cp: str, expiration: str) -> Optional[int]:
    q = os.getenv('CHEDDAR_GQL_CONTRACT_QUERY', '').strip()
    op = os.getenv('CHEDDAR_GQL_CONTRACT_OPERATION', '').strip() or None
    if not (gql_url and q):
        return None
    try:
        s_int = int(round(float(strike))) if strike is not None else None
    except Exception:
        s_int = None
    vars_obj = {
        'symbol': str(symbol or '').upper(),
        'strike': s_int if s_int is not None else strike,
        'cp': (str(cp or '').upper() if str(cp or '').upper() in ('C','P','CALL','PUT') else str(cp or '').upper()),
        'expiration': str(expiration or ''),
    }
    try:
        base = os.getenv('CHEDDAR_GQL_VARS_JSON', '').strip()
        if base:
            j = json.loads(base)
            if isinstance(j, dict):
                for k, v in vars_obj.items():
                    j.setdefault(k, v)
                vars_obj = j
    except Exception:
        pass
    out = await sc._gql_post(gql_url, op, q, vars_obj)
    return _scan_int_contract_id(out or {})


async def _resolve_ids_via_feed(sc: CheddarFlowScraper, gql_url: str, symbol: str, ref_flow: Dict[str, Any]) -> Tuple[Optional[int], Optional[str]]:
    feed_q = os.getenv('CHEDDAR_GQL_FEED_QUERY', '').strip()
    feed_op = os.getenv('CHEDDAR_GQL_FEED_OPERATION', '').strip() or 'GetOptionsFeed'
    if not feed_q:
        # 回退：尝试从最近捕获日志取一份 feed 查询（非必须）
        try:
            p = (Path(os.getenv('LOG_DIR','logs'))/ 'graphql-captures.jsonl').expanduser()
            if p.exists():
                lines = p.read_text(encoding='utf-8', errors='ignore').splitlines()
                for ln in reversed(lines[-500:]):
                    try:
                        outer = json.loads(ln); inner = json.loads(outer.get('body') or '{}')
                        if inner.get('operationName') == 'GetOptionsFeed' and inner.get('query'):
                            feed_q = inner['query']; feed_op = inner.get('operationName') or feed_op; break
                    except Exception:
                        continue
        except Exception:
            pass
    if not (gql_url and feed_q):
        return None, None
    vars_obj = {
        'filterBy': {'symbolSearch': str(symbol or '').upper()},
        'limit': 200,
        'offset': 0,
        'sortBy': None,
    }
    try:
        base = os.getenv('CHEDDAR_GQL_VARS_JSON', '').strip()
        if base:
            j = json.loads(base)
            if isinstance(j, dict):
                for k, v in vars_obj.items():
                    j.setdefault(k, v)
                vars_obj = j
    except Exception:
        pass
    out = await sc._gql_post(gql_url, feed_op, feed_q, vars_obj)
    if not isinstance(out, dict):
        return None, None
    try:
        data = out.get('data') or {}
        of = (data.get('optionsFeed') or {})
        trades = of.get('trades') or {}
        raw = trades.get('raw')
        if not (isinstance(raw, str) and len(raw) > 8):
            return None, None
        blob = base64.b64decode(raw)
        try:
            txt = gzip.decompress(blob).decode('utf-8', 'ignore')
        except Exception:
            try:
                txt = zlib.decompress(blob, -zlib.MAX_WBITS).decode('utf-8', 'ignore')
            except Exception:
                txt = blob.decode('utf-8', 'ignore')
        arr = json.loads(txt)
        best = None
        def score(tr: Dict[str, Any]) -> int:
            s = 0
            try:
                fp = ref_flow.get('fill_price'); tp = tr.get('price')
                if fp is not None and tp is not None:
                    if abs(float(tp) - float(fp)) <= 0.05 * (float(fp) or 1.0):
                        s += 3
                fs = ref_flow.get('contracts'); ts = tr.get('size')
                if fs and ts and int(fs) == int(ts): s += 2
                pr = ref_flow.get('premium'); pp = tr.get('premium')
                if pr and pp and int(pr) == int(pp): s += 1
            except Exception:
                pass
            return s
        for tr in (arr or []):
            if isinstance(tr, dict) and ('id' in tr) and ('contractId' in tr):
                if (best is None) or (score(tr) > score(best)):
                    best = tr
        if best:
            try: cid = int(best.get('contractId'))
            except Exception: cid = None
            tid = str(best.get('id')) if best.get('id') is not None else None
            return cid, tid
    except Exception:
        pass
    return None, None


async def amain(argv: List[str]) -> int:
    load_dotenv()
    email = os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')
    password = os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')
    if not email or not password:
        print('Missing credentials. Set CHEDDAR_EMAIL/CHEDDAR_PASS or FLOW_EMAIL/FLOW_PASS')
        return 2
    headless = (os.getenv('HEADLESS','1').strip() == '1')

    db_path = (Path(os.getenv('LOG_DIR','logs')).expanduser().resolve() / 'pool.db')
    conn = ensure_db(db_path)

    parser = argparse.ArgumentParser(description='Fill details via GraphQL using page context fetch (bypass CF), no UI scraping.')
    parser.add_argument('--hours', type=float, default=24)
    parser.add_argument('--limit', type=int, default=100)
    args = parser.parse_args(argv[1:])

    minutes = max(1, int(round(float(args.hours) * 60)))

    # 先检查是否有待处理的数据，没有则无需启动浏览器
    batch = get_undetailed_flows_recent(conn, minutes=minutes, limit=args.limit, source_only=None)
    if not batch:
        log(f'No undetailed flows in the last {minutes} minutes.')
        return 0

    # 优先使用系统 Chrome，避免本地 pyppeteer Chromium 在 macOS 上被隔离的问题
    try:
        sys_chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        if os.path.exists(sys_chrome):
            os.environ['CHROME_EXECUTABLE'] = sys_chrome
    except Exception:
        pass

    # 复用已成功登录的 token 配置目录，提升稳定性
    sc = CheddarFlowScraper(email=email, password=password, headless=headless, user_data_dir=str((LOG_DIR / 'chrome-profile-token').resolve()))
    await sc.login()
    try:
        try:
            await sc.goto_realtime(os.getenv('CHEDDAR_REALTIME_URL'))
        except Exception:
            pass

        gql_url = os.getenv('CHEDDAR_GQL_URL', 'https://app.cheddarflow.com/api').strip()

        log(f'Start offline-page fill: window={minutes}m limit={args.limit} gql={gql_url}')

        ok_cnt = 0
        err_cnt = 0

        for row in batch:
            symbol = str(row.get('symbol') or '').upper()
            expiration = str(row.get('expiration') or '')
            strike = row.get('strike')
            observed_at = row.get('observed_at')
            # cp from extras
            cp_val = ''
            try:
                ej = row.get('extras')
                if isinstance(ej, str) and ej.strip():
                    cp_val = (json.loads(ej) or {}).get('cp') or ''
            except Exception:
                cp_val = ''
            cp_val = str(cp_val or '').upper()

            # 1) resolve IDs
            cid = await _resolve_contract_id(sc, gql_url, symbol, float(strike) if strike not in (None, '') else None, cp_val, expiration)
            tid = None
            if cid is None:
                ref_flow_feed = {
                    'observed_at': observed_at,
                    'side': row.get('side'),
                    'fill_price': row.get('fill_price'),
                    'contracts': row.get('contracts'),
                    'premium': row.get('premium'),
                }
                cid2, tid2 = await _resolve_ids_via_feed(sc, gql_url, symbol, ref_flow_feed)
                if cid is None and cid2 is not None: cid = cid2
                if tid is None and tid2 is not None: tid = tid2

            # 2) fetch details
            details = None
            dq = os.getenv('CHEDDAR_GQL_QUERY', '').strip()
            dop = os.getenv('CHEDDAR_GQL_OPERATION', '').strip() or None
            if dq and (cid is not None or tid is not None):
                vars_obj = {}
                try:
                    base = os.getenv('CHEDDAR_GQL_VARS_JSON', '').strip()
                    if base:
                        j = json.loads(base)
                        if isinstance(j, dict):
                            vars_obj.update(j)
                except Exception:
                    pass
                if cid is not None:
                    vars_obj.setdefault('contractId', int(cid))
                    filt = vars_obj.get('filterBy') or {}
                    filt['contractId'] = int(cid)
                    day = (observed_at[:10] if isinstance(observed_at, str) and len(observed_at) >= 10 else None)
                    if day:
                        if 'date' not in filt:
                            filt['date'] = {'gte': day, 'lte': day}
                    vars_obj['filterBy'] = filt
                if tid is not None:
                    vars_obj.setdefault('tradeId', tid)
                main = await sc._gql_post(gql_url, dop, dq, vars_obj)
                side_q = (os.getenv('CHEDDAR_GQL_SIDE_QUERY', '').strip() or os.getenv('CHEDDAR_GQL_SIDE_DIST_QUERY', '').strip())
                side_op = (os.getenv('CHEDDAR_GQL_SIDE_OPERATION', '').strip() or os.getenv('CHEDDAR_GQL_SIDE_DIST_OPERATION', '').strip() or None)
                side = None
                if side_q and cid is not None:
                    try:
                        d = (vars_obj.get('filterBy') or {}).get('date')
                        eqd = d.get('eq') if isinstance(d, dict) else None
                        side_vars = {'filterBy': {'contractId': int(cid)}}
                        if eqd: side_vars['filterBy']['date'] = {'eq': eqd}
                        side = await sc._gql_post(gql_url, side_op, side_q, side_vars)
                    except Exception:
                        side = None
                details = sc._norm_details_from_gql(main, side) if isinstance(main, dict) else None

            status = 'ok' if isinstance(details, dict) and details else 'err'
            if status == 'ok':
                try:
                    if 'source' not in details:
                        details = {**details, 'source': 'api-offline'}
                except Exception:
                    pass
                add_flow_details_row(conn, int(row['id']), row['observed_at'], symbol, expiration, row.get('strike'), '', 'ok', (details or {}), None)
                ok_cnt += 1
            else:
                add_flow_details_row(conn, int(row['id']), row['observed_at'], symbol, expiration, row.get('strike'), '', 'err', None, 'api_offline_fail')
                err_cnt += 1

            # 轻微限速，避免突发限流
            time.sleep(0.05)

        log(f'Offline-page fill done: ok={ok_cnt} err={err_cnt} total={ok_cnt+err_cnt}')
        return 0
    finally:
        try:
            await sc.close()
        except Exception:
            pass


if __name__ == '__main__':
    import asyncio
    try:
        rc = asyncio.run(amain(sys.argv))
    except KeyboardInterrupt:
        print('\nInterrupted by user')
        rc = 130
    sys.exit(rc)
