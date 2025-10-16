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
from option_scoring import build_option_input_from_sources, calculate_option_score
from score_filter import evaluate, load_config as load_score_cfg

from uw_client import fetch_intraday, to_details_like
from uw_client import fetch_flow_per_strike, summarize_flow_per_strike
from uw_client import fetch_contract_historic, historic_to_history_table


async def main():
    load_dotenv()

    # Basic envs
    email = os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')
    password = os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')
    if not email or not password:
        print('Missing credentials. Set CHEDDAR_EMAIL/CHEDDAR_PASS or FLOW_EMAIL/FLOW_PASS')
        return 2
    headless = (os.getenv('HEADLESS','1').strip() == '1')

    discord_url = (os.getenv('CHEDDAR_OUT_WEBHOOK_DISCORD', '').strip()
                   or os.getenv('OUT_WEBHOOK_DISCORD', '').strip() or '')

    # Thresholds: flow-only then UW-details rescored
    try:
        pre_min = int(os.getenv('UW_PRE_MIN', os.getenv('PREFILTER_MIN_SCORE', '35')))
    except Exception:
        pre_min = 35
    try:
        uw_min = int(os.getenv('UW_FINAL_MIN', os.getenv('FINAL_MIN_SCORE', '65')))
    except Exception:
        uw_min = 65
    try:
        test_no_filter = (os.getenv('UW_TEST_NO_FILTER','0').strip() == '1')
    except Exception:
        test_no_filter = False
    try:
        dir_bonus = int(os.getenv('UW_DIR_BONUS','8'))
    except Exception:
        dir_bonus = 8
    try:
        dir_penalty = int(os.getenv('UW_DIR_PENALTY','8'))
    except Exception:
        dir_penalty = 8
    # Historic-only mode: when enabled, skip intraday fallback to ensure OI series exists
    try:
        force_hist = (os.getenv('UW_FORCE_HISTORIC','1').strip() == '1')
    except Exception:
        force_hist = True

    # Scoring output paths
    try:
        _sc_dir = LOG_DIR if isinstance(LOG_DIR, Path) else Path(LOG_DIR)
        _sc_dir.mkdir(parents=True, exist_ok=True)
        score_out_all = _sc_dir / 'score.cheddar.realtime.all.jsonl'
        score_out_pass = _sc_dir / 'score.cheddar.realtime.jsonl'
        filtered_flow_path = _sc_dir / 'flow.cheddar.filtered.jsonl'
    except Exception:
        score_out_all = None
        score_out_pass = None
        filtered_flow_path = None

    # Watcher only (do not fetch details here)
    watch_profile = str((LOG_DIR / 'chrome-profile-watch').resolve())
    watcher = CheddarFlowScraper(email=email, password=password, headless=headless, user_data_dir=watch_profile)
    await watcher.login()
    await watcher.goto_realtime(os.getenv('CHEDDAR_REALTIME_URL'))

    # Prefer in-memory queue from watcher over file tailing for reliability
    try:
        use_flow_queue = (os.getenv('USE_FLOW_QUEUE','1').strip() == '1')
    except Exception:
        use_flow_queue = True

    async def handle_flow(flow: dict):
        # Require DTE > 0 by default
        try:
            min_dte_days = int(os.getenv('MIN_DTE_DAYS','1'))
        except Exception:
            min_dte_days = 1
        try:
            from datetime import datetime, timezone
            def _to_iso(exp):
                s = str(exp or '').strip()
                if not s:
                    return ''
                if '/' in s:
                    try:
                        m,d,y = s.split('/')[:3]
                        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
                    except Exception:
                        return s
                return s
            iso = _to_iso(flow.get('expiration'))
            if iso:
                y,m,d = [int(x) for x in iso.split('-')[:3]]
                today = datetime.now(timezone.utc).date()
                target = datetime(y,m,d,tzinfo=timezone.utc).date()
                if (target - today).days < min_dte_days:
                    return
        except Exception:
            pass
        # 1) prefilter using flow-only features (score > pre_min)
        try:
            scr_pre = calculate_option_score(build_option_input_from_sources(flow, None))
        except Exception:
            scr_pre = {}
        # Write initial scoring (flow-only) for visibility
        try:
            if score_out_all:
                with open(score_out_all, 'a', encoding='utf-8') as sfp:
                    sfp.write(json.dumps({'stage': 'flow_only', 'flow': flow, **(scr_pre or {})}, ensure_ascii=False) + "\n")
        except Exception:
            pass
        if (not test_no_filter) and int(scr_pre.get('total_score') or 0) <= pre_min:
            # Optionally record filtered-out flow
            try:
                if filtered_flow_path:
                    with open(filtered_flow_path, 'a', encoding='utf-8') as dfp:
                        dfp.write(json.dumps({'flow': flow, 'stage': 'flow_only', 'reason': 'prefilter_failed'}, ensure_ascii=False) + "\n")
            except Exception:
                pass
            return
        # 2) Fetch UW historic (preferred) for daily OI table; intraday only as fallback (unless forced historic)
        details = None
        try:
            rows = fetch_contract_historic(str(flow.get('symbol')), str(flow.get('expiration')), flow.get('strike'), str(flow.get('cp')))
            details = historic_to_history_table(rows)
        except Exception:
            details = None
        if details is None and (not force_hist):
            try:
                uw = fetch_intraday(str(flow.get('symbol')), str(flow.get('expiration')), flow.get('strike'), str(flow.get('cp')))
                details = to_details_like(uw)
            except Exception:
                details = None
        # Require OI details when force_hist is enabled
        if force_hist and (not isinstance(details, dict) or not details.get('history_table')):
            return
        # 3) Rescore with details and threshold > uw_min
        scr = {}
        try:
            opt = build_option_input_from_sources(flow, details)
            scr = calculate_option_score(opt)
        except Exception:
            scr = {}
        # Write details-influenced scoring to 'all'
        try:
            if score_out_all:
                with open(score_out_all, 'a', encoding='utf-8') as sfp:
                    sfp.write(json.dumps({'stage': 'with_details', 'flow': flow, **(scr or {})}, ensure_ascii=False) + "\n")
        except Exception:
            pass
        # 3.1) Directional alignment with UW call/put ratios (additive scoring)
        try:
            sym = str(flow.get('symbol') or '').upper()
            fps = fetch_flow_per_strike(sym)
            summ = summarize_flow_per_strike(fps or []) if fps else None
        except Exception:
            summ = None
        aligned = True
        dir_note = None
        if isinstance(summ, dict):
            try:
                pr_call = float((summ.get('ratios') or {}).get('premium_call_pct') or 0.0)
                pr_put = float((summ.get('ratios') or {}).get('premium_put_pct') or 0.0)
                if (pr_call + pr_put) <= 0.0:
                    vr_call = float((summ.get('ratios') or {}).get('volume_call_pct') or 0.0)
                    vr_put = float((summ.get('ratios') or {}).get('volume_put_pct') or 0.0)
                    mkt_is_call = vr_call >= vr_put
                else:
                    mkt_is_call = pr_call >= pr_put
                cpv = str(flow.get('cp') or '').upper()
                flow_is_call = (cpv.startswith('C'))
                aligned = (flow_is_call == mkt_is_call)
                # add bonus/penalty to score
                try:
                    base = int(scr.get('total_score') or 0)
                except Exception:
                    base = 0
                if aligned:
                    scr['total_score'] = base + dir_bonus
                else:
                    scr['total_score'] = base - dir_penalty
                dir_note = f"UW方向: {'CALL' if mkt_is_call else 'PUT'} (prem_call={pr_call:.2f}% prem_put={pr_put:.2f}%) -> {'匹配+%d' % dir_bonus if aligned else '不匹配-%d' % dir_penalty}"
                # attach ratios for embed
                scr['uw_ratios'] = (summ.get('ratios') or {})
            except Exception:
                aligned = True
        # Filtering on final score only when not in test mode. Also write passes to 'score.cheddar.realtime.jsonl'
        if (not test_no_filter) and int(scr.get('total_score') or 0) <= uw_min:
            return
        try:
            if score_out_pass:
                with open(score_out_pass, 'a', encoding='utf-8') as pfp:
                    pfp.write(json.dumps({'flow': flow, **(scr or {})}, ensure_ascii=False) + "\n")
        except Exception:
            pass
        # 3.2) Attach direction note
        try:
            notes = list(scr.get('analysis_notes') or [])
            if dir_note:
                notes.append(dir_note)
            scr['analysis_notes'] = notes
        except Exception:
            pass
        # 4) Discord
        if discord_url:
            try:
                sys.path.append(str((Path(__file__).resolve().parent.parent / 'scripts')))
                from send_discord_embed import build_embed as build_discord_embed  # type: ignore
            except Exception:
                build_discord_embed = None
            payload = None
            try:
                obj = {'flow': flow, **({'score': scr} if build_discord_embed else scr)}
                # Attach OI series for embed if available from historic details
                try:
                    hist = list((details or {}).get('history_table') or [])
                    if hist:
                        oi_dates = [str(x.get('date') or '') for x in hist]
                        oi_deltas = []
                        for x in hist:
                            v = str(x.get('oi_delta') or '0').replace('+','').replace(',','').strip()
                            try:
                                oi_deltas.append(int(float(v)))
                            except Exception:
                                oi_deltas.append(0)
                        obj['oi_dates'] = oi_dates
                        obj['oi_delta_series'] = oi_deltas
                except Exception:
                    pass
                if build_discord_embed:
                    payload = build_discord_embed(obj)
                else:
                    title = f"{str(flow.get('symbol')).upper()} {flow.get('expiration')} {flow.get('strike')}{str(flow.get('cp') or '').upper()}"
                    payload = {'content': f"{title} | score={scr.get('total_score')} prem={flow.get('premium')}"}
            except Exception:
                payload = {'content': f"{flow.get('symbol')} {flow.get('expiration')}"}
            # Post
            try:
                data = json.dumps(payload).encode('utf-8')
                from urllib import request as urlrequest
                req = urlrequest.Request(discord_url, data=data, headers={"Content-Type":"application/json","User-Agent":"curl/8.0.1"})
                with urlrequest.urlopen(req, timeout=10.0) as resp:
                    _ = resp.read()
                log("Discord POST done (UW)")
            except Exception as e:
                log(f"Discord POST failed (UW): {e}")

    async def run_watch(flow_q=None):
        await watcher.watch(
            min_algo=float(os.getenv('WATCH_MIN_ALGO','0') or 0.0),
            poll_seconds=1.0,
            allowed_symbols=None,
            out_path=(LOG_DIR / 'flow.cheddar.realtime.jsonl'),
            dump_initial=(os.getenv('WATCH_DUMP_INITIAL','0').strip() == '1'),
            allowed_symbols_file=Path(os.getenv('WATCH_WHITELIST_FILE') or (Path(__file__).resolve().parent.parent / 'data' / 'whitelist.json')),
            fetch_details=False,
            scoring_enable=False,
            flow_queue=flow_q,
        )

    # Option A: Consume flows via in-memory queue from watcher
    q = asyncio.Queue() if use_flow_queue else None

    async def consume_queue():
        if q is None:
            return
        while True:
            try:
                flow = await q.get()
                try:
                    await handle_flow(flow)
                finally:
                    try:
                        q.task_done()
                    except Exception:
                        pass
            except Exception:
                await asyncio.sleep(0.2)

    # Option B: File tail fallback (enabled only if USE_FILE_TAIL=1)
    async def tail_and_process():
        try:
            use_tail = (os.getenv('USE_FILE_TAIL','0').strip() == '1')
        except Exception:
            use_tail = False
        if not use_tail:
            # no-op when tailing disabled
            while True:
                await asyncio.sleep(10.0)
        p = LOG_DIR / 'flow.cheddar.realtime.jsonl'
        p.parent.mkdir(parents=True, exist_ok=True)
        # Start with a catch-up window so we don't miss recent backlog across restarts
        try:
            catchup_bytes = int(os.getenv('TAIL_CATCHUP_BYTES', '1048576'))  # 1MB default
        except Exception:
            catchup_bytes = 1048576
        file_size = p.stat().st_size if p.exists() else 0
        start_pos = max(0, file_size - catchup_bytes)
        last_size = start_pos
        try:
            last_ino = p.stat().st_ino if p.exists() else None
        except Exception:
            last_ino = None
        while True:
            try:
                if p.exists():
                    try:
                        st = p.stat()
                        cur_ino = getattr(st, 'st_ino', None)
                        cur_size = getattr(st, 'st_size', 0)
                        if (cur_ino is not None and last_ino is not None and cur_ino != last_ino) or (cur_size < last_size):
                            last_size = 0
                            last_ino = cur_ino
                    except Exception:
                        pass
                    with p.open('r', encoding='utf-8') as fp:
                        # Align to next full line if starting mid-file for catch-up
                        try:
                            if last_size > 0:
                                fp.seek(last_size)
                                _ = fp.readline()
                                last_size = fp.tell()
                            else:
                                fp.seek(last_size)
                        except Exception:
                            fp.seek(0)
                            last_size = 0
                        for line in fp:
                            last_size = fp.tell()
                            try:
                                flow = json.loads(line, parse_constant=lambda _c: None)
                            except Exception:
                                try:
                                    cleaned = line.replace('NaN', 'null').replace('Infinity', 'null').replace('-Infinity', 'null')
                                    flow = json.loads(cleaned)
                                except Exception:
                                    flow = None
                            if isinstance(flow, dict):
                                try:
                                    await handle_flow(flow)
                                except Exception:
                                    pass
                await asyncio.sleep(1.0)
            except Exception:
                await asyncio.sleep(2.0)

    try:
        tasks = []
        tasks.append(run_watch(q if use_flow_queue else None))
        tasks.append(consume_queue())
        tasks.append(tail_and_process())
        await asyncio.gather(*tasks)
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


