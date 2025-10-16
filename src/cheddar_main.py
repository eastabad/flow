#!/usr/bin/env python3
import os
import sys
import asyncio
from pathlib import Path
from typing import Optional, Set

from dotenv import load_dotenv
import arrow

from cheddarflow import CheddarFlowScraper, OptionEntry, log, LOG_DIR


def _read_symbols_file(p: Path) -> Set[str]:
    out: Set[str] = set()
    try:
        if p.exists():
            txt = p.read_text(encoding='utf-8', errors='ignore')
            for line in txt.splitlines():
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                if ',' in line and len(line.split(',')) > 1:
                    parts = [t.strip() for t in line.split(',')]
                    for t in parts:
                        t2 = t.strip().upper()
                        import re as _re
                        if t2 and _re.match(r'^[A-Z][A-Z0-9.-]{0,7}$', t2):
                            out.add(t2)
                            break
                else:
                    sym = line.split()[0].strip().upper()
                    import re as _re
                    if sym in {"SYMBOL","TICKER","TICKERS"}:
                        continue
                    if _re.match(r'^[A-Z][A-Z0-9.-]{0,7}$', sym):
                        out.add(sym)
    except Exception:
        pass
    return out


async def main() -> int:
    load_dotenv()
    email = os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')
    password = os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')
    if not email or not password:
        log("Missing credentials. Please set CHEDDAR_EMAIL and CHEDDAR_PASS (or FLOW_EMAIL/FLOW_PASS) in .env or LaunchAgent env")
        return 2
    headless = os.getenv('HEADLESS','1').strip() == '1'

    # Optional whitelist (reuse SP500/NQ100 scheme)
    allowed_syms: Optional[Set[str]] = None
    sf_mode = os.getenv('SYMBOL_FILTER', 'SP500,NQ100').strip()
    if sf_mode and sf_mode != '0':
        root = Path(__file__).resolve().parent.parent
        files = []
        if 'SP500' in sf_mode.upper():
            files.append(Path(os.getenv('SP500_FILE', str(root / 'data' / 'sp500.txt'))))
        if 'NQ100' in sf_mode.upper() or 'NASDAQ100' in sf_mode.upper():
            files.append(Path(os.getenv('NQ100_FILE', str(root / 'data' / 'nq100.txt'))))
        tmp: Set[str] = set()
        for f in files:
            tmp |= _read_symbols_file(f)
        if tmp:
            allowed_syms = tmp
            log(f"Symbol whitelist enabled for CheddarFlow: {len(allowed_syms)} symbols (mode={sf_mode})")
        else:
            log(f"Symbol whitelist requested (mode={sf_mode}) but lists missing/empty; filter disabled for CheddarFlow")

    min_algo = float(os.getenv('CHEDDAR_ALGO_MIN', os.getenv('ALGO_MIN', '0')))
    poll_s = float(os.getenv('WATCH_POLL_SECONDS', '2'))
    out_file = os.getenv('CHEDDAR_WATCH_OUT', str(LOG_DIR / 'flow.cheddar.jsonl'))

    scraper = CheddarFlowScraper(email=email, password=password, headless=headless)
    try:
        await scraper.login()
        # Optional one-time DOM snapshot (default on)
        try:
            if os.getenv('CHEDDAR_DOM_SNAPSHOT_ON_START', '1').strip() == '1':
                snap = await scraper.extract_dom_options(max_items=500)
                if snap:
                    p = Path(out_file)
                    p.parent.mkdir(parents=True, exist_ok=True)
                    with p.open('a', encoding='utf-8') as fp:
                        import json as _json
                        for it in snap:
                            fp.write(_json.dumps(it.__dict__, ensure_ascii=False) + '\n')
                    log(f"DOM snapshot wrote {len(snap)} rows -> {out_file}")
                else:
                    log("DOM snapshot found 0 rows (this is ok if the page hasn't populated yet)")
        except Exception as e:
            log(f"DOM snapshot error: {e}")
        log(f"Starting CheddarFlow watch: min_algo={min_algo}, poll={poll_s}s, out={out_file}")
        await scraper.watch(min_algo=min_algo, poll_seconds=poll_s, allowed_symbols=allowed_syms, out_path=Path(out_file))
        return 0
    finally:
        await scraper.close()


if __name__ == '__main__':
    try:
        rc = asyncio.run(main())
    except KeyboardInterrupt:
        print("\nInterrupted by user")
        rc = 130
    sys.exit(rc)
