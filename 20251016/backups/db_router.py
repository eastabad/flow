#!/usr/bin/env python3
import os
from pathlib import Path
from typing import Optional, Dict, Any


_use_pg_cached: Optional[bool] = None


def _use_pg() -> bool:
    global _use_pg_cached
    if _use_pg_cached is not None:
        return _use_pg_cached
    # Toggle via PG_ENABLE=1 and presence of DSN/creds
    flag = os.getenv('PG_ENABLE', '0').strip() == '1'
    if not flag:
        _use_pg_cached = False
        return False
    try:
        import pg_db  # type: ignore
        dsn_ok = pg_db.ensure_pg() is not None
        _use_pg_cached = bool(dsn_ok)
        return _use_pg_cached
    except Exception:
        _use_pg_cached = False
        return False


def ensure_db(db_path: Path):
    if _use_pg():
        # Postgres: initialization is done in ensure_pg()
        import pg_db  # type: ignore
        return pg_db.ensure_pg()
    else:
        from pool_db import ensure_db as _ensure
        return _ensure(db_path)


def add_flow_entry(conn, entry: Dict[str, Any], source: str = 'pipeline') -> Optional[int]:
    if _use_pg():
        import pg_db  # type: ignore
        return pg_db.pg_add_flow_entry(entry, source)
    else:
        from pool_db import add_flow_entry as _add
        _add(conn, entry, source=source)
        return None


def add_flow_details(conn, flow_row_id: Optional[int], observed_at: str, symbol: str, expiration: str, strike, cp: str, status: str, details: Optional[dict] = None, error: Optional[str] = None) -> Optional[int]:
    if _use_pg():
        import pg_db  # type: ignore
        return pg_db.pg_add_flow_details(flow_row_id, observed_at, symbol, expiration, strike, cp, status, details, error)
    else:
        from pool_db import add_flow_details_row as _add
        _add(conn, int(flow_row_id or 0), observed_at, symbol, expiration, strike, cp, status, details, error)
        return None


def add_flow_scored(conn, flow_row_id: Optional[int], observed_at: str, symbol: str, expiration: str, strike, cp: str, score: dict, filter_res: Optional[dict] = None) -> Optional[int]:
    if _use_pg():
        import pg_db  # type: ignore
        return pg_db.pg_add_flow_scored(flow_row_id, observed_at, symbol, expiration, strike, cp, score, filter_res)
    else:
        from pool_db import add_flow_score_row as _add
        _add(conn, int(flow_row_id or 0), observed_at, symbol, expiration, strike, cp, score, filter_res)
        return None


def get_undetailed_flows_recent(conn, minutes: int = 10, limit: int = 50, source_only: Optional[str] = None):
    if _use_pg():
        # Not implemented for Postgres path yet; caller should pass flows directly in pipeline
        return []
    else:
        from pool_db import get_undetailed_flows_recent as _get
        return _get(conn, minutes=minutes, limit=limit, source_only=source_only)


