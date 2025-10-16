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
from db_router import ensure_db, add_flow_entry


async def db_writer(queue: asyncio.Queue, db_path: Path):
    conn = ensure_db(db_path)
    while True:
        flow = await queue.get()
        try:
            try:
                add_flow_entry(conn, flow, source='watcher')
            except Exception:
                pass
        except Exception as e:
            try:
                log(f"db_writer error: {e}")
            except Exception:
                pass
        finally:
            queue.task_done()


async def main():
    load_dotenv()
    email = os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')
    password = os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')
    if not email or not password:
        print('Missing credentials. Set CHEDDAR_EMAIL/CHEDDAR_PASS or FLOW_EMAIL/FLOW_PASS')
        return 2
    headless = (os.getenv('HEADLESS','1').strip() == '1')

    # Build optional static allowed symbols (union of whitelist.json, SP500, NQ100) when enabled
    static_allowed = None
    try:
        use_sp500 = (os.getenv('WATCH_INCLUDE_SP500','0').strip() == '1')
        use_nq100 = (os.getenv('WATCH_INCLUDE_NQ100','0').strip() == '1')
        use_union = use_sp500 or use_nq100
    except Exception:
        use_union = False
    if use_union:
        static = set()
        try:
            # whitelist.json
            from pathlib import Path as _P
            import json as _json
            wl_path = _P(os.getenv('WATCH_WHITELIST_FILE') or (Path(__file__).resolve().parent.parent / 'data' / 'whitelist.json'))
            if wl_path.exists():
                data = _json.loads(wl_path.read_text(encoding='utf-8', errors='ignore'))
                if isinstance(data, dict):
                    arr = data.get('symbols') or data.get('tickers') or []
                    if isinstance(arr, list):
                        static |= {str(x).strip().upper() for x in arr}
        except Exception:
            pass
        # sp500
        if use_sp500:
            try:
                sp = (Path(__file__).resolve().parent.parent / 'data' / 'sp500.txt')
                if sp.exists():
                    for line in sp.read_text(encoding='utf-8', errors='ignore').splitlines():
                        s = str(line).strip().upper()
                        if s:
                            static.add(s)
            except Exception:
                pass
        # nq100
        if use_nq100:
            try:
                nq = (Path(__file__).resolve().parent.parent / 'data' / 'nq100.txt')
                if nq.exists():
                    for line in nq.read_text(encoding='utf-8', errors='ignore').splitlines():
                        s = str(line).strip().upper()
                        if s:
                            static.add(s)
            except Exception:
                pass
        if static:
            static_allowed = {s for s in static}

    # DB and queue
    db_path = LOG_DIR / 'pool.db'
    queue: asyncio.Queue = asyncio.Queue(maxsize=int(os.getenv('WATCH_DB_QUEUE', '2000')))

    # Watcher
    watch_profile = str((LOG_DIR / 'chrome-profile-watch').resolve())
    watcher = CheddarFlowScraper(email=email, password=password, headless=headless, user_data_dir=watch_profile)
    await watcher.login()
    await watcher.goto_realtime(os.getenv('CHEDDAR_REALTIME_URL'))
    try:
        await watcher.clear_symbol_filter()
    except Exception:
        pass

    async def run_watch():
        await watcher.watch(
            min_algo=float(os.getenv('WATCH_MIN_ALGO','0') or 0.0),
            poll_seconds=1.0,
            allowed_symbols=static_allowed,
            out_path=(LOG_DIR / 'flow.cheddar.realtime.jsonl'),
            dump_initial=(os.getenv('WATCH_DUMP_INITIAL','0').strip() == '1'),
            allowed_symbols_file=(None if static_allowed else Path(os.getenv('WATCH_WHITELIST_FILE') or (Path(__file__).resolve().parent.parent / 'data' / 'whitelist.json'))),
            fetch_details=False,
            scoring_enable=False,
            flow_queue=queue,
        )

    async def run_db():
        await db_writer(queue, db_path)

    try:
        await asyncio.gather(run_watch(), run_db())
    finally:
        try:
            await watcher.close()
        except Exception:
            pass


if __name__ == '__main__':
    try:
        rc = asyncio.run(main())
    except KeyboardInterrupt:
        print('\nInterrupted')
        rc = 130
    sys.exit(rc)
