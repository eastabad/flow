#!/usr/bin/env python3
import os
import sys
import asyncio
import json
from pathlib import Path
from typing import Optional

try:
    from dotenv import load_dotenv  # type: ignore
except Exception:  # pragma: no cover
    def load_dotenv(*args, **kwargs):
        return None

from cheddarflow import CheddarFlowScraper, LOG_DIR, log
from pool_db import ensure_db, get_undetailed_flows, get_undetailed_flows_recent, add_flow_details_row, get_unscored_ready, add_flow_score_row
from option_scoring import build_option_input_from_sources, calculate_option_score
from score_filter import load_config as load_score_cfg, evaluate

# Use embed builder for Discord
sys.path.append(str((Path(__file__).resolve().parent.parent / 'scripts')))
try:
    from send_discord_embed import build_embed as build_discord_embed  # type: ignore
    from send_discord_embed import post_json as discord_post  # type: ignore
except Exception:
    build_discord_embed = None
    discord_post = None


async def main():
    load_dotenv()
    email = os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')
    password = os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')
    if not email or not password:
        print('Missing credentials. Set CHEDDAR_EMAIL/CHEDDAR_PASS or FLOW_EMAIL/FLOW_PASS')
        return 2
    headless = (os.getenv('HEADLESS','1').strip() == '1')

    # DB and config
    db_path = LOG_DIR / 'pool.db'
    conn = ensure_db(db_path)
    scoring_cfg_path = Path(os.getenv('SCORE_FILTER_FILE') or (Path(__file__).resolve().parent.parent / 'data' / 'score_filters.json'))
    # Separate prefilter (flow-only) config
    prefilter_cfg_path = Path(os.getenv('PREFILTER_FILTER_FILE') or (Path(__file__).resolve().parent.parent / 'data' / 'score_filters_prefilter.json'))

    # recent window + details search/scroll/retry tuning
    try:
        recent_minutes = int(os.getenv('DB_RECENT_MINUTES', '10'))
    except Exception:
        recent_minutes = 10
    try:
        details_scrolls = int(os.getenv('WORKER_DETAILS_SCROLLS', '120'))
    except Exception:
        details_scrolls = 120
    try:
        details_retry = int(os.getenv('WORKER_DETAILS_RETRY', '3'))
    except Exception:
        details_retry = 3

    # Load main scoring config
    try:
        score_cfg = load_score_cfg(scoring_cfg_path)
    except Exception:
        score_cfg = None
    score_mtime = None

    # prefilter (flow-only) enable and config
    try:
        prefilter_enable = (os.getenv('PREFILTER_ENABLE','1').strip() == '1')
    except Exception:
        prefilter_enable = True
    try:
        prefilter_cfg = load_score_cfg(prefilter_cfg_path)
    except Exception:
        prefilter_cfg = None
    prefilter_mtime = None

    try:
        score_mtime = scoring_cfg_path.stat().st_mtime
    except Exception:
        score_mtime = None
    try:
        prefilter_mtime = prefilter_cfg_path.stat().st_mtime
    except Exception:
        prefilter_mtime = None

    discord_url = (os.getenv('CHEDDAR_OUT_WEBHOOK_DISCORD','').strip() or os.getenv('OUT_WEBHOOK_DISCORD','').strip())

    simulate = (os.getenv('CHEDDAR_SIMULATE_DETAILS','0').strip() == '1')
    scraper = None
    if not simulate:
        # Use a dedicated Chrome profile for the worker to isolate UI preferences from watcher
        worker_profile = str((LOG_DIR / 'chrome-profile-worker').resolve())
        scraper = CheddarFlowScraper(email=email, password=password, headless=headless, user_data_dir=worker_profile)
        await scraper.login()
        await scraper.goto_realtime(os.getenv('CHEDDAR_REALTIME_URL'))

    try:
        while True:
            # Hot-reload filter configs on change
            try:
                mt = scoring_cfg_path.stat().st_mtime
                if score_mtime is None or mt > score_mtime:
                    score_cfg = load_score_cfg(scoring_cfg_path)
                    score_mtime = mt
                    log(f"Reloaded score filter cfg -> {scoring_cfg_path}")
            except Exception:
                pass
            try:
                mt2 = prefilter_cfg_path.stat().st_mtime
                if prefilter_mtime is None or mt2 > prefilter_mtime:
                    prefilter_cfg = load_score_cfg(prefilter_cfg_path)
                    prefilter_mtime = mt2
                    log(f"Reloaded prefilter cfg -> {prefilter_cfg_path}")
            except Exception:
                pass
            # 1) fetch next undetailed flow within recent window (FIFO)
            source_only = os.getenv('DB_SOURCE_ONLY', '').strip() or None
            batch = get_undetailed_flows_recent(conn, minutes=recent_minutes, limit=1, source_only=source_only)
            if not batch:
                await asyncio.sleep(2.0)
                continue
            row = batch[0]
            flow_id = int(row['id'])
            symbol = str(row['symbol'] or '').upper()

            # 0) Real-time prefilter (flow-only), skip details if not passed
            flow_pref = {}
            try:
                extras_obj = {}
                ej = row.get('extras')
                if isinstance(ej, str) and ej.strip():
                    extras_obj = json.loads(ej)
                flow_pref = {
                    'symbol': symbol,
                    'expiration': row.get('expiration'),
                    'strike': row.get('strike'),
                    'cp': (extras_obj.get('cp') if isinstance(extras_obj, dict) else None),
                    'side': row.get('side'),
                    'spot': row.get('spot'),
                    'order_type': row.get('order_type'),
                    'premium': row.get('premium'),
                    'contracts': row.get('contracts'),
                    'fill_price': row.get('fill_price'),
                    'volume': row.get('volume'),
                    'open_interest': row.get('open_interest'),
                    'conditions': (extras_obj.get('conditions') if isinstance(extras_obj, dict) else None),
                }
            except Exception:
                flow_pref = {
                    'symbol': symbol,
                    'expiration': row.get('expiration'),
                    'strike': row.get('strike'),
                }
            if prefilter_enable and (prefilter_cfg or score_cfg):
                try:
                    opt_input1 = build_option_input_from_sources(flow_pref, None)
                    scr1 = calculate_option_score(opt_input1)
                    # use dedicated prefilter config if available, otherwise fallback to main
                    cfg1 = prefilter_cfg or score_cfg
                    res1 = evaluate(scr1, cfg1)
                    passed_pref = bool((res1 or {}).get('passed'))
                except Exception:
                    passed_pref = True
                if not passed_pref:
                    try:
                        add_flow_details_row(conn, flow_id, row['observed_at'], symbol, str(row.get('expiration') or ''), row.get('strike'), '', 'err', None, 'prefilter_failed')
                    except Exception:
                        pass
                    # Skip details & scoring for this row
                    try:
                        log(f"prefilter not passed, skip details flow_row_id={flow_id} symbol={symbol}")
                    except Exception:
                        pass
                    # small pause to avoid tight loop
                    try:
                        await asyncio.sleep(0.2)
                    except Exception:
                        pass
                    continue
                else:
                    try:
                        log(f"prefilter passed flow_row_id={flow_id} symbol={symbol}")
                    except Exception:
                        pass

            # Attempt UI/API details capture
            details = None
            # Simulate details when requested
            if simulate:
                try:
                    import random, time
                    random.seed(f"{symbol}-{row.get('strike')}-{row.get('expiration')}")
                    # build 10 rows of history
                    hist = []
                    base_oi = random.randint(1000, 50000)
                    base_iv = random.uniform(20, 60)
                    for i in range(10):
                        d_oi = random.randint(-2000, 3000)
                        base_oi = max(0, base_oi + d_oi)
                        base_iv = max(5.0, min(120.0, base_iv + random.uniform(-2, 2)))
                        hist.append({
                            'date': f"10/{13 - i:02d}/25",
                            'volume': str(random.randint(100, 60000)),
                            'oi': str(base_oi),
                            'oi_delta': f"{d_oi:+d}",
                            'close': f"{random.uniform(0.2, 50.0):.2f}",
                            'iv': f"{base_iv:.2f}%",
                        })
                    trade_map = {
                        'ask': {'amount': f"${random.randint(10000, 500000):,}", 'percent': f"{random.randint(20, 60)}%"},
                        'bid': {'amount': f"${random.randint(10000, 500000):,}", 'percent': f"{random.randint(5, 40)}%"},
                        'above': {'amount': f"${random.randint(10000, 500000):,}", 'percent': f"{random.randint(0, 40)}%"},
                        'below': {'amount': f"${random.randint(10000, 500000):,}", 'percent': f"{random.randint(0, 40)}%"},
                        'mid': {'amount': f"${random.randint(10000, 500000):,}", 'percent': f"{random.randint(0, 40)}%"},
                    }
                    details = {'header': '', 'history_table': hist, 'trade': trade_map}
                except Exception:
                    details = None
            else:
                if scraper is not None:
                    # API-first: try GraphQL auto (contractId/tradeId) if enabled
                    try:
                        api_first = (os.getenv('CHEDDAR_DETAILS_API_FIRST','0').strip() == '1') or (os.getenv('CHEDDAR_DETAILS_API_ONLY','0').strip() == '1')
                    except Exception:
                        api_first = False
                    if api_first and details is None:
                        # build a minimal flow dict for auto-resolve
                        cp_val = None
                        try:
                            ej = row.get('extras')
                            if isinstance(ej, str) and ej.strip():
                                cp_val = (json.loads(ej) or {}).get('cp')
                        except Exception:
                            cp_val = None
                        flow_min = {
                            'symbol': symbol,
                            'expiration': row.get('expiration'),
                            'strike': row.get('strike'),
                            'cp': (str(cp_val).upper() if cp_val else ''),
                            'side': row.get('side'),
                            'bs': None,
                            'fill_price': row.get('fill_price'),
                            'contracts': row.get('contracts'),
                            'premium': row.get('premium'),
                        }
                        try:
                            d0 = await scraper.fetch_details_via_api_auto(flow_min)
                            if isinstance(d0, dict) and d0:
                                # mark source for analytics
                                try:
                                    d0 = {**d0, 'source': 'api'} if 'source' not in d0 else d0
                                except Exception:
                                    pass
                                details = d0
                            else:
                                details = None
                        except Exception:
                            details = None
                    # Fallback UI attempts with larger scrolls and page nudges
                    for attempt in range(max(1, details_retry)):
                        try:
                            await scraper.search_ticker(symbol)
                        except Exception:
                            pass
                        fields = {
                            'symbol': symbol,
                            'strike': str(row.get('strike') or ''),
                            # 'cp' absent in DB; rely on symbol+strike
                        }
                        idx = await scraper.find_row_index_by_fields(fields, max_scrolls=details_scrolls, nth=0)
                        if (idx is None) or (idx < 0):
                            # token-based fallback (symbol, cp?, strike int)
                            tokens = []
                            try:
                                tokens.append(str(symbol).upper())
                            except Exception:
                                pass
                            try:
                                s = row.get('strike')
                                s_int = int(round(float(s))) if s not in (None, '') else None
                                if s_int:
                                    tokens.append(str(s_int))
                            except Exception:
                                pass
                            if tokens:
                                try:
                                    idx = await scraper.find_row_index(tokens, max_scrolls=max(80, details_scrolls))
                                except Exception:
                                    idx = -1
                        if idx is not None and idx >= 0:
                            try:
                                d1 = await scraper.collect_details_for_row(idx)
                                if isinstance(d1, dict) and d1:
                                    try:
                                        d1 = {**d1, 'source': 'ui'} if 'source' not in d1 else d1
                                    except Exception:
                                        pass
                                    details = d1
                                    if details:
                                        break
                            except Exception:
                                details = None
                        # Nudge page and retry
                        try:
                            await scraper.goto_realtime(os.getenv('CHEDDAR_REALTIME_URL'))
                        except Exception:
                            pass
                        try:
                            await asyncio.sleep(0.3)
                        except Exception:
                            pass
            status = 'ok' if details else 'err'
            err = None if details else 'ui_not_found'
            try:
                add_flow_details_row(conn, flow_id, row['observed_at'], symbol, str(row.get('expiration') or ''), row.get('strike'), '', status, (details if isinstance(details, dict) else {}), err)
            except Exception as e:
                try:
                    log(f"add_flow_details_row failed: {e}")
                except Exception:
                    pass

            # 2) Immediately score and (optionally) send for this same flow if details ok
            if status == 'ok':
                extras_obj = {}
                try:
                    ej = row.get('extras')
                    if isinstance(ej, str) and ej.strip():
                        extras_obj = json.loads(ej)
                except Exception:
                    extras_obj = {}
                flow = {
                    'symbol': symbol,
                    'expiration': row.get('expiration'),
                    'strike': row.get('strike'),
                    'cp': extras_obj.get('cp'),
                    'side': row.get('side'),
                    'spot': row.get('spot'),
                    'order_type': row.get('order_type'),
                    'premium': row.get('premium'),
                    'contracts': row.get('contracts'),
                    'fill_price': row.get('fill_price'),
                    'volume': row.get('volume'),
                    'open_interest': row.get('open_interest'),
                    'conditions': extras_obj.get('conditions'),
                }
                details_obj = details or {}
                opt_input = build_option_input_from_sources(flow, details_obj)
                scr = calculate_option_score(opt_input)
                filt = None
                if score_cfg:
                    try:
                        filt = evaluate(scr, score_cfg)
                        scr = {**scr, 'filter': filt}
                    except Exception:
                        filt = None
                try:
                    add_flow_score_row(conn, flow_id, row['observed_at'], symbol, str(row.get('expiration') or ''), row.get('strike'), '', scr, filt)
                    try:
                        log(f"scored flow_row_id={flow_id} symbol={symbol} score={scr.get('total_score')}")
                    except Exception:
                        pass
                except Exception as e:
                    try:
                        log(f"add_flow_score_row failed: {e}")
                    except Exception:
                        pass
                # Optional Discord only when filter passed
                passed = bool((filt or {}).get('passed')) if isinstance(filt, dict) else True if not score_cfg else False
                if discord_url and build_discord_embed and discord_post and passed:
                    try:
                        payload = build_discord_embed({'flow': flow, 'score': scr})
                        code = discord_post(discord_url, payload)
                        log(f"Discord POST {code} (passed) flow_row_id={flow_id}")
                    except Exception as e:
                        try:
                            log(f"Discord POST failed: {e}")
                        except Exception:
                            pass
                elif discord_url and score_cfg:
                    try:
                        log(f"filter not passed, skip discord flow_row_id={flow_id}")
                    except Exception:
                        pass
            else:
                try:
                    log(f"details missing for flow_row_id={flow_id} symbol={symbol}")
                except Exception:
                    pass

            # small pause to avoid tight loop
            try:
                await asyncio.sleep(0.3)
            except Exception:
                pass
    finally:
        try:
            if scraper is not None:
                await scraper.close()
        except Exception:
            pass
    return 0


if __name__ == '__main__':
    try:
        rc = asyncio.run(main())
    except KeyboardInterrupt:
        print('\nInterrupted')
        rc = 130
    sys.exit(rc)
