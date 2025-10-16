#!/usr/bin/env python3
import os
import json
import time
from typing import Optional, Dict, Any
from urllib import request as urlrequest
from urllib.parse import urlencode


def _auth_header() -> dict:
    token = (os.getenv('UW_API_TOKEN') or os.getenv('UNUSUALWHALES_TOKEN') or '').strip()
    if not token:
        return {}
    return {"Authorization": f"Bearer {token}"}


def _base_url() -> str:
    return os.getenv('UW_BASE_URL', 'https://api.unusualwhales.com').rstrip('/')


def _intraday_path() -> str:
    # Default path for intraday contract endpoint with path param {id}
    # Per docs: /api/option-contract/{id}/intraday
    return os.getenv('UW_INTRADAY_PATH', '/api/option-contract/{id}/intraday')


def _to_iso_date(expiration: str) -> str:
    s = (expiration or '').strip()
    if not s:
        return s
    # Try MM/DD/YYYY
    if '/' in s:
        try:
            m, d, y = s.split('/')[:3]
            return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
        except Exception:
            pass
    # Already ISO
    return s


def _to_occ_contract(symbol: str, expiration: str, strike, cp: str) -> Optional[str]:
    try:
        # OCC/OSI 21-char: ROOT(1-6, no spaces) + YYMMDD(6) + C/P(1) + STRIKE(8 with 3 decimals impl)
        sym = (symbol or '').upper().strip()
        if not sym:
            return None
        # date to yymmdd
        iso = _to_iso_date(expiration)
        y, m, d = iso.split('-')[:3]
        yymmdd = f"{int(y)%100:02d}{int(m):02d}{int(d):02d}"
        cpv = 'C' if str(cp or '').upper().startswith('C') else 'P'
        # strike scaled by 1000 in 8 digits
        f = float(strike or 0)
        scaled = int(round(f * 1000))
        strike8 = f"{scaled:08d}"
        root = sym[:6]  # no padding spaces for HTTP path usage
        return f"{root}{yymmdd}{cpv}{strike8}"
    except Exception:
        return None


def _http_get_json(full_url: str, headers: dict, timeout: float) -> Optional[dict]:
    req = urlrequest.Request(full_url, headers=headers)
    with urlrequest.urlopen(req, timeout=timeout) as resp:
        code = getattr(resp, 'status', None) or getattr(resp, 'code', None)
        data = resp.read().decode('utf-8', errors='ignore')
        if int(code or 0) // 100 != 2:
            return None
        try:
            return json.loads(data)
        except Exception:
            return None


def fetch_intraday(symbol: str, expiration: str, strike, cp: str, timeout: float = 10.0) -> Optional[dict]:
    """Fetch intraday contract data from UnusualWhales.

    Env requirements:
      - UW_API_TOKEN (Bearer token)
      - UW_BASE_URL (optional)
      - UW_INTRADAY_PATH (optional)

    Notes:
      - We attempt common parameter names; if UW introduces different names, you can pass UW_QS_TEMPLATE JSON in env.
    """
    headers = {"Content-Type": "application/json", "User-Agent": "curl/8.0.1"}
    headers.update(_auth_header())
    if 'Authorization' not in headers:
        return None
    sym = str(symbol or '').upper()
    cpv = str(cp or '').upper()
    opt_type = 'call' if cpv in {'C','CALL'} else 'put' if cpv in {'P','PUT'} else cpv.lower()
    iso = _to_iso_date(str(expiration or ''))
    # Optional override via template JSON (querystring mode)
    try:
        tmpl = os.getenv('UW_QS_TEMPLATE', '').strip()
        if tmpl:
            obj = json.loads(tmpl)
            if isinstance(obj, dict):
                qs = {**obj}
                qs.setdefault('symbol', sym)
                qs.setdefault('expiration', iso)
                qs.setdefault('strike', str(strike if strike is not None else ''))
                qs.setdefault('type', opt_type)
                url = _base_url() + _intraday_path()
                return _http_get_json(url + ('?' + urlencode(qs)), headers, timeout)
    except Exception:
        pass
    # Path-param mode per docs
    occ = _to_occ_contract(sym, iso, strike, cpv)
    if occ:
        base = _base_url()
        path = _intraday_path().replace('{id}', occ)
        # optional date param
        qs = {}
        d = os.getenv('UW_DATE', '').strip()
        if d:
            qs['date'] = d
        full = base + path + (('?' + urlencode(qs)) if qs else '')
        try:
            out = _http_get_json(full, headers, timeout)
            if isinstance(out, dict):
                return out
        except Exception:
            pass
    # Fallback: query symbol+expiration+strike+type at same path if server supports
    try:
        base = _base_url()
        path = _intraday_path()
        qs2 = {'symbol': sym, 'expiration': iso, 'strike': str(strike if strike is not None else ''), 'type': opt_type}
        out = _http_get_json(base + path + ('?' + urlencode(qs2)), headers, timeout)
        if isinstance(out, dict):
            return out
    except Exception:
        pass
    return None


