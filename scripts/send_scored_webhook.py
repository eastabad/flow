#!/usr/bin/env python3
import os
import sys
import json
import argparse
from urllib import request as urlrequest
from urllib.error import URLError, HTTPError


def post_json(url: str, payload: dict, token: str | None = None, headers: dict | None = None, timeout: float = 10.0) -> int:
    data = json.dumps(payload).encode('utf-8')
    req = urlrequest.Request(url, data=data, headers={"Content-Type": "application/json", **({} if headers is None else headers)})
    if token:
        req.add_header("X-Webhook-Token", token)
    with urlrequest.urlopen(req, timeout=timeout) as resp:
        code = getattr(resp, 'status', None) or getattr(resp, 'code', None)
        _ = resp.read()
        return int(code or 0)


def sanitize_nan(obj):
    # Replace float('nan') with None recursively
    try:
        import math
        if isinstance(obj, float) and math.isnan(obj):
            return None
        if isinstance(obj, dict):
            return {k: sanitize_nan(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [sanitize_nan(v) for v in obj]
        return obj
    except Exception:
        return obj


def main():
    ap = argparse.ArgumentParser(description="Send a scored_pass webhook payload from a JSONL file line")
    ap.add_argument("--file", required=True, help="Path to score.cheddar.realtime.jsonl or similar")
    ap.add_argument("--line", type=int, default=1, help="1-based line number to send (default: 1)")
    ap.add_argument("--url", default=os.getenv("OUT_WEBHOOK_SCORED", ""), help="Webhook URL (default from OUT_WEBHOOK_SCORED)")
    ap.add_argument("--token", default=os.getenv("OUT_TOKEN_SCORED", ""), help="Webhook token header X-Webhook-Token (default from OUT_TOKEN_SCORED)")
    args = ap.parse_args()

    if not args.url:
        print("ERROR: --url not provided and OUT_WEBHOOK_SCORED not set", file=sys.stderr)
        sys.exit(2)

    with open(args.file, 'r', encoding='utf-8') as fp:
        for i, line in enumerate(fp, start=1):
            if i == args.line:
                obj = json.loads(line)
                break
        else:
            print(f"ERROR: file has fewer than {args.line} lines", file=sys.stderr)
            sys.exit(3)

    # Ensure payload has type and sanitized flow
    payload = dict(obj)
    payload.setdefault("type", "scored_pass")
    flow = payload.get("flow")
    if isinstance(flow, dict):
        payload["flow"] = sanitize_nan(flow)

    code = post_json(args.url, payload, token=(args.token or None))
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
