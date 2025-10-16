

#!/usr/bin/env python3
import sqlite3
from pathlib import Path
from typing import Iterable, Tuple, Optional
import json
import time
import datetime as dt

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ocr_observation (
  id INTEGER PRIMARY KEY,
  observed_at TEXT NOT NULL,           -- ISO timestamp UTC
  day TEXT NOT NULL,                   -- YYYY-MM-DD (UTC)
  ticker TEXT NOT NULL,
  source TEXT NOT NULL,                -- image filename/path hint
  extras TEXT                          -- JSON for future fields
);
CREATE INDEX IF NOT EXISTS idx_obs_day ON ocr_observation(day);
CREATE INDEX IF NOT EXISTS idx_obs_ticker_day ON ocr_observation(ticker, day);
CREATE INDEX IF NOT EXISTS idx_obs_src ON ocr_observation(source);

-- FlowAlgo realtime option flow entries
CREATE TABLE IF NOT EXISTS flow_entry (
  id INTEGER PRIMARY KEY,
  observed_at TEXT NOT NULL,
  day TEXT NOT NULL,
  symbol TEXT NOT NULL,
  fa_time TEXT,
  expiration TEXT,
  strike REAL,
  side TEXT,
  spot REAL,
  order_type TEXT,
  premium INTEGER,
  algo_score REAL,
  contracts INTEGER,
  fill_price REAL,
  volume INTEGER,
  open_interest INTEGER,
  source TEXT,
  extras TEXT
);
CREATE INDEX IF NOT EXISTS idx_flow_day ON flow_entry(day);
CREATE INDEX IF NOT EXISTS idx_flow_symbol_day ON flow_entry(symbol, day);
CREATE INDEX IF NOT EXISTS idx_flow_obs ON flow_entry(observed_at);
CREATE INDEX IF NOT EXISTS idx_flow_algo ON flow_entry(algo_score);

-- Details fetched per flow (UI/API normalized JSON)
CREATE TABLE IF NOT EXISTS flow_details (
  id INTEGER PRIMARY KEY,
  flow_row_id INTEGER NOT NULL,
  observed_at TEXT NOT NULL,
  symbol TEXT NOT NULL,
  expiration TEXT,
  strike REAL,
  cp TEXT,
  fetched_at TEXT NOT NULL,
  status TEXT NOT NULL,           -- 'ok' | 'err'
  details_json TEXT,              -- JSON when status='ok'
  error TEXT                      -- message when status='err'
);
CREATE INDEX IF NOT EXISTS idx_fdetails_flow ON flow_details(flow_row_id);
CREATE INDEX IF NOT EXISTS idx_fdetails_symbol_day ON flow_details(symbol, observed_at);