def _to_int_safe(v):
    try:
        s = str(v).replace(',', '').strip()
        if s == '' or s.lower() == 'none':
            return 0
        if '.' in s:
            return int(round(float(s)))
        return int(s)
    except Exception:
        try:
            return int(float(v))
        except Exception:
            return 0


def _to_iv_str(v):
    try:
        s = str(v).replace('%','').strip()
        x = float(s)
        return f"{x:.2f}%"
    except Exception:
        return str(v) if v is not None else '--'


def _pick_date(row):
    for k in ('date','day','trading_date','time','timestamp','datetime'):
        val = row.get(k)
        if val:
            return str(val)
    return ''


def to_details_like(intraday: Optional[dict]) -> Optional[dict]:
    """Convert UnusualWhales intraday response into a minimal details-like dict
    compatible with option_scoring.build_option_input_from_sources.

    Expected fields: we try to map a list of time points to a 'history_table' array
    with keys: date, volume, oi, oi_delta, iv.
    """
    if not isinstance(intraday, dict):
        return None
    # Try common shapes: {'data': [...]} or top-level list
    items = None
    for key in ('data', 'results', 'points', 'intraday'):
        v = intraday.get(key) if isinstance(intraday, dict) else None
        if isinstance(v, list) and v:
            items = v
            break
    if items is None and isinstance(intraday, list):
        items = intraday
    if not isinstance(items, list) or not items:
        return None
    hist = []
    prev_oi = None
    for row in items[:30]:
        try:
            dt = _pick_date(row)
            vol = _to_int_safe(row.get('volume') or row.get('vol') or row.get('total_volume') or 0)
            oi = _to_int_safe(row.get('open_interest') or row.get('oi') or 0)
            iv = _to_iv_str(row.get('iv') or row.get('implied_volatility') or row.get('IV') or '--')
            oi_delta = 0 if (prev_oi is None) else (oi - prev_oi)
            prev_oi = oi
            hist.append({
                'date': dt,
                'volume': f"{vol}",
                'oi': f"{oi}",
                'oi_delta': f"{oi_delta:+d}",
                'close': '--',
                'iv': iv,
            })
        except Exception:
            continue
    if not hist:
        return None
    return {'history_table': hist}


def fetch_flow_per_strike(ticker: str, date_iso: Optional[str] = None, timeout: float = 10.0) -> Optional[list]:
    headers = {"Accept": "application/json, text/plain", "User-Agent": "curl/8.0.1"}
    headers.update(_auth_header())
    if 'Authorization' not in headers:
        return None
    t = (ticker or '').upper().strip()
    base = _base_url()
    path = f"/api/stock/{t}/flow-per-strike"
    qs = {}
    if date_iso:
        qs['date'] = date_iso
    full = base + path + (('?' + urlencode(qs)) if qs else '')
    try:
        obj = _http_get_json(full, headers, timeout)
        if isinstance(obj, list):
            return obj
        if isinstance(obj, dict):
            # new shape: {'chains': [...]}
            d = obj.get('chains') or obj.get('data')
            if isinstance(d, list):
                return d
    except Exception:
        pass
    return None


def fetch_contract_historic(symbol: str, expiration: str, strike, cp: str, limit: Optional[int] = None, timeout: float = 10.0) -> Optional[list]:
    """Fetch contract-level historical daily aggregates using /api/option-contract/{id}/historic
    Returns a list of daily rows if available.
    """
    headers = {"Accept": "application/json, text/plain", "User-Agent": "curl/8.0.1"}
    headers.update(_auth_header())
    if 'Authorization' not in headers:
        return None
    sym = str(symbol or '').upper()
    iso = _to_iso_date(str(expiration or ''))
    cpv = str(cp or '').upper()
    occ = _to_occ_contract(sym, iso, strike, cpv)
    if not occ:
        return None
    base = _base_url()
    path = f"/api/option-contract/{occ}/historic"
    qs = {}
    if isinstance(limit, int) and limit >= 1:
        qs['limit'] = str(limit)
    full = base + path + (('?' + urlencode(qs)) if qs else '')
    try:
        obj = _http_get_json(full, headers, timeout)
        if isinstance(obj, list):
            return obj
        if isinstance(obj, dict):
            # Support multiple shapes from UW API
            # Newer: {'chains': [...]} ; Older: {'data': [...]} ; Rare: top-level list
            d = obj.get('chains')
            if isinstance(d, list):
                return d
            d = obj.get('data')
            if isinstance(d, list):
                return d
    except Exception:
        pass
    return None


