#!/usr/bin/env python3
import os
import sys
import json
import argparse
from urllib import request as urlrequest
from urllib.error import URLError, HTTPError

def fmt_money(v):
    try:
        if v is None:
            return ""
        return f"${int(round(float(v))):,}"
    except Exception:
        try:
            return f"${int(v):,}"
        except Exception:
            return str(v)

def fmt_strike_cp(strike, cp):
    s = ""
    try:
        if strike is None:
            s = ""
        else:
            sf = float(strike)
            s = str(int(sf)) if abs(sf - int(sf)) < 1e-6 else ("{:.2f}".format(sf))
    except Exception:
        s = str(strike or "")
    c = (cp or "").strip().upper()
    return f"{s}{c}" if s or c else ""

def take(arr, n=3):
    try:
        return list(arr)[:n]
    except Exception:
        return []

def trim(text: str, limit=1000) -> str:
    try:
        return (text if len(text) <= limit else (text[:limit-3] + '...'))
    except Exception:
        return text

def build_embed(obj: dict) -> dict:
    # Support two shapes:
    # 1) realtime scored line: { total_score, ..., flow: {...}, [oi_dates], [oi_delta_series] }
    # 2) sim.result.json: { flow: {...}, score: {...} }
    if isinstance(obj, dict) and 'score' in obj and 'flow' in obj and isinstance(obj['score'], dict):
        scr = dict(obj['score'])
        flow = dict(obj.get('flow') or {})
        # copy surfaced fields if present at top-level in sim output
        if 'oi_dates' in obj and 'oi_dates' not in scr:
            scr['oi_dates'] = obj['oi_dates']
        if 'oi_delta_series' in obj and 'oi_delta_series' not in scr:
            scr['oi_delta_series'] = obj['oi_delta_series']
    else:
        scr = dict(obj)
        flow = dict(obj.get('flow') or {})
    title = f"{(flow.get('symbol') or '').upper()} {flow.get('expiration') or ''} {fmt_strike_cp(flow.get('strike'), flow.get('cp'))}".strip()
    # color by filter.signal_level
    color_map = { 'strong': 3066993, 'medium': 15844367, 'weak': 9807270 }
    level_key = str(((scr.get('filter') or {}).get('signal_level') or '')).lower()
    color = color_map.get(level_key, 9807270)
    total_score = scr.get('total_score')
    premium = flow.get('premium')
    signal_level = scr.get('signal_level') or (scr.get('filter') or {}).get('signal_level')
    order_type = flow.get('order_type')
    conditions = (flow.get('conditions') or '').replace('\n', ' · ')
    td = scr.get('trend_days')
    notes = scr.get('analysis_notes') or []
    oi_dates = scr.get('oi_dates') or ((scr.get('metrics') or {}).get('oi_dates') if isinstance(scr.get('metrics'), dict) else None) or []
    oi_deltas = scr.get('oi_delta_series') or ((scr.get('metrics') or {}).get('oi_delta_series') if isinstance(scr.get('metrics'), dict) else None) or []
    uw_ratios = scr.get('uw_ratios') or {}
    oi_dates_s = take(oi_dates, 10)
    oi_deltas_s = take(oi_deltas, 10)
    missing_details = not (oi_dates_s and oi_deltas_s)
    remarks_lines = []
    if missing_details:
        remarks_lines.append("details=missing")
    if td is not None:
        remarks_lines.append(f"trend_days: {td}")
    if notes:
        for n in notes:
            if n:
                remarks_lines.append(f"• {n}")
    # OI lists are moved to dedicated field 'OI+-' below; do not duplicate in remarks
    remarks_val = trim("\n".join(remarks_lines)) or "-"
    # footer (fixed as requested)
    footer_text = "TD AIassistant option"
    # build OI+/- field value
    oi_field_val = "-"
    try:
        if oi_dates_s and oi_deltas_s:
            def short(d):
                try:
                    parts = str(d).split('/')
                    return f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else str(d)
                except Exception:
                    return str(d)
            pairs = []
            for d, v in zip(oi_dates_s, oi_deltas_s):
                sign = "+" if isinstance(v, (int, float)) and v >= 0 else ""
                pairs.append(f"{short(d)}:{sign}{v}")
            # newline-separated for three lines
            oi_field_val = "\n".join(pairs)
    except Exception:
        pass
    # Build UW direction field value
    uw_field_val = "-"
    try:
        if uw_ratios:
            uw_field_val = (
                "vol(C/P)={:.2f}%/{:.2f}%\n"
                "prem(C/P)={:.2f}%/{:.2f}%"
            ).format(
                float(uw_ratios.get('volume_call_pct') or 0.0),
                float(uw_ratios.get('volume_put_pct') or 0.0),
                float(uw_ratios.get('premium_call_pct') or 0.0),
                float(uw_ratios.get('premium_put_pct') or 0.0),
            )
    except Exception:
        pass
    # Build fields list; place OI+- below remarks if available
    fields_list = [
        {"name": "Score", "value": str(total_score), "inline": True},
        {"name": "Premium", "value": fmt_money(premium), "inline": True},
        {"name": "Signal", "value": str(signal_level), "inline": True},
        {"name": "Type", "value": str(order_type), "inline": True},
        {"name": "Conditions", "value": conditions or "-", "inline": True},
        {"name": "备注", "value": remarks_val, "inline": False},
        {"name": "OI+-", "value": oi_field_val or '-', "inline": False},
        {"name": "Call/Put Flow Ratio", "value": uw_field_val or '-', "inline": False},
    ]
    embed = {
        "title": title,
        "color": color,
        "fields": fields_list,
        "footer": {"text": footer_text},
    }
    if embed.get('footer') is None:
        embed.pop('footer', None)
    return {"embeds": [embed]}

