#!/usr/bin/env python3
import os
import json
from datetime import datetime, timezone
from typing import Optional, Dict, Any


_PG = None


def _dsn_from_env() -> Optional[str]:
    dsn = os.getenv('PG_DSN')
    if dsn:
        return dsn
    host = os.getenv('PG_HOST')
    db = os.getenv('PG_DB') or os.getenv('PG_DATABASE')
    user = os.getenv('PG_USER') or os.getenv('PG_USERNAME')
    pw = os.getenv('PG_PASS') or os.getenv('PG_PASSWORD')
    port = os.getenv('PG_PORT') or '5432'
    if host and db and user and pw:
        return f"host={host} port={port} dbname={db} user={user} password={pw}"
    return None


def ensure_pg():
    """Initialize a global psycopg connection and ensure tables exist.
    Idempotent. Uses env PG_DSN or PG_HOST/PG_DB/PG_USER/PG_PASS/PG_PORT.
    """
    global _PG
    if _PG is not None:
        return _PG
    dsn = _dsn_from_env()
    if not dsn:
        return None
    try:
        import psycopg
    except Exception:
        return None
    conn = psycopg.connect(dsn, autocommit=True)
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS flow_entry (
              id BIGSERIAL PRIMARY KEY,
              observed_at TIMESTAMPTZ NOT NULL,
              day DATE NOT NULL,
              symbol TEXT NOT NULL,
              fa_time TEXT,
              expiration TEXT,
              strike DOUBLE PRECISION,
              side TEXT,
              spot DOUBLE PRECISION,
              order_type TEXT,
              premium BIGINT,
              algo_score DOUBLE PRECISION,
              contracts BIGINT,
              fill_price DOUBLE PRECISION,
              volume BIGINT,
              open_interest BIGINT,
              source TEXT,
              extras JSONB
            );
            CREATE INDEX IF NOT EXISTS idx_pg_flow_day ON flow_entry(day);
            CREATE INDEX IF NOT EXISTS idx_pg_flow_symbol_day ON flow_entry(symbol, day);
            CREATE INDEX IF NOT EXISTS idx_pg_flow_obs ON flow_entry(observed_at);
            CREATE INDEX IF NOT EXISTS idx_pg_flow_algo ON flow_entry(algo_score);
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS flow_details (
              id BIGSERIAL PRIMARY KEY,
              flow_row_id BIGINT,
              observed_at TIMESTAMPTZ NOT NULL,
              symbol TEXT NOT NULL,
              expiration TEXT,
              strike DOUBLE PRECISION,
              cp TEXT,
              fetched_at TIMESTAMPTZ NOT NULL,
              status TEXT NOT NULL,
              details_json JSONB,
              error TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_pg_fdetails_flow ON flow_details(flow_row_id);
            CREATE INDEX IF NOT EXISTS idx_pg_fdetails_symbol_day ON flow_details(symbol, (observed_at::date));
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS flow_scored (
              id BIGSERIAL PRIMARY KEY,
              flow_row_id BIGINT,
              observed_at TIMESTAMPTZ NOT NULL,
              symbol TEXT NOT NULL,
              expiration TEXT,
              strike DOUBLE PRECISION,
              cp TEXT,
              scored_at TIMESTAMPTZ NOT NULL,
              total_score INT,
              signal_level TEXT,
              passed BOOLEAN,
              score_json JSONB,
              filter_json JSONB
            );
            CREATE INDEX IF NOT EXISTS idx_pg_fscored_flow ON flow_scored(flow_row_id);
            CREATE INDEX IF NOT EXISTS idx_pg_fscored_symbol_day ON flow_scored(symbol, (observed_at::date));
            CREATE INDEX IF NOT EXISTS idx_pg_fscored_passed ON flow_scored(passed);
            """
        )
    _PG = conn
    return _PG


def _now_iso_z() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def pg_add_flow_entry(entry: Dict[str, Any], source: str = 'pipeline') -> Optional[int]:
    conn = ensure_pg()
    if conn is None:
        return None
    # Inputs come with ISO timestamps; derive day from first 10 chars
    now = str(entry.get('observed_at') or '')
    if not now:
        now = _now_iso_z()
    day = (now[:10] if len(now) >= 10 else None)
    symbol = str(entry.get('symbol') or entry.get('ticker') or '').upper()
    extras = dict(entry.get('extras') or {})
    if entry.get('conditions'):
        extras.setdefault('conditions', entry.get('conditions'))
    if entry.get('cp'):
        extras.setdefault('cp', str(entry.get('cp')).upper())
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO flow_entry(
                  observed_at, day, symbol, fa_time, expiration, strike, side, spot,
                  order_type, premium, algo_score, contracts, fill_price, volume,
                  open_interest, source, extras
                ) VALUES (
                  to_timestamp(%s, 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'), %s, %s, %s, %s, %s, %s, %s,
                  %s, %s, %s, %s, %s, %s, %s, %s, %s
                ) RETURNING id
                """,
                [
                    now or None,
                    day,
                    symbol,
                    entry.get('time'),
                    entry.get('expiration'),
                    entry.get('strike'),
                    entry.get('side'),
                    entry.get('spot'),
                    entry.get('order_type'),
                    entry.get('premium'),
                    entry.get('algo_score'),
                    entry.get('contracts'),
                    entry.get('fill_price'),
                    entry.get('volume'),
                    entry.get('open_interest'),
                    source,
                    json.dumps(extras),
                ],
            )
            rid = cur.fetchone()[0]
            return int(rid)
    except Exception:
        return None