def historic_to_history_table(rows: Optional[list]) -> Optional[dict]:
    if not isinstance(rows, list) or not rows:
        return None
    # Sort ascending by date to compute delta = current - previous day
    def _date_key(r):
        try:
            s = str(_pick_date(r))
            if '/' in s:
                m,d,y = s.split('/')[:3]
                y = int(y) if len(y)==4 else (2000+int(y))
                return (y,int(m),int(d))
            if '-' in s:
                y,m,d = s.split('-')[:3]
                return (int(y),int(m),int(d))
        except Exception:
            pass
        return (0,0,0)
    rows_sorted = sorted(list(rows), key=_date_key)

    tmp = []
    prev_oi = None
    for r in rows_sorted:
        try:
            dt = _pick_date(r)
            vol = _to_int_safe(r.get('vol') or r.get('volume') or 0)
            oi = _to_int_safe(r.get('oi') or r.get('open_interest') or 0)
            iv = _to_iv_str(r.get('iv') or r.get('implied_volatility') or '--')
            oi_delta = 0 if prev_oi is None else (oi - prev_oi)
            prev_oi = oi
            tmp.append({'date': dt, 'volume': f"{vol}", 'oi': f"{oi}", 'oi_delta': f"{oi_delta:+d}", 'close': str(r.get('close') or r.get('last_price') or '--'), 'iv': iv})
        except Exception:
            continue
    # Return in descending order (latest first) to match UI
    out = list(reversed(tmp))
    return {'history_table': out}

def summarize_flow_per_strike(rows: list) -> Optional[dict]:
    if not isinstance(rows, list) or not rows:
        return None
    # Accumulate totals
    cp = {
        'call': {
            'premium': 0.0,
            'premium_ask': 0.0,
            'premium_bid': 0.0,
            'volume': 0,
            'volume_ask': 0,
            'volume_bid': 0,
            'trades': 0,
        },
        'put': {
            'premium': 0.0,
            'premium_ask': 0.0,
            'premium_bid': 0.0,
            'volume': 0,
            'volume_ask': 0,
            'volume_bid': 0,
            'trades': 0,
        },
    }
    def to_f(x):
        try:
            return float(str(x))
        except Exception:
            return 0.0
    def to_i(x):
        try:
            return int(float(str(x)))
        except Exception:
            return 0
    for r in rows:
        side = 'call'  # infer from field presence; rows contain both call/put aggregated per strike
        # Add both sides per row
        cp['call']['premium'] += to_f(r.get('call_premium'))
        cp['call']['premium_ask'] += to_f(r.get('call_premium_ask_side'))
        cp['call']['premium_bid'] += to_f(r.get('call_premium_bid_side'))
        cp['call']['volume'] += to_i(r.get('call_volume'))
        cp['call']['volume_ask'] += to_i(r.get('call_volume_ask_side'))
        cp['call']['volume_bid'] += to_i(r.get('call_volume_bid_side'))
        cp['call']['trades'] += to_i(r.get('call_trades'))
        cp['put']['premium'] += to_f(r.get('put_premium'))
        cp['put']['premium_ask'] += to_f(r.get('put_premium_ask_side'))
        cp['put']['premium_bid'] += to_f(r.get('put_premium_bid_side'))
        cp['put']['volume'] += to_i(r.get('put_volume'))
        cp['put']['volume_ask'] += to_i(r.get('put_volume_ask_side'))
        cp['put']['volume_bid'] += to_i(r.get('put_volume_bid_side'))
        cp['put']['trades'] += to_i(r.get('put_trades'))
    # Ratios
    total_vol = cp['call']['volume'] + cp['put']['volume']
    total_prem = cp['call']['premium'] + cp['put']['premium']
    vol_call_pct = (cp['call']['volume'] / total_vol * 100.0) if total_vol > 0 else 0.0
    vol_put_pct = 100.0 - vol_call_pct if total_vol > 0 else 0.0
    prem_call_pct = (cp['call']['premium'] / total_prem * 100.0) if total_prem > 0 else 0.0
    prem_put_pct = 100.0 - prem_call_pct if total_prem > 0 else 0.0
    return {
        'volume_total': total_vol,
        'premium_total': total_prem,
        'call': cp['call'],
        'put': cp['put'],
        'ratios': {
            'volume_call_pct': vol_call_pct,
            'volume_put_pct': vol_put_pct,
            'premium_call_pct': prem_call_pct,
            'premium_put_pct': prem_put_pct,
        }
    }


