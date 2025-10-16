#!/usr/bin/env python3
import os
import asyncio
from pathlib import Path
from cheddarflow import CheddarFlowScraper, LOG_DIR, log

try:
    from dotenv import load_dotenv  # type: ignore
except Exception:
    def load_dotenv(*args, **kwargs):
        return None

async def main():
    load_dotenv()
    email = os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')
    password = os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')
    if not email or not password:
        log("Missing credentials: set CHEDDAR_EMAIL/CHEDDAR_PASS or FLOW_EMAIL/FLOW_PASS")
        return 2
    headless = (os.getenv('HEADLESS','1').strip() == '1')
    sc = CheddarFlowScraper(email=email, password=password, headless=headless)
    try:
        await sc.login()
        await sc.goto_realtime(os.getenv('CHEDDAR_REALTIME_URL'))
        # ensure there are rows
        rows = await sc.extract_dom_options(max_items=50)
        if not rows:
            log("No rows parsed from DOM; aborting")
            return 1
        # Open row menu and click Order details to trigger the exact details GraphQL
        try:
            ok = await sc._open_row_menu_click_details(0)
            if ok:
                await asyncio.sleep(2.5)
                log("Opened Order details via UI; check logs/graphql-captures.jsonl for captured GraphQL")
                return 0
        except Exception:
            pass
        log("Fallback: simple row click")
        try:
            await sc.page.evaluate("() => { const row = document.querySelector('.ag-center-cols-container .ag-row'); if(row){ row.click(); return true;} return false; }")
        except Exception:
            pass
        await asyncio.sleep(1.5)
        return 0
    finally:
        try:
            await sc.close()
        except Exception:
            pass

if __name__ == '__main__':
    try:
        rc = asyncio.run(main())
    except KeyboardInterrupt:
        print("\nInterrupted")
        rc = 130
    except Exception as e:
        print(f"ERROR: {e}")
        rc = 1
    raise SystemExit(rc)