-- Scores computed after details fetched
CREATE TABLE IF NOT EXISTS flow_scored (
  id INTEGER PRIMARY KEY,
  flow_row_id INTEGER NOT NULL,
  observed_at TEXT NOT NULL,
  symbol TEXT NOT NULL,
  expiration TEXT,
  strike REAL,
  cp TEXT,
  scored_at TEXT NOT NULL,
  total_score INTEGER,
  signal_level TEXT,
  passed INTEGER,                -- 0/1
  score_json TEXT,               -- full score dict
  filter_json TEXT               -- filter evaluation dict (optional)
);
CREATE INDEX IF NOT EXISTS idx_fscored_flow ON flow_scored(flow_row_id);
CREATE INDEX IF NOT EXISTS idx_fscored_symbol_day ON flow_scored(symbol, observed_at);
"""


def utc_now_iso() -> str:
    return dt.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def utc_today_str() -> str:
    return dt.datetime.utcnow().strftime("%Y-%m-%d")


def ensure_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    for stmt in SCHEMA_SQL.strip().split(";\n"):
        s = stmt.strip()
        if s:
            conn.execute(s)
    conn.commit()
    return conn


def add_observations(conn: sqlite3.Connection, tickers: Iterable[str], source: str, when_iso: Optional[str]=None, day_override: Optional[str]=None, extras: Optional[dict]=None) -> int:
    """Insert a batch of observations.
    - when_iso: ISO timestamp for observed_at (default now UTC)
    - day_override: YYYY-MM-DD string; if provided, use as 'day' partition
    - extras: dict written as JSON into each row (e.g., {"batchId": "...", "listDate": "YYYY-MM-DD"})
    """
    now = when_iso or utc_now_iso()
    day = (day_override or now[:10]).strip()
    # preserve order and de-dup
    seen = set()
    uniq: list[str] = []
    for t in tickers:
        t2 = (str(t).upper().strip())
        if not t2:
            continue
        if t2 in seen:
            continue
        seen.add(t2)
        uniq.append(t2)
    rows = [(now, day, t2, source, json.dumps(extras or {})) for t2 in uniq]
    if not rows:
        return 0
    conn.executemany(
        "INSERT INTO ocr_observation(observed_at, day, ticker, source, extras) VALUES (?,?,?,?,?)",
        rows,
    )
    conn.commit()
    return len(rows)


def cleanup_retention(conn: sqlite3.Connection, days: int = 10) -> int:
    # Keep last N days inclusive (today + 9 prior)
    q = "DELETE FROM ocr_observation WHERE day < date('now','-? days')"
    # SQLite doesn't accept parameter inside date() modifiers; compute cutoff
    cutoff = (dt.datetime.utcnow() - dt.timedelta(days=days-1)).strftime("%Y-%m-%d")
    cur = conn.execute("DELETE FROM ocr_observation WHERE day < ?", (cutoff,))
    conn.commit()
    return cur.rowcount


def stats_for(conn: sqlite3.Connection, ticker: str, days: int = 10) -> Tuple[int,int]:
    cur = conn.execute(
        """
        SELECT COUNT(1) as hits, COUNT(DISTINCT day) as days
        FROM ocr_observation
        WHERE ticker = ? AND day >= date('now', ?)   -- inclusive window
        """,
        (ticker.upper(), f"-{days-1} days"),
    )
    row = cur.fetchone() or (0,0)
    return int(row[0] or 0), int(row[1] or 0)


def add_flow_entry(conn: sqlite3.Connection, entry: dict, source: str = 'flowalgo', when_iso: Optional[str]=None, day_override: Optional[str]=None, extras: Optional[dict]=None) -> int:
    now = when_iso or utc_now_iso()
    day = (day_override or now[:10])
    # Map dict fields safely
    def g(k, default=None):
        return entry.get(k, default)
    # Merge conditions into extras for downstream embed if provided
    extras_m = dict(extras or {})
    conds = g('conditions')
    try:
        if conds:
            extras_m.setdefault('conditions', conds)
    except Exception:
        pass
    # Persist cp for downstream embed title (strike+cp)
    try:
        cpv = g('cp')
        if cpv:
            extras_m.setdefault('cp', str(cpv).strip().upper())
    except Exception:
        pass
    row = (
        now,
        day,
        str(g('symbol') or g('ticker') or '').upper(),
        str(g('time') or ''),
        str(g('expiration') or ''),
        float(g('strike') or 0) if g('strike') not in (None, '') else None,
        str(g('side') or ''),
        float(g('spot') or 0) if g('spot') not in (None, '') else None,
        str(g('order_type') or ''),
        int(g('premium') or 0),
        float(g('algo_score') or 0) if g('algo_score') not in (None, '') else None,
        int(g('contracts') or 0),
        float(g('fill_price') or 0) if g('fill_price') not in (None, '') else None,
        int(g('volume') or 0),
        int(g('open_interest') or 0),
        source,
        json.dumps(extras_m)
    )
    conn.execute(
        """
        INSERT INTO flow_entry(
          observed_at, day, symbol, fa_time, expiration, strike, side, spot, order_type, premium,
          algo_score, contracts, fill_price, volume, open_interest, source, extras)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        row,
    )
    conn.commit()
    return 1

