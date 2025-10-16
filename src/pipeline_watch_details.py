#!/usr/bin/env python3
import os
import sys
import asyncio
import json
from pathlib import Path
from typing import Optional

# dotenv optional
try:
    from dotenv import load_dotenv  # type: ignore
except Exception:  # pragma: no cover
    def load_dotenv(*args, **kwargs):
        return None

from cheddarflow import CheddarFlowScraper, LOG_DIR, log
from option_scoring import build_option_input_from_sources, calculate_option_score
from score_filter import evaluate, load_config as load_score_cfg
from db_router import ensure_db, add_flow_entry, add_flow_details, add_flow_scored

# Simple HTTP post for Discord
from urllib import request as urlrequest
from env_config import validate_required


def _discord_post(url: str, payload: dict, timeout: float = 10.0) -> int:
    data = json.dumps(payload).encode('utf-8')
    req = urlrequest.Request(url, data=data, headers={"Content-Type": "application/json", "User-Agent": "curl/8.0.1"})
    with urlrequest.urlopen(req, timeout=timeout) as resp:
        code = getattr(resp, 'status', None) or getattr(resp, 'code', None)
        _ = resp.read()
        return int(code or 0)


async def details_worker(queue: asyncio.Queue, discord_url: Optional[str], scoring_cfg_path: Path, db_path: Path):
    """Single consumer worker: FIFO consume flow -> store -> API details -> score -> filter -> discord.
    """
    # Prepare DB
    conn = ensure_db(db_path)
    # Load scoring cfg (hot reload simple)
    score_cfg = None
    score_mtime = None

    # Debug counters for details normalization
    details_cnt_ok = 0
    details_cnt_empty = 0
    details_cnt_total = 0

    # Create a scraper for API fetch (login for cookies) – headless OK
    headless = os.getenv('HEADLESS', '1').strip() == '1'
    email = os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')
    password = os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')
    if not email or not password:
        log('details_worker: Missing credentials. Set CHEDDAR_EMAIL/CHEDDAR_PASS or FLOW_EMAIL/FLOW_PASS')
        return
    # Use a separate Chrome profile (or ephemeral) for the details worker to prevent profile locking
    worker_profile = str((LOG_DIR / 'chrome-profile-worker').resolve())
    api = CheddarFlowScraper(email=email, password=password, headless=headless, user_data_dir=worker_profile)
    await api.login()  # login to own context; no need to navigate

    try:
        while True:
            flow = await queue.get()
            try:
                # Store to DB first
                try:
                    rid = add_flow_entry(conn, flow, source='pipeline')
                    try:
                        if isinstance(rid, int):
                            flow['_pg_id'] = rid
                    except Exception:
                        pass
                except Exception:
                    pass

                # Try API-first details
                details = None
                try:
                    details_raw = await api.fetch_details_via_api(str(flow.get('symbol')), float(flow.get('strike') or 0), str(flow.get('cp') or ''), str(flow.get('expiration') or ''))
                    # normalize if it's a GraphQL structure
                    if isinstance(details_raw, dict):
                        details = api._norm_details_from_gql(details_raw)
                    else:
                        details = details_raw
                except Exception:
                    details = None
                if details is None:
                    # Auto-resolve IDs then call configured details GQL (GetOptionsContractDetails)
                    try:
                        cid = await api.resolve_contract_id(str(flow.get('symbol')), float(flow.get('strike') or 0), str(flow.get('cp') or ''), str(flow.get('expiration') or ''))
                    except Exception:
                        cid = None
                    tid = None
                    if cid is not None:
                        try:
                            tid = await api.resolve_trade_id(cid, flow)
                        except Exception:
                            tid = None
                    url = os.getenv('CHEDDAR_GQL_URL', '').strip()
                    dq = os.getenv('CHEDDAR_GQL_QUERY', '').strip()
                    dop = os.getenv('CHEDDAR_GQL_OPERATION', '').strip() or None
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
                            # default date window: today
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
                        details_raw = await api._gql_post(url, dop, dq, vars_obj2)
                        # Optionally also fetch side distribution if configured
                        side_q = os.getenv('CHEDDAR_GQL_SIDE_DIST_QUERY', '').strip()
                        side_op = os.getenv('CHEDDAR_GQL_SIDE_DIST_OPERATION', '').strip() or None
                        side_raw = None
                        if side_q:
                            try:
                                side_vars = {'filterBy': {'contractId': vars_obj2.get('contractId')}}
                                # add eq date if available
                                try:
                                    d = ((vars_obj2.get('filterBy') or {}).get('date') or {})
                                    if isinstance(d, dict):
                                        if 'eq' in d: side_vars['filterBy']['date'] = {'eq': d['eq']}
                                except Exception:
                                    pass
                                side_raw = await api._gql_post(url, side_op, side_q, side_vars)
                            except Exception:
                                side_raw = None
                        details = api._norm_details_from_gql(details_raw, side_raw)
                
                # UI fallback: if API paths failed, try locating the row and scraping the details overlay
                if details is None:
                    try:
                        ui_fallback = os.getenv('CHEDDAR_DETAILS_UI_FALLBACK', '1').strip() == '1'
                    except Exception:
                        ui_fallback = True
                    if ui_fallback:
                        try:
                            # ensure we are on realtime page for the worker browser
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
                            # Build match fields and search window
                            fields = {
                                'symbol': sym,
                                'strike': str(flow.get('strike') or ''),
                                'cp': str(flow.get('cp') or ''),
                            }
                            try:
                                details_scrolls = int(os.getenv('WORKER_DETAILS_SCROLLS', '120'))
                            except Exception:
                                details_scrolls = 120
                            idx = await api.find_row_index_by_fields(fields, max_scrolls=details_scrolls, nth=0)
                            if (idx is None) or (idx < 0):
                                # Fallback: fuzzy token search
                                tokens = [sym, str(flow.get('strike') or ''), str(flow.get('cp') or '')]
                                try:
                                    idx = await api.find_row_index(tokens)
                                except Exception:
                                    idx = -1
                            if idx is not None and idx >= 0:
                                details = await api.collect_details_for_row(idx)
                                if details:
                                    try:
                                        det_path = LOG_DIR / 'flow.cheddar.details-realtime.jsonl'
                                        with open(det_path, 'a', encoding='utf-8') as dfp:
                                            dfp.write(json.dumps(details, ensure_ascii=False) + "\n")
                                    except Exception:
                                        pass
                        except Exception:
                            pass
                
                # Persist details
                try:
                    observed_at = str(flow.get('observed_at') or flow.get('ts') or '')
                    symbol = str(flow.get('symbol') or '').upper()
                    expiration = str(flow.get('expiration') or '')
                    strike = flow.get('strike')
                    cp = str(flow.get('cp') or '')
                    status = 'ok' if isinstance(details, dict) and details else 'err'
                    add_flow_details(conn, flow.get('id') or flow.get('_pg_id'), observed_at, symbol, expiration, strike, cp, status, (details if status=='ok' else None), (None if status=='ok' else 'empty'))
                except Exception:
                    pass

                # Debug counters for details normalization
                try:
                    details_cnt_total += 1
                    if isinstance(details, dict) and len((details.get('history_table') or [])) > 0:
                        details_cnt_ok += 1
                    else:
                        details_cnt_empty += 1
                    if details_cnt_total % 20 == 0:
                        log(f"details stats: ok={details_cnt_ok} empty={details_cnt_empty} total={details_cnt_total}")
                except Exception:
                    pass
                
                # Build score input and evaluate
                try:
                    opt_input = build_option_input_from_sources(flow, details)
                    scr = calculate_option_score(opt_input)
                except Exception:
                    scr = {}

                # Hot-reload scoring cfg
                try:
                    mt = scoring_cfg_path.stat().st_mtime
                    if (score_cfg is None) or (score_mtime is None) or (mt > score_mtime):
                        score_cfg = load_score_cfg(scoring_cfg_path)
                        score_mtime = mt
                        log(f"Reloaded score filter cfg -> {scoring_cfg_path}")
                except Exception:
                    pass

                passed = True
                if score_cfg:
                    try:
                        res = evaluate(scr, score_cfg)
                        passed = bool(res.get('passed'))
                        scr = {**scr, 'filter': res}
                    except Exception:
                        passed = True

                # Persist score
                try:
                    observed_at = str(flow.get('observed_at') or flow.get('ts') or '')
                    symbol = str(flow.get('symbol') or '').upper()
                    expiration = str(flow.get('expiration') or '')
                    strike = flow.get('strike')
                    cp = str(flow.get('cp') or '')
                    filt = (scr.get('filter') if isinstance(scr.get('filter'), dict) else None) if isinstance(scr, dict) else None
                    add_flow_scored(conn, flow.get('id') or flow.get('_pg_id'), observed_at, symbol, expiration, strike, cp, scr, filt)
                except Exception:
                    pass

                if passed and discord_url:
                    # Build a compact embed from scripts/send_discord_embed
                    try:
                        sys.path.append(str((Path(__file__).resolve().parent.parent / 'scripts')))
                        from send_discord_embed import build_embed  # type: ignore
                    except Exception:
                        build_embed = None
                    payload = None
                    try:
                        obj = {'flow': flow, **({'score': scr} if build_embed else scr)}
                        if build_embed:
                            payload = build_embed(obj)
                        else:
                            # minimal fallback content
                            title = f"{str(flow.get('symbol')).upper()} {flow.get('expiration')} {flow.get('strike')}{str(flow.get('cp') or '').upper()}"
                            payload = {'content': f"{title} | score={scr.get('total_score')} prem={flow.get('premium')}"}
                    except Exception:
                        payload = {'content': f"{flow.get('symbol')} {flow.get('expiration')}"}
                    try:
                        code = _discord_post(discord_url, payload)
                        log(f"Discord POST {code}")
                    except Exception as e:
                        log(f"Discord POST failed: {e}")

            except Exception as e:
                log(f"worker error: {e}")
            finally:
                queue.task_done()
    finally:
        try:
            log(f"details stats final: ok={details_cnt_ok} empty={details_cnt_empty} total={details_cnt_total}")
        except Exception:
            pass
        try:
            await api.close()
        except Exception:
            pass


