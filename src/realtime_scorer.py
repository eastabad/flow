#!/usr/bin/env python3
import os
import sys
import json
import time
from pathlib import Path
from datetime import datetime, timezone

try:
    from dotenv import load_dotenv  # type: ignore
except Exception:
    def load_dotenv(*args, **kwargs):
        return None

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.append(str(Path(__file__).resolve().parents[1] / 'scripts'))

from score_option import build_option_input_from_sources, calculate_option_score  # type: ignore
from uw_client import (
    fetch_contract_historic,
    historic_to_history_table,
    fetch_intraday,
    to_details_like,
    fetch_flow_per_strike,
    summarize_flow_per_strike,
)  # type: ignore
try:
    from send_discord_embed import build_embed as _build_embed, post_json as _post_json  # type: ignore
except Exception:
    _build_embed = None
    _post_json = None


def parse_json_line(line: str):
    try:
        return json.loads(line)
    except Exception:
        try:
            cleaned = line.replace('NaN', 'null').replace('Infinity', 'null').replace('-Infinity', 'null')
            return json.loads(cleaned)
        except Exception:
            return None


def _to_iso_date(exp: str) -> str:
    s = (exp or '').strip()
    if not s:
        return ''
    # Try MM/DD/YYYY
    if '/' in s:
        try:
            m, d, y = s.split('/')[:3]
            y = int(y)
            m = int(m)
            d = int(d)
            return f"{y:04d}-{m:02d}-{d:02d}"
        except Exception:
            pass
    return s


def days_to_expiration(exp: str) -> int:
    try:
        iso = _to_iso_date(str(exp or ''))
        if not iso:
            return 0
        y, m, d = [int(x) for x in iso.split('-')[:3]]
        today = datetime.now(timezone.utc).date()
        target = datetime(y, m, d, tzinfo=timezone.utc).date()
        delta = (target - today).days
        return int(delta)
    except Exception:
        return 0


def tail_file(path: Path, start_pos: int = 0):
    with path.open('r', encoding='utf-8') as fp:
        fp.seek(start_pos)
        while True:
            pos = fp.tell()
            line = fp.readline()
            if not line:
                time.sleep(0.5)
                fp.seek(pos)
                continue
            yield fp.tell(), line


