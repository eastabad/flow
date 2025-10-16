#!/usr/bin/env python3
import os
from typing import List, Tuple


def validate_required() -> Tuple[bool, List[str]]:
    missing: List[str] = []
    # CheddarFlow credentials
    if not (os.getenv('CHEDDAR_EMAIL') or os.getenv('FLOW_EMAIL')):
        missing.append('CHEDDAR_EMAIL (or FLOW_EMAIL)')
    if not (os.getenv('CHEDDAR_PASS') or os.getenv('FLOW_PASS')):
        missing.append('CHEDDAR_PASS (or FLOW_PASS)')
    # Discord webhook (optional but recommended for notifications)
    if not (os.getenv('CHEDDAR_OUT_WEBHOOK_DISCORD') or os.getenv('OUT_WEBHOOK_DISCORD')):
        missing.append('CHEDDAR_OUT_WEBHOOK_DISCORD (or OUT_WEBHOOK_DISCORD)')
    # If PG is enabled, ensure DSN or components exist
    if (os.getenv('PG_ENABLE','0').strip() == '1'):
        if not (os.getenv('PG_DSN') or (os.getenv('PG_HOST') and os.getenv('PG_DB') and os.getenv('PG_USER') and os.getenv('PG_PASS'))):
            missing.append('PostgreSQL connection (PG_DSN or PG_HOST/PG_DB/PG_USER/PG_PASS)')
    return (len(missing) == 0), missing