async def main():
    load_dotenv()
    ok, missing = validate_required()
    if not ok:
        print("Missing required environment variables:")
        for m in missing:
            print(" -", m)
        return 2
    # Queue
    max_backlog = int(os.getenv('DETAILS_MAX_BACKLOG', '1000'))
    queue: asyncio.Queue = asyncio.Queue(maxsize=max_backlog)

    # Discord URL
    discord_url = (os.getenv('CHEDDAR_OUT_WEBHOOK_DISCORD', '').strip()
                   or os.getenv('OUT_WEBHOOK_DISCORD', '').strip() or '')

    # Paths
    scoring_cfg_path = Path(os.getenv('SCORE_FILTER_FILE') or (Path(__file__).resolve().parent.parent / 'data' / 'score_filters.json'))
    db_path = LOG_DIR / 'pool.db'

    # Watcher (Page A): only realtime capture, do not fetch details; push to queue
    email = os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')
    password = os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')
    if not email or not password:
        print('Missing credentials. Set CHEDDAR_EMAIL/CHEDDAR_PASS or FLOW_EMAIL/FLOW_PASS')
        return 2
    headless = (os.getenv('HEADLESS', '1').strip() == '1')

    # Use a dedicated Chrome profile for the watcher to avoid profile lock contention
    watch_profile = str((LOG_DIR / 'chrome-profile-watch').resolve())
    watcher = CheddarFlowScraper(email=email, password=password, headless=headless, user_data_dir=watch_profile)
    await watcher.login()
    await watcher.goto_realtime(os.getenv('CHEDDAR_REALTIME_URL'))

    async def run_watch():
        await watcher.watch(
            min_algo=float(os.getenv('WATCH_MIN_ALGO', '0') or 0.0),
            poll_seconds=1.0,
            allowed_symbols=None,
            out_path=(LOG_DIR / 'flow.cheddar.realtime.jsonl'),
            dump_initial=(os.getenv('WATCH_DUMP_INITIAL', '0').strip() == '1'),
            allowed_symbols_file=Path(os.getenv('WATCH_WHITELIST_FILE') or (Path(__file__).resolve().parent.parent / 'data' / 'whitelist.json')),
            fetch_details=False,  # IMPORTANT: Page A does not fetch details
            details_out_path=(LOG_DIR / 'flow.cheddar.details-realtime.jsonl'),
            scoring_enable=False,
            scoring_filter_path=scoring_cfg_path,
            scoring_out_dir=LOG_DIR,
            flow_queue=queue,
        )

    async def run_worker():
        await details_worker(queue, discord_url or None, scoring_cfg_path, db_path)

    # Run both coroutines; watcher should run forever; worker processes sequentially
    try:
        await asyncio.gather(run_watch(), run_worker())
    finally:
        try:
            await watcher.close()
        except Exception:
            pass


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print('\nInterrupted')
        sys.exit(130)