def main() -> int:
    load_dotenv()
    log_dir = Path(os.getenv('LOG_DIR', 'logs')).expanduser().resolve()
    log_dir.mkdir(parents=True, exist_ok=True)
    flow_file = log_dir / 'flow.cheddar.realtime.jsonl'
    score_all = log_dir / 'score.cheddar.realtime.all.jsonl'
    score_pass = log_dir / 'score.cheddar.realtime.jsonl'

    if not flow_file.exists():
        print('ERR: flow file not found', file=sys.stderr)
        return 2

    try:
        catchup_bytes = int(os.getenv('SCORER_CATCHUP_BYTES', '2097152'))
    except Exception:
        catchup_bytes = 2097152

    size = flow_file.stat().st_size
    start = max(0, size - catchup_bytes)

    # thresholds & modes
    try:
        pre_min = int(os.getenv('UW_PRE_MIN', os.getenv('PREFILTER_MIN_SCORE', '0')))
    except Exception:
        pre_min = 0
    try:
        final_min = int(os.getenv('UW_FINAL_MIN', os.getenv('FINAL_MIN_SCORE', '65')))
    except Exception:
        final_min = 65
    try:
        force_hist = (os.getenv('UW_FORCE_HISTORIC', '1').strip() == '1')
    except Exception:
        force_hist = True
    try:
        test_no_filter = (os.getenv('UW_TEST_NO_FILTER', '0').strip() == '1')
    except Exception:
        test_no_filter = False
    try:
        min_dte_days = int(os.getenv('MIN_DTE_DAYS', '1'))  # must be > 0 days by default
    except Exception:
        min_dte_days = 1

    webhook = (os.getenv('CHEDDAR_OUT_WEBHOOK_DISCORD', '').strip() or os.getenv('OUT_WEBHOOK_DISCORD', '').strip())
    # Only fetch UW details after prefilter passed
    try:
        details_after_pref = (os.getenv('UW_DETAILS_AFTER_PREFILTER', '1').strip() == '1')
    except Exception:
        details_after_pref = True

    # Rate limit & cache for UW calls
    try:
        min_interval = float(os.getenv('UW_MIN_INTERVAL_SEC', '20'))
    except Exception:
        min_interval = 20.0
    try:
        cache_ttl = float(os.getenv('UW_CACHE_TTL_SEC', '600'))
    except Exception:
        cache_ttl = 600.0
    uw_last: dict[str, float] = {}
    uw_cache: dict[str, tuple[float, object]] = {}

    def _get_cached(key: str):
        now = time.time()
        tval = uw_cache.get(key)
        if not tval:
            return None
        ts, val = tval
        if now - ts > cache_ttl:
            uw_cache.pop(key, None)
            return None
        return val

    def _put_cache(key: str, val: object):
        uw_cache[key] = (time.time(), val)

    def _rate_limited(key: str) -> bool:
        now = time.time()
        last = uw_last.get(key, 0.0)
        if (now - last) < min_interval:
            return True
        uw_last[key] = now
        return False

    # Consume lines and write scoring for each
    for pos, line in tail_file(flow_file, start):
        flow = parse_json_line(line)
        if not isinstance(flow, dict):
            continue
        # Expiration day filter
        try:
            dte = days_to_expiration(flow.get('expiration'))
        except Exception:
            dte = 0
        if dte < min_dte_days:
            # Skip flows expiring today or earlier
            continue
        # 1) flow-only score (always write to ALL)
        try:
            scr1 = calculate_option_score(build_option_input_from_sources(flow, None))
        except Exception:
            scr1 = {}
        try:
            with score_all.open('a', encoding='utf-8') as fp:
                fp.write(json.dumps({'stage': 'flow_only', 'flow': flow, **(scr1 or {})}, ensure_ascii=False) + '\n')
        except Exception:
            pass

        # prefilter
        try:
            s1 = int(scr1.get('total_score') or 0)
        except Exception:
            s1 = 0
        if (not test_no_filter) and (s1 < pre_min):
            # no UW fetch if configured only-after-prefilter
            if details_after_pref:
                continue

        # 2) fetch UW details (historic preferred)
        details = None
        try:
            sym = str(flow.get('symbol') or '').upper()
            exp = str(flow.get('expiration') or '')
            strike = flow.get('strike')
            cp = str(flow.get('cp') or '').upper()
            # rate-limited historic
            key_hist = f"hist|{sym}|{exp}|{strike}|{cp}"
            cached = _get_cached(key_hist)
            if cached is not None:
                rows = cached
            else:
                if _rate_limited(key_hist):
                    rows = None
                else:
                    rows = fetch_contract_historic(sym, exp, strike, cp)
                    if rows:
                        _put_cache(key_hist, rows)
            details = historic_to_history_table(rows)
        except Exception:
            details = None
        if details is None and (not force_hist):
            try:
                # rate-limited intraday
                key_intra = f"intra|{sym}|{exp}|{strike}|{cp}"
                cached = _get_cached(key_intra)
                if cached is not None:
                    uw = cached  # type: ignore
                else:
                    if _rate_limited(key_intra):
                        uw = None
                    else:
                        uw = fetch_intraday(sym, exp, strike, cp)
                        if uw:
                            _put_cache(key_intra, uw)
                details = to_details_like(uw)
            except Exception:
                details = None

        # 3) rescore with details
        try:
            scr2 = calculate_option_score(build_option_input_from_sources(flow, details))
        except Exception:
            scr2 = {}
        # attach UW direction ratios
        try:
            key_fps = f"fps|{sym}"
            cached = _get_cached(key_fps)
            if cached is not None:
                fps = cached  # type: ignore
            else:
                if _rate_limited(key_fps):
                    fps = None
                else:
                    fps = fetch_flow_per_strike(sym)
                    if fps:
                        _put_cache(key_fps, fps)
            summ = summarize_flow_per_strike(fps or []) if fps else None
            if isinstance(summ, dict):
                scr2['uw_ratios'] = (summ.get('ratios') or {})
        except Exception:
            pass
        try:
            with score_all.open('a', encoding='utf-8') as fp:
                fp.write(json.dumps({'stage': 'with_details', 'flow': flow, **(scr2 or {})}, ensure_ascii=False) + '\n')
        except Exception:
            pass

        # 4) pass to next stage (and Discord)
        try:
            s2 = int(scr2.get('total_score') or 0)
        except Exception:
            s2 = 0
        if (test_no_filter or s2 >= final_min):
            try:
                with score_pass.open('a', encoding='utf-8') as pfp:
                    pfp.write(json.dumps({'flow': flow, **(scr2 or {})}, ensure_ascii=False) + '\n')
            except Exception:
                pass
            if webhook and _build_embed and _post_json:
                try:
                    payload = _build_embed({'flow': flow, 'score': scr2})
                    _ = _post_json(webhook, payload)
                except Exception:
                    pass

    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)


