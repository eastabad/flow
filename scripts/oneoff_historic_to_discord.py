#!/usr/bin/env python3
import os
import sys
import json
from pathlib import Path
from urllib import request as urlrequest
from urllib.parse import urlencode

try:
    from dotenv import load_dotenv  # type: ignore
except Exception:  # pragma: no cover
    def load_dotenv(*args, **kwargs):
        return None


def to_iso(exp: str) -> str:
    s = (exp or '').strip()
    if '/' in s:
        m, d, y = s.split('/')[:3]
        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
    return s


def to_occ(symbol: str, expiration_iso: str, strike, cp: str) -> str:
    sym = symbol.upper().strip()
    y, m, d = expiration_iso.split('-')[:3]
    yymmdd = f"{int(y)%100:02d}{int(m):02d}{int(d):02d}"
    cpv = 'C' if cp.upper().startswith('C') else 'P'
    scaled = int(round(float(strike) * 1000))
    strike8 = f"{scaled:08d}"
    return f"{sym[:6]}{yymmdd}{cpv}{strike8}"


def fetch_historic(occ: str, token: str, limit: int = 10):
    url = f"https://api.unusualwhales.com/api/option-contract/{occ}/historic?" + urlencode({'limit': str(limit)})
    req = urlrequest.Request(url, headers={
        'Authorization': f'Bearer {token}',
        'Accept': 'application/json, text/plain',
        'User-Agent': 'curl/8.0.1',
    })
    with urlrequest.urlopen(req, timeout=12) as resp:
        if int(resp.status) // 100 != 2:
            return None
        body = resp.read().decode('utf-8', 'ignore')
        try:
            return json.loads(body)
        except Exception:
            return None


def main():
    load_dotenv()
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / 'src'))
    from option_scoring import build_option_input_from_sources, calculate_option_score  # type: ignore
    from send_discord_embed import build_embed, post_json  # type: ignore

    symbol = os.getenv('ONEOFF_SYMBOL', 'NVDA')
    expiration = os.getenv('ONEOFF_EXP', '10/24/2025')
    strike = float(os.getenv('ONEOFF_STRIKE', '175'))
    cp = os.getenv('ONEOFF_CP', 'P')

    token = (os.getenv('UW_API_TOKEN') or os.getenv('UNUSUALWHALES_TOKEN') or '').strip()
    if not token:
        print('NO_UW_TOKEN', file=sys.stderr)
        sys.exit(2)
    iso = to_iso(expiration)
    occ = to_occ(symbol, iso, strike, cp)

    # Fetch via OCC historic endpoint and compute ΔOI with ascending sort
    obj = fetch_historic(occ, token, limit=int(os.getenv('ONEOFF_LIMIT','10')))
    chains = (obj or {}).get('chains') or []
    def _k(r):
        try:
            s = str(r.get('date') or '')
            if '-' in s:
                y,m,d = s.split('-')[:3]
                return (int(y),int(m),int(d))
        except Exception:
            pass
        return (0,0,0)
    chains_sorted = sorted(chains, key=_k)  # oldest -> newest
    details = {'history_table': []}
    oi_dates = []
    oi_deltas = []
    prev_oi = None
    for r in chains_sorted:
        try:
            date = str(r.get('date') or '')
            vol = int((r.get('volume') or 0) or 0)
            oi = int((r.get('open_interest') or 0) or 0)
            iv = r.get('implied_volatility')
            try:
                ivp = float(iv) * 100.0
                ivs = f"{ivp:.2f}%"
            except Exception:
                ivs = '--'
            oi_delta = 0 if prev_oi is None else (oi - prev_oi)
            prev_oi = oi
            details['history_table'].append({'date': date, 'volume': str(vol), 'oi': str(oi), 'oi_delta': f"{oi_delta:+d}", 'close': str(r.get('last_price') or '--'), 'iv': ivs})
            oi_dates.append(date)
            oi_deltas.append(oi_delta)
        except Exception:
            pass
    # Reverse to newest -> oldest for display
    details['history_table'] = list(reversed(details['history_table']))

    flow = {'symbol': symbol, 'expiration': expiration, 'strike': strike, 'cp': cp}
    score = calculate_option_score(build_option_input_from_sources(flow, details))
    payload = build_embed({'flow': flow, 'score': score})

    url = (os.getenv('CHEDDAR_OUT_WEBHOOK_DISCORD','').strip() or os.getenv('OUT_WEBHOOK_DISCORD','').strip())
    if not url:
        print('NO_WEBHOOK', file=sys.stderr)
        print(json.dumps({'flow': flow, 'score': score}, ensure_ascii=False, indent=2))
        sys.exit(3)
    code = post_json(url, payload)
    print(json.dumps({'discord': int(code), 'rows': len(details['history_table'])}, ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)


