#!/usr/bin/env python3
import os
import sys
import asyncio
from pathlib import Path
from typing import List, Set

from dotenv import load_dotenv
from cheddarflow import CheddarFlowScraper, OptionEntry, log, LOG_DIR

SNAP_LIMIT = 10

async def snapshot_once(limit: int = SNAP_LIMIT) -> List[OptionEntry]:
    load_dotenv()
    email = os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')
    password = os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')
    if not email or not password:
        log("Missing credentials for snapshot. Set CHEDDAR_EMAIL/CHEDDAR_PASS or FLOW_EMAIL/FLOW_PASS in .env")
        return []
    headless = os.getenv('HEADLESS','1').strip() == '1'

    scraper = CheddarFlowScraper(email=email, password=password, headless=headless)
    out: List[OptionEntry] = []
    try:
        await scraper.login()
        # Save body HTML for debugging selectors
        try:
            html = await scraper.page.content()
            phtml = LOG_DIR / 'cheddar-body.html'
            phtml.write_text(html[:1500000], encoding='utf-8')
            log(f"Saved CheddarFlow HTML -> {phtml}")
        except Exception:
            pass
        # Try up to 4 short attempts to gather enough rows from DOM
        attempts = 4
        for i in range(attempts):
            dom_rows = await scraper.extract_dom_options(max_items=500)
            out.extend(dom_rows)
            # Also merge any network-parsed rows
            try:
                net_rows = scraper._parse_options_from_json_buffers()  # type: ignore
                out.extend(net_rows)
            except Exception:
                pass
            # De-dup while keeping order
            seen = set()
            uniq: List[OptionEntry] = []
            for r in out:
                rid = f"{r.symbol}-{r.time}-{r.strike}-{r.side}"
                if rid in seen:
                    continue
                seen.add(rid)
                uniq.append(r)
            out = uniq
            if len(out) >= limit:
                break
            await asyncio.sleep(2)
        # Truncate to limit
        out = out[:limit]
        return out
    finally:
        try:
            await scraper.close()
        except Exception:
            pass

async def amain() -> int:
    try:
        rows = await snapshot_once(SNAP_LIMIT)
        p = LOG_DIR / 'flow.cheddar.snapshot.jsonl'
        if rows:
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open('w', encoding='utf-8') as fp:
                import json
                for r in rows:
                    fp.write(json.dumps(r.__dict__, ensure_ascii=False) + '\n')
            log(f"Snapshot captured {len(rows)} rows -> {p}")
        else:
            log("Snapshot captured 0 rows")
        return 0
    except Exception as e:
        log(f"Snapshot failed: {e}")
        return 1

if __name__ == '__main__':
    try:
        rc = asyncio.run(amain())
    except KeyboardInterrupt:
        print("\nInterrupted by user")
        rc = 130
    sys.exit(rc)
