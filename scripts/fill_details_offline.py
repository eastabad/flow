#!/usr/bin/env python3
import os
import sys
import json
import time
import argparse
from pathlib import Path
from typing import Optional, Dict, Any, Tuple, List
import datetime as dt
import base64
import gzip
import zlib

# dotenv 可选
try:
    from dotenv import load_dotenv  # type: ignore
except Exception:  # pragma: no cover
    def load_dotenv(*args, **kwargs):
        return None

# 仅使用 DB 模块，不引入浏览器依赖
from pool_db import ensure_db, get_undetailed_flows_recent, add_flow_details_row

LOG_DIR = Path(os.getenv("LOG_DIR", "logs")).expanduser().resolve()


def log(msg: str) -> None:
    ts = dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:-3]
    print(f"[{ts}] {msg}")


def _read_json_file(p: Path) -> Optional[dict]:
    try:
        if p.exists():
            return json.loads(p.read_text(encoding='utf-8'))
    except Exception:
        return None
    return None


def _gql_headers() -> Dict[str, str]:
    # 模拟真实浏览器请求头，增加通过率（Cloudflare/源站有时会校验这些头）
    h = {
        "Content-Type": "application/json",
        "Accept": "*/*",
        "Accept-Language": os.getenv('ACCEPT_LANGUAGE', 'zh-CN,zh;q=0.9,en;q=0.8'),
        "Accept-Encoding": os.getenv('ACCEPT_ENCODING', 'gzip, deflate, br, zstd'),
        "User-Agent": os.getenv('BROWSER_UA', "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"),
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-site",
        "Sec-Fetch-Dest": "empty",
        "Sec-Ch-Ua": os.getenv('SEC_CH_UA', '"Google Chrome";v="141", "Not;A=Brand";v="8", "Chromium";v="141"'),
        "Sec-Ch-Ua-Platform": os.getenv('SEC_CH_UA_PLATFORM', '"macOS"'),
        "Sec-Ch-Ua-Mobile": os.getenv('SEC_CH_UA_MOBILE', '?0'),
        # 一些后端对 Cookie/Bearer 模式会校验来源头，模拟浏览器来源
        "Origin": os.getenv('GQL_ORIGIN', 'https://dash.cheddarflow.com'),
        "Referer": os.getenv('GQL_REFERER', 'https://dash.cheddarflow.com/'),
    }
    bearer = os.getenv('CHEDDAR_BEARER', '').strip()
    cookie = os.getenv('CHEDDAR_COOKIE', '').strip()
    if bearer:
        h["Authorization"] = f"Bearer {bearer}"
    if cookie:
        h["Cookie"] = cookie
    return h


def _post_json(url: str, payload: dict, timeout: float = 20.0) -> Tuple[int, str]:
    from urllib import request as urlrequest
    data = json.dumps(payload).encode('utf-8')
    req = urlrequest.Request(url, data=data, headers=_gql_headers(), method='POST')
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            code = getattr(resp, 'status', None) or getattr(resp, 'code', None)
            body = resp.read().decode('utf-8', errors='ignore')
            return int(code or 0), body
    except Exception as e:
        return 0, str(e)


def _gql_post(url: str, operation: Optional[str], query: str, variables: Dict[str, Any], retries: int = 3, backoff: float = 0.3) -> Optional[dict]:
    payload = {
        "operationName": operation if operation else None,
        "query": query,
        "variables": variables or {},
    }
    last_err = None
    for i in range(max(1, retries)):
        code, body = _post_json(url, payload)
        if code >= 200 and code < 300:
            try:
                return json.loads(body)
            except Exception as je:
                last_err = je
        # 小退避
        try:
            time.sleep(backoff * (i + 1))
        except Exception:
            pass
        last_err = body
    log(f"gql_post failed code={code} err={last_err}")
    return None


def _scan_int_contract_id(obj: Any) -> Optional[int]:
    # 仿照 cheddarflow.resolve_contract_id 中的扫描逻辑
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
    # 与 cheddarflow.resolve_trade_id 的思想一致，做打分匹配
    cand = None
    def score(tr: Dict[str, Any]) -> int:
        s = 0
        try:
            # 价格相对误差 5%
            fp = ref.get('fill_price')
            tp = tr.get('price')
            if fp is not None and tp is not None:
                if abs(float(tp) - float(fp)) <= 0.05 * (float(fp) or 1.0):
                    s += 3
            fs = ref.get('contracts')
            ts = tr.get('size')
            if fs and ts and int(fs) == int(ts):
                s += 2
            pr = ref.get('premium')
            pp = tr.get('premium')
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