def top_stats(conn: sqlite3.Connection, days: int = 10, limit: int = 50):
    cur = conn.execute(
        """
        SELECT ticker, COUNT(1) as hits, COUNT(DISTINCT day) as days
        FROM ocr_observation
        WHERE day >= date('now', ?)
        GROUP BY ticker
        ORDER BY hits DESC, days DESC, ticker ASC
        LIMIT ?
        """,
        (f"-{days-1} days", limit),
    )
    return cur.fetchall()


def today_top(conn: sqlite3.Connection, day: Optional[str] = None, limit: int = 10):
    d = (day or utc_today_str())
    cur = conn.execute(
        """
        SELECT ticker, COUNT(1) AS hits
        FROM ocr_observation
        WHERE day = ?
        GROUP BY ticker
        ORDER BY hits DESC, ticker ASC
        LIMIT ?
        """,
        (d, limit),
    )
    return cur.fetchall()


def analyze_tickers(conn: sqlite3.Connection, tickers: Iterable[str], ref_day: Optional[str] = None, window_days: int = 10):
    """Return per-ticker stats for the last `window_days` ending at `ref_day` (YYYY-MM-DD or today if None).
    Output list of dicts: {ticker, hits10d, days10d, todayHits} sorted by hits10d desc then ticker.
    """
    # Normalize tickers and make parameter list
    tset = sorted({str(t).upper().strip() for t in tickers if str(t).strip()})
    if not tset:
        return []
    day = (ref_day or dt.datetime.utcnow().strftime("%Y-%m-%d"))
    # Prepare IN clause
    placeholders = ",".join(["?"] * len(tset))
    params_10d = tset + [day, f"-{window_days-1} day", day]
    sql_10d = f"""
        SELECT ticker, COUNT(*) AS hits10d, COUNT(DISTINCT day) AS days10d
        FROM ocr_observation
        WHERE ticker IN ({placeholders}) AND day BETWEEN date(?, ?) AND date(?)
        GROUP BY ticker
    """
    cur = conn.execute(sql_10d, params_10d)
    stat10d = {r[0]: {"hits10d": int(r[1] or 0), "days10d": int(r[2] or 0)} for r in cur.fetchall()}
    params_today = tset + [day]
    sql_today = f"""
        SELECT ticker, COUNT(*) AS todayHits
        FROM ocr_observation
        WHERE ticker IN ({placeholders}) AND day = ?
        GROUP BY ticker
    """
    cur = conn.execute(sql_today, params_today)
    today_map = {r[0]: int(r[1] or 0) for r in cur.fetchall()}
    out = []
    for tk in tset:
        d = stat10d.get(tk, {"hits10d": 0, "days10d": 0})
        out.append({
            "ticker": tk,
            "hits10d": d["hits10d"],
            "days10d": d["days10d"],
            "todayHits": today_map.get(tk, 0),
        })
    out.sort(key=lambda x: (-x["hits10d"], x["ticker"]))
    return out

# -----------------------------
# Flow processing helpers for decoupled pipeline
# -----------------------------