def post_json(url: str, payload: dict, timeout: float = 10.0) -> int:
    data = json.dumps(payload).encode('utf-8')
    req = urlrequest.Request(url, data=data, headers={"Content-Type": "application/json", "User-Agent": "curl/8.0.1"})
    with urlrequest.urlopen(req, timeout=timeout) as resp:
        code = getattr(resp, 'status', None) or getattr(resp, 'code', None)
        _ = resp.read()
        return int(code or 0)

def main():
    ap = argparse.ArgumentParser(description="Send a Discord embed built from a scored_pass line")
    ap.add_argument("--file", required=True, help="Path to score.cheddar.realtime.jsonl or similar")
    ap.add_argument("--line", type=int, default=1, help="1-based line number to send (default: 1)")
    ap.add_argument("--url", default=(os.getenv("OUT_WEBHOOK_DISCORD", "") or os.getenv("CHEDDAR_OUT_WEBHOOK_DISCORD", "")), help="Discord webhook URL")
    args = ap.parse_args()

    if not args.url:
        print("ERROR: --url not provided and OUT_WEBHOOK_DISCORD/CHEDDAR_OUT_WEBHOOK_DISCORD not set", file=sys.stderr)
        sys.exit(2)

    obj = None
    try:
        # If it's a .jsonl file, parse the specified line; if it's a .json, load entire file
        if args.file.endswith('.jsonl'):
            with open(args.file, 'r', encoding='utf-8') as fp:
                for i, line in enumerate(fp, start=1):
                    if i == args.line:
                        obj = json.loads(line)
                        break
        else:
            with open(args.file, 'r', encoding='utf-8') as fp:
                obj = json.load(fp)
    except Exception:
        pass
    if obj is None:
        print("ERROR: cannot parse input file (json or jsonl)", file=sys.stderr)
        sys.exit(3)

    payload = build_embed(obj)
    code = post_json(args.url, payload)
    if 200 <= code < 300:
        print(f"OK {code}")
    else:
        print(f"NON-2XX {code}")

if __name__ == "__main__":
    try:
        main()
    except (URLError, HTTPError) as e:
        code = getattr(e, 'code', None)
        print(f"FAILED: {e} code={code}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