def resolve_contract_id_offline(gql_url: str, symbol: str, strike: Optional[float], cp: str, expiration: str) -> Optional[int]:
    q = os.getenv('CHEDDAR_GQL_CONTRACT_QUERY', '').strip()
    op = os.getenv('CHEDDAR_GQL_CONTRACT_OPERATION', '').strip() or None
    if not (gql_url and q):
        return None
    # strike 尽量用 int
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
    # 合并可选变量模板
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
    out = _gql_post(gql_url, op, q, vars_obj)
    return _scan_int_contract_id(out or {})


def resolve_trade_id_offline(gql_url: str, contract_id: Optional[int], flow: Dict[str, Any]) -> Optional[str]:
    q = os.getenv('CHEDDAR_GQL_TRADE_QUERY', '').strip()
    op = os.getenv('CHEDDAR_GQL_TRADE_OPERATION', '').strip() or None
    if not (gql_url and q):
        return None
    # 时间窗选用 flow.observed_at 的日期（UTC）
    day = None
    try:
        obs = str(flow.get('observed_at') or '')
        if obs and len(obs) >= 10:
            day = obs[:10]
    except Exception:
        day = None
    vars_obj = {
        'contractId': int(contract_id) if contract_id is not None else None,
        'date_from': day,
        'date_to': day,
        'side': str(flow.get('side') or flow.get('bs') or ''),
        'price': flow.get('fill_price'),
        'size': flow.get('contracts'),
        'premium': flow.get('premium'),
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
    out = _gql_post(gql_url, op, q, vars_obj)
    return _best_trade_id(out or {}, flow)


def resolve_ids_via_feed(gql_url: str, symbol: str, flow: Dict[str, Any]) -> Tuple[Optional[int], Optional[str]]:
    """通过 optionsFeed 的 trades.raw 解码，按价格/数量等规则匹配，返回(contractId, tradeId)。"""
    # 优先使用环境中的 feed 查询；否则尝试从日志捕获
    feed_q = os.getenv('CHEDDAR_GQL_FEED_QUERY', '').strip()
    feed_op = os.getenv('CHEDDAR_GQL_FEED_OPERATION', '').strip() or 'GetOptionsFeed'
    if not feed_q:
        q2, op2 = _read_last_feed_query_from_logs()
        if q2:
            feed_q = q2
            feed_op = op2 or feed_op
    if not (gql_url and feed_q):
        return None, None
    # 构造最小变量集（按 symbolSearch 筛选当前标的）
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
                # 仅在缺失时补齐
                for k, v in vars_obj.items():
                    j.setdefault(k, v)
                vars_obj = j
    except Exception:
        pass
    out = _gql_post(gql_url, feed_op, feed_q, vars_obj)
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
        # 评分函数
        def score(tr: Dict[str, Any]) -> int:
            s = 0
            try:
                fp = flow.get('fill_price')
                tp = tr.get('price')
                if fp is not None and tp is not None:
                    if abs(float(tp) - float(fp)) <= 0.05 * (float(fp) or 1.0):
                        s += 3
                fs = flow.get('contracts')
                ts = tr.get('size')
                if fs and ts and int(fs) == int(ts):
                    s += 2
                pr = flow.get('premium')
                pp = tr.get('premium')
                if pr and pp and int(pr) == int(pp):
                    s += 1
            except Exception:
                pass
            return s
        best = None
        for tr in (arr or []):
            if not isinstance(tr, dict):
                continue
            # 要求至少包含 id 和 contractId
            if 'id' in tr and 'contractId' in tr:
                if (best is None) or (score(tr) > score(best)):
                    best = tr
        if best:
            try:
                cid = int(best.get('contractId'))
            except Exception:
                cid = None
            tid = str(best.get('id')) if best.get('id') is not None else None
            return cid, tid
    except Exception:
        return None, None
    return None, None


def _norm_details_from_gql(data: Optional[dict], side_dist: Optional[dict] = None) -> Optional[dict]:
    """归一化 GraphQL 响应为 UI 风格结构: {header, history_table: [...], trade: {...}}"""
    try:
        if not isinstance(data, dict):
            return None
        root = data.get('data') or data
        # 历史表 from optionsContractActivity.edges
        hist_edges = (((root.get('optionsContractActivity') or {}).get('edges')) if isinstance(root, dict) else None) or []
        history_table: List[Dict[str, str]] = []
        for e in hist_edges:
            node = (e or {}).get('node') or {}
            if not isinstance(node, dict):
                continue
            try:
                iso = str(((node.get('interval') or {}).get('value')) or '')
                # MM/DD/YY 格式
                dstr = ''
                if iso:
                    try:
                        # 处理末尾 Z
                        if iso.endswith('Z'):
                            iso2 = iso.replace('Z', '+00:00')
                        else:
                            iso2 = iso
                        dtm = dt.datetime.fromisoformat(iso2)
                        dstr = dtm.strftime('%m/%d/%y')
                    except Exception:
                        dstr = iso
                row = {
                    'date': dstr,
                    'volume': str(node.get('volume') or ''),
                    'oi': str(node.get('openInt') or ''),
                    'oi_delta': '',
                    'close': str(((node.get('close') or {}).get('delimited')) or ((node.get('close') or {}).get('value') or '')),
                    'iv': str(node.get('ivol') or ''),
                }
                history_table.append(row)
            except Exception:
                continue
        # 计算 OI delta
        try:
            prev = None
            for i, r in enumerate(history_table):
                try:
                    oi = int(str(r.get('oi') or '0').replace(',', ''))
                except Exception:
                    oi = 0
                if i == 0:
                    r['oi_delta'] = f"{0:+d}"
                else:
                    try:
                        p = int(str(prev or '0').replace(',', ''))
                    except Exception:
                        p = 0
                    r['oi_delta'] = f"{oi - p:+d}"
                prev = r.get('oi')
        except Exception:
            pass
        # 交易分布 from side_dist (OptionsSidePremiumRatioDistribs)
        trade: Dict[str, Dict[str, str]] = {}
        if isinstance(side_dist, dict):
            sd = (side_dist.get('data') or side_dist)
            arr = (sd.get('optionsSidePremiumRatioDistribs') or [])
            total = 0
            mapped = {}
            for it in arr or []:
                side = str(it.get('side') or '').lower()
                prem = (it.get('premium') or {}).get('value')
                try:
                    val = int(prem or 0)
                except Exception:
                    val = 0
                mapped[side] = mapped.get(side, 0) + val
                total += val
            def pct(v):
                try:
                    return f"{(100.0*float(v)/float(total)):.0f}%" if total>0 else "0%"
                except Exception:
                    return "0%"
            trade = {
                'ask':   {'amount': f"${mapped.get('ask',0):,}",   'percent': pct(mapped.get('ask',0))},
                'bid':   {'amount': f"${mapped.get('bid',0):,}",   'percent': pct(mapped.get('bid',0))},
                'above': {'amount': f"${mapped.get('above',0):,}", 'percent': pct(mapped.get('above',0))},
                'below': {'amount': f"${mapped.get('below',0):,}", 'percent': pct(mapped.get('below',0))},
                'mid':   {'amount': f"${mapped.get('mid',0):,}",   'percent': pct(mapped.get('mid',0))},
            }
        else:
            # 兼容 optionsTrade 汇总
            ot = (root.get('optionsTrade') or {}) if isinstance(root, dict) else {}
            if isinstance(ot, dict):
                def box(name):
                    v = (ot.get(name) or {}).get('delimited')
                    return {'amount': str(v or '$0'), 'percent': ''}
                trade = {
                    'ask': box('ask'), 'bid': box('bid'), 'above': box('above'), 'below': box('below'), 'mid': box('mid')
                }
        details = {
            'header': '',
            'history_table': history_table,
            'trade': trade,
        }
        return details
    except Exception:
        return None


def _guess_gql_url() -> Optional[str]:
    # 优先环境变量，其次 logs/last-graphql-request.json 中的 url
    u = os.getenv('CHEDDAR_GQL_URL', '').strip()
    if u:
        return u
    j = _read_json_file(LOG_DIR / 'last-graphql-request.json')
    try:
        url = str((j or {}).get('url') or '').strip()
        return url or None
    except Exception:
        return None


def _read_last_feed_query_from_logs() -> Tuple[Optional[str], Optional[str]]:
    """从 graphql-captures.jsonl 中读取最近一次 GetOptionsFeed 的 query 文本和 operationName。
    返回 (query, operationName)。若未找到，返回 (None, None)。"""
    p = LOG_DIR / 'graphql-captures.jsonl'
    if not p.exists():
        return None, None
    try:
        lines = p.read_text(encoding='utf-8', errors='ignore').splitlines()
    except Exception:
        return None, None
    for ln in reversed(lines[-500:]):  # 只扫描最后 500 行以提速
        ln = ln.strip()
        if not ln:
            continue
        try:
            import json as _json
            outer = _json.loads(ln)
            body = outer.get('body')
            if not body:
                continue
            inner = _json.loads(body)
            if str(inner.get('operationName') or '').strip() == 'GetOptionsFeed':
                q = inner.get('query')
                op = inner.get('operationName')
                if q and isinstance(q, str):
                    return q, op
        except Exception:
            continue
    return None, None


def _merge_vars(base: Dict[str, Any], extra_env_json: str) -> Dict[str, Any]:
    out = dict(base or {})
    try:
        if extra_env_json:
            j = json.loads(extra_env_json)
            if isinstance(j, dict):
                for k, v in j.items():
                    out.setdefault(k, v)
    except Exception:
        pass
    return out


def build_details_vars(contract_id: Optional[int], trade_id: Optional[str], observed_at: Optional[str]) -> Dict[str, Any]:
    vars_obj = {}
    vars_obj = _merge_vars(vars_obj, os.getenv('CHEDDAR_GQL_VARS_JSON', '').strip())
    if contract_id is not None:
        vars_obj.setdefault('contractId', int(contract_id))
        filt = vars_obj.get('filterBy') or {}
        filt['contractId'] = int(contract_id)
        # 日期窗口：使用 observed_at 的 UTC 日期
        day = (observed_at[:10] if isinstance(observed_at, str) and len(observed_at) >= 10 else None)
        if day:
            # 允许 eq 型或 gte/lte 型，优先 eq
            if 'date' not in filt:
                filt['date'] = {'gte': day, 'lte': day}
        vars_obj['filterBy'] = filt
    if trade_id is not None:
        vars_obj.setdefault('tradeId', trade_id)
    return vars_obj


def fetch_details_offline(gql_url: str, contract_id: Optional[int], trade_id: Optional[str], observed_at: Optional[str]) -> Optional[dict]:
    dq = os.getenv('CHEDDAR_GQL_QUERY', '').strip()
    dop = os.getenv('CHEDDAR_GQL_OPERATION', '').strip() or None
    if not (gql_url and dq and (contract_id is not None or trade_id is not None)):
        return None
    vars_obj = build_details_vars(contract_id, trade_id, observed_at)
    # 主查询带短退避
    main = _gql_post(gql_url, dop, dq, vars_obj, retries=3, backoff=0.3)
    # 侧分布查询（支持两组环境名）
    side_q = (os.getenv('CHEDDAR_GQL_SIDE_QUERY', '').strip() or os.getenv('CHEDDAR_GQL_SIDE_DIST_QUERY', '').strip())
    side_op = (os.getenv('CHEDDAR_GQL_SIDE_OPERATION', '').strip() or os.getenv('CHEDDAR_GQL_SIDE_DIST_OPERATION', '').strip() or None)
    side = None
    if side_q and contract_id is not None:
        try:
            # 尝试从 vars_obj 提取 eq 日期，否则忽略
            date_eq = None
            d = (vars_obj.get('filterBy') or {}).get('date')
            if isinstance(d, dict) and 'eq' in d:
                date_eq = d.get('eq')
            side_vars = {'filterBy': {'contractId': int(contract_id)}}
            if date_eq:
                side_vars['filterBy']['date'] = {'eq': date_eq}
            side = _gql_post(gql_url, side_op, side_q, side_vars, retries=2, backoff=0.3)
        except Exception:
            side = None
    if isinstance(main, dict):
        det = _norm_details_from_gql(main, side if isinstance(side, dict) else None)
        if det:
            return det
        return main
    return None


def process_flow_row(gql_url: str, row: Dict[str, Any]) -> Tuple[str, Optional[dict], Optional[str]]:
    # 返回 (status, details_dict_or_none, error_message)
    symbol = str(row.get('symbol') or '').upper()
    expiration = str(row.get('expiration') or '')
    strike = row.get('strike')
    observed_at = row.get('observed_at')
    # 从 extras 取 cp
    cp_val = ''
    try:
        ej = row.get('extras')
        if isinstance(ej, str) and ej.strip():
            cp_val = (json.loads(ej) or {}).get('cp') or ''
    except Exception:
        cp_val = ''
    cp_val = str(cp_val or '').upper()

    # 合约 ID 优先：若缺失则回退到 optionsFeed 原始数据解码
    cid = resolve_contract_id_offline(gql_url, symbol, float(strike) if strike not in (None, '') else None, cp_val, expiration)
    tid = None

    if cid is None:
        # 离线回退：通过 optionsFeed 原始数据解码尝试推断 (contractId, tradeId)
        try:
            ref_flow_feed = {
                'observed_at': observed_at,
                'side': row.get('side'),
                'fill_price': row.get('fill_price'),
                'contracts': row.get('contracts'),
                'premium': row.get('premium'),
            }
            cid2, tid2 = resolve_ids_via_feed(gql_url, symbol, ref_flow_feed)
            if cid is None and cid2 is not None:
                cid = cid2
            if tid is None and tid2 is not None:
                tid = tid2
        except Exception:
            pass

    # 可选 tradeId 解析（依赖提供 trade 列表查询）；若 feed 已拿到 tid，可跳过
    if tid is None and cid is not None:
        try:
            ref_flow = {
                'observed_at': observed_at,
                'side': row.get('side'),
                'fill_price': row.get('fill_price'),
                'contracts': row.get('contracts'),
                'premium': row.get('premium'),
            }
            tid = resolve_trade_id_offline(gql_url, cid, ref_flow)
        except Exception:
            tid = None

    # 获取详情
    details = fetch_details_offline(gql_url, cid, tid, observed_at)
    if isinstance(details, dict) and details:
        # 打上离线来源标记
        try:
            if 'source' not in details:
                details = {**details, 'source': 'api-offline'}
        except Exception:
            pass
        return 'ok', details, None
    return 'err', None, 'api_offline_fail'


def amain(argv: List[str]) -> int:
    load_dotenv()

    parser = argparse.ArgumentParser(description='Fill details offline via GraphQL (no browser).')
    parser.add_argument('--minutes', type=int, default=None, help='Recent minutes window to process (default: 60 if --hours not set)')
    parser.add_argument('--hours', type=float, default=None, help='Recent hours window to process')
    parser.add_argument('--limit', type=int, default=100, help='Max undetailed rows to process in this run')
    parser.add_argument('--db', type=str, default=str(LOG_DIR / 'pool.db'), help='Path to pool.db')
    args = parser.parse_args(argv[1:])

    minutes = args.minutes
    if minutes is None:
        if args.hours is not None:
            try:
                minutes = max(1, int(round(float(args.hours) * 60)))
            except Exception:
                minutes = 60
        else:
            minutes = 60

    db_path = Path(args.db)
    conn = ensure_db(db_path)

    gql_url = _guess_gql_url()
    if not gql_url:
        print('Missing CHEDDAR_GQL_URL (and no last-graphql-request.json url). Set CHEDDAR_GQL_URL=...')
        return 2

    # 拉取最近窗口内未补全详情的 flow
    batch = get_undetailed_flows_recent(conn, minutes=minutes, limit=args.limit, source_only=None)
    if not batch:
        log(f'No undetailed flows in the last {minutes} minutes.')
        return 0

    log(f'Start offline fill: window={minutes}m limit={args.limit} gql={gql_url}')

    ok_cnt = 0
    err_cnt = 0
    for row in batch:
        try:
            status, details, err = process_flow_row(gql_url, row)
            if status == 'ok':
                add_flow_details_row(conn, int(row['id']), row['observed_at'], str(row.get('symbol') or ''), str(row.get('expiration') or ''), row.get('strike'), '', 'ok', (details or {}), None)
                ok_cnt += 1
            else:
                add_flow_details_row(conn, int(row['id']), row['observed_at'], str(row.get('symbol') or ''), str(row.get('expiration') or ''), row.get('strike'), '', 'err', None, err or 'api_offline_fail')
                err_cnt += 1
        except Exception as e:
            try:
                add_flow_details_row(conn, int(row['id']), row['observed_at'], str(row.get('symbol') or ''), str(row.get('expiration') or ''), row.get('strike'), '', 'err', None, f'exception: {e}')
            except Exception:
                pass
            err_cnt += 1
        # 轻微限速，避免突发
        try:
            time.sleep(0.05)
        except Exception:
            pass

    log(f'Offline fill done: ok={ok_cnt} err={err_cnt} total={ok_cnt+err_cnt}')
    return 0


if __name__ == '__main__':
    try:
        rc = amain(sys.argv)
    except KeyboardInterrupt:
        print('\nInterrupted by user')
        rc = 130
    sys.exit(rc)
