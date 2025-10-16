#!/usr/bin/env python3
import os, asyncio, json, time, sqlite3
from pathlib import Path
from statistics import median
from typing import List, Dict, Any

try:
    from dotenv import load_dotenv  # type: ignore
except Exception:
    def load_dotenv(*args, **kwargs):
        return None

load_dotenv()

# import project modules
import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.append(str(ROOT / 'src'))
from cheddarflow import CheddarFlowScraper, LOG_DIR  # type: ignore

DB_PATH = LOG_DIR / 'pool.db'


def fetch_flows_from_db(limit: int = 100, minutes: int = 240) -> List[Dict[str, Any]]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows: List[Dict[str, Any]] = []
    try:
        cur = conn.execute(
            """
            SELECT id, observed_at, symbol, expiration, strike, side, premium, contracts, fill_price, volume, open_interest, extras
            FROM flow_entry
            WHERE observed_at >= strftime('%Y-%m-%dT%H:%M:%SZ','now', ?)
            ORDER BY observed_at DESC
            LIMIT ?
            """,
            (f"-{int(minutes)} minutes", int(limit)),
        )
        rows = [dict(r) for r in cur.fetchall()]
    except Exception:
        rows = []
    finally:
        conn.close()

    # Fallback: no rows in the time window -> fetch last N by id
    if not rows:
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.execute(
                "SELECT id, observed_at, symbol, expiration, strike, side, premium, contracts, fill_price, volume, open_interest, extras FROM flow_entry ORDER BY id DESC LIMIT ?",
                (int(limit),),
            )
            rows = [dict(r) for r in cur.fetchall()]
        except Exception:
            rows = []
        finally:
            conn.close()

    out: List[Dict[str, Any]] = []
    seen = set()
    for r in rows:
        extras = {}
        try:
            if r.get('extras'):
                extras = json.loads(r['extras']) or {}
        except Exception:
            extras = {}
        cp = (extras.get('cp') or '').strip().upper()
        key = (str(r.get('symbol') or '').upper(), str(r.get('expiration') or ''), float(r.get('strike') or 0.0), cp, int(r.get('contracts') or 0), float(r.get('fill_price') or 0.0))
        if key in seen:
            continue
        seen.add(key)
        out.append({
            'id': int(r['id']),
            'symbol': str(r['symbol']).upper(),
            'expiration': str(r['expiration'] or ''),
            'strike': float(r['strike'] or 0),
            'cp': cp,
            'side': str(r['side'] or ''),
            'contracts': int(r['contracts'] or 0),
            'premium': int(r['premium'] or 0),
            'fill_price': float(r['fill_price'] or 0),
        })
    return out


async def run_burst_test(limit=100, concurrency=15, minutes=240):
    profile = os.getenv('CHEDDAR_USER_DATA_DIR') or str((LOG_DIR / 'chrome-profile-test').resolve())
    scraper = CheddarFlowScraper(
        email=os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL'),
        password=os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS'),
        headless=True,
        user_data_dir=profile,
    )
    await scraper.login()
    try:
        await scraper.goto_realtime(os.getenv('CHEDDAR_REALTIME_URL'))
    except Exception:
        pass

    flows = fetch_flows_from_db(limit=limit, minutes=minutes)
    if not flows:
        print(json.dumps({'error': 'no_flows_found'}, ensure_ascii=False))
        await scraper.close()
        return 2

    sem = asyncio.Semaphore(max(1, int(concurrency)))

    async def fetch_one(flow: Dict[str, Any]) -> Dict[str, Any]:
        # Build minimal flow dict for auto-resolve
        flow_min = {
            'symbol': flow['symbol'],
            'expiration': flow['expiration'],
            'strike': flow['strike'],
            'cp': flow['cp'],
            'side': flow['side'],
            'bs': None,
            'fill_price': flow['fill_price'],
            'contracts': flow['contracts'],
            'premium': flow['premium'],
        }
        attempts = []
        details = None
        for i in range(3):
            t0 = time.time()
            async with sem:
                try:
                    details = await scraper.fetch_details_via_api_auto(flow_min)
                except Exception:
                    details = None
            attempts.append(time.time() - t0)
            if details:
                break
            await asyncio.sleep(0.2 * (i + 1))
        ok = bool(details)
        return {'ok': ok, 'attempts': attempts, 'latency': sum(attempts)}

    t0 = time.time()
    tasks = [asyncio.create_task(fetch_one(f)) for f in flows]
    results = await asyncio.gather(*tasks)
    await scraper.close()

    oks = [r for r in results if r.get('ok')]
    lat = sorted([r.get('latency', 0) for r in results if r.get('ok')])
    p50 = lat[len(lat)//2] if lat else None
    p95 = lat[int(len(lat)*0.95)] if lat else None

    report = {
        'total': len(results),
        'ok': len(oks),
        'err': len(results) - len(oks),
        'ok_rate': round((len(oks)/len(results)*100.0), 2) if results else 0.0,
        'latency_p50_sec': round(p50, 3) if p50 is not None else None,
        'latency_p95_sec': round(p95, 3) if p95 is not None else None,
        'elapsed_sec': round(time.time() - t0, 3),
        'concurrency': concurrency,
        'limit': limit,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    limit = int(os.getenv('TEST_LIMIT', '100'))
    concurrency = int(os.getenv('TEST_CONCURRENCY', '15'))
    minutes = int(os.getenv('TEST_MINUTES', '240'))
    rc = asyncio.run(run_burst_test(limit=limit, concurrency=concurrency, minutes=minutes))
    sys.exit(rc)