def pg_add_flow_details(flow_row_id: Optional[int], observed_at_iso: str, symbol: str, expiration: str, strike, cp: str, status: str, details: Optional[dict] = None, error: Optional[str] = None) -> Optional[int]:
    conn = ensure_pg()
    if conn is None:
        return None
    try:
        if not observed_at_iso:
            observed_at_iso = _now_iso_z()
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO flow_details(flow_row_id, observed_at, symbol, expiration, strike, cp, fetched_at, status, details_json, error)
                VALUES (
                  %s,
                  to_timestamp(%s, 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'),
                  %s,%s,%s,%s, NOW(), %s, %s, %s
                ) RETURNING id
                """,
                [
                    flow_row_id,
                    observed_at_iso or None,
                    symbol,
                    expiration,
                    strike,
                    cp,
                    status,
                    json.dumps(details or {}),
                    error,
                ],
            )
            rid = cur.fetchone()[0]
            return int(rid)
    except Exception:
        return None


def pg_add_flow_scored(flow_row_id: Optional[int], observed_at_iso: str, symbol: str, expiration: str, strike, cp: str, score: dict, filter_res: Optional[dict]) -> Optional[int]:
    conn = ensure_pg()
    if conn is None:
        return None
    try:
        if not observed_at_iso:
            observed_at_iso = _now_iso_z()
        total = int(score.get('total_score') or 0) if isinstance(score, dict) else 0
        sig = str(score.get('signal_level') or '') if isinstance(score, dict) else ''
        passed = bool((filter_res or {}).get('passed')) if isinstance(filter_res, dict) else False
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO flow_scored(flow_row_id, observed_at, symbol, expiration, strike, cp, scored_at, total_score, signal_level, passed, score_json, filter_json)
                VALUES (
                  %s, to_timestamp(%s, 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'), %s, %s, %s, %s,
                  NOW(), %s, %s, %s, %s, %s
                ) RETURNING id
                """,
                [
                    flow_row_id,
                    observed_at_iso or None,
                    symbol,
                    expiration,
                    strike,
                    cp,
                    total,
                    sig,
                    passed,
                    json.dumps(score or {}),
                    json.dumps(filter_res or {}),
                ],
            )
            rid = cur.fetchone()[0]
            return int(rid)
    except Exception:
        return None