def get_undetailed_flows(conn: sqlite3.Connection, limit: int = 50, source_only: Optional[str] = None):
    sql = (
        "SELECT fe.id, fe.observed_at, fe.symbol, fe.expiration, fe.strike, fe.side, fe.spot, fe.open_interest, fe.volume, fe.contracts, fe.fill_price, fe.premium, fe.order_type, fe.fa_time, fe.extras AS extras "
        "FROM flow_entry fe "
        "WHERE NOT EXISTS (SELECT 1 FROM flow_details fd WHERE fd.flow_row_id = fe.id) "
    )
    params = []
    if source_only:
        sql += "AND fe.source = ? "
        params.append(str(source_only))
    sql += "ORDER BY fe.observed_at ASC LIMIT ?"
    params.append(int(limit))
    cur = conn.execute(sql, tuple(params))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def get_undetailed_flows_recent(conn: sqlite3.Connection, minutes: int = 10, limit: int = 50, source_only: Optional[str] = None):
    """Return undetailed flows observed within the last `minutes` minutes (UTC), oldest first.
    Uses observed_at >= datetime('now', ?), where ? is f'-{minutes} minutes'.
    """
    # Build base SQL
    sql = (
        "SELECT fe.id, fe.observed_at, fe.symbol, fe.expiration, fe.strike, fe.side, fe.spot, fe.open_interest, fe.volume, fe.contracts, fe.fill_price, fe.premium, fe.order_type, fe.fa_time, fe.extras AS extras "
        "FROM flow_entry fe "
        "WHERE fe.observed_at >= strftime('%Y-%m-%dT%H:%M:%SZ','now', ?) "
        "AND NOT EXISTS (SELECT 1 FROM flow_details fd WHERE fd.flow_row_id = fe.id) "
    )
    params = [f"-{int(minutes)} minutes"]
    if source_only:
        sql += "AND fe.source = ? "
        params.append(str(source_only))
    sql += "ORDER BY fe.observed_at ASC LIMIT ?"
    params.append(int(limit))
    cur = conn.execute(sql, tuple(params))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def add_flow_details_row(conn: sqlite3.Connection, flow_row_id: int, observed_at: str, symbol: str, expiration: str, strike, cp: str, status: str, details: Optional[dict] = None, error: Optional[str] = None) -> int:
    fetched_at = utc_now_iso()
    conn.execute(
        """
        INSERT INTO flow_details(flow_row_id, observed_at, symbol, expiration, strike, cp, fetched_at, status, details_json, error)
        VALUES (?,?,?,?,?,?,?,?,?,?)
        """,
        (int(flow_row_id), observed_at, symbol, expiration, strike, cp, fetched_at, status, json.dumps(details or {}), (error or None)),
    )
    conn.commit()
    return 1


def get_unscored_ready(conn: sqlite3.Connection, limit: int = 50):
    cur = conn.execute(
        """
SELECT fe.id as flow_row_id, fe.observed_at, fe.symbol, fe.expiration, fe.strike, fe.side, fe.spot, fe.order_type, fe.premium, fe.contracts, fe.fill_price, fe.volume, fe.open_interest, fe.extras AS extras,
               fd.details_json
        FROM flow_entry fe
        JOIN flow_details fd ON fd.flow_row_id = fe.id AND fd.status = 'ok'
        WHERE NOT EXISTS (
          SELECT 1 FROM flow_scored fs WHERE fs.flow_row_id = fe.id
        )
        ORDER BY fe.observed_at ASC
        LIMIT ?
        """,
        (int(limit),),
    )
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        try:
            d['details'] = json.loads(d.pop('details_json') or '{}')
        except Exception:
            d['details'] = {}
        rows.append(d)
    return rows


def add_flow_score_row(conn: sqlite3.Connection, flow_row_id: int, observed_at: str, symbol: str, expiration: str, strike, cp: str, score: dict, filter_res: Optional[dict] = None) -> int:
    scored_at = utc_now_iso()
    total = int(score.get('total_score') or 0) if isinstance(score, dict) else 0
    sig = str(score.get('signal_level') or '') if isinstance(score, dict) else ''
    passed = 1 if (filter_res or {}).get('passed') else 0
    conn.execute(
        """
        INSERT INTO flow_scored(flow_row_id, observed_at, symbol, expiration, strike, cp, scored_at, total_score, signal_level, passed, score_json, filter_json)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (int(flow_row_id), observed_at, symbol, expiration, strike, cp, scored_at, total, sig, passed, json.dumps(score or {}), json.dumps(filter_res or {})),
    )
    conn.commit()
    return 1
