#!/usr/bin/env python3
import argparse
import os
import re
from pathlib import Path
from typing import List, Set
from PIL import Image, ImageOps
import pytesseract
import sqlite3
import datetime as dt
from typing import Optional, Tuple

from pool_db import ensure_db, add_observations, stats_for, top_stats, cleanup_retention

TICKER_RE = re.compile(r'^[A-Z][A-Z0-9.-]{0,7}$')


def _normalize_tokens(text: str) -> List[str]:
    toks = re.split(r'[^A-Za-z0-9.-]+', text.upper())
    out = []
    for t in toks:
        t = t.strip('.-')
        if not t:
            continue
        if TICKER_RE.match(t):
            # eliminate common words
            if t in {"BUY","SELL","STRONG","NEUTRAL","NASDAQ","NYSE","AMEX","US","ETF"}:
                continue
            out.append(t)
    return out


def _ocr_image(path: Path, crop: Optional[Tuple[int,int,int,int]] = None) -> List[str]:
    img = Image.open(path)
    if crop is not None:
        # crop is (x,y,w,h)
        x,y,w,h = crop
        x = max(0, int(x)); y = max(0, int(y)); w = max(1, int(w)); h = max(1, int(h))
        img = img.crop((x, y, x+w, y+h))
    gray = ImageOps.grayscale(img)
    text = pytesseract.image_to_string(gray, config='--psm 6 -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-')
    return _normalize_tokens(text)


def _read_symbols_file(p: Path) -> Set[str]:
    out: Set[str] = set()
    try:
        if p.exists():
            txt = p.read_text(encoding='utf-8', errors='ignore')
            for line in txt.splitlines():
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                if ',' in line and len(line.split(',')) > 1:
                    parts = [t.strip().upper() for t in line.split(',')]
                    for c in parts:
                        if TICKER_RE.match(c):
                            out.add(c)
                            break
                else:
                    sym = line.split()[0].strip().upper()
                    if TICKER_RE.match(sym):
                        out.add(sym)
    except Exception:
        pass
    return out


def _find_symbol_column_bbox(img_path: Path) -> Optional[Tuple[int,int,int,int]]:
    """Heuristically locate the 'Symbol' column region: find header cell containing
    'Symbol' or 'Ticker' using Tesseract word boxes, then crop a vertical strip
    below it. Falls back to the left 22% width area if not found.
    Returns (x,y,w,h) in pixels relative to the original image.
    """
    try:
        img = Image.open(img_path)
        W, H = img.size
        # Analyze only top 30% for header detection to save time
        top_h = int(H * 0.3)
        top_img = img.crop((0, 0, W, top_h))
        gray = ImageOps.grayscale(top_img)
        data = pytesseract.image_to_data(gray, output_type=pytesseract.Output.DICT)
        best = None
        for i, txt in enumerate(data.get('text', [])):
            t = (txt or '').strip().upper()
            if not t:
                continue
            if 'SYMBOL' in t or 'TICKER' in t or t == 'SYM' or 'SYMBL' in t or 'SYMB' in t:
                x = data['left'][i]
                y = data['top'][i]
                w = data['width'][i]
                h = data['height'][i]
                best = (x, y, w, h)
                break
        col_w = max(int(W * 0.22), 350)
        col_w = min(col_w, 700)
        if best:
            x0 = max(0, best[0] - 60)
            y0 = min(H-1, best[1] + best[3] + 20)
            return (x0, y0, col_w, H - y0 - 10)
        # Fallback: left strip
        return (int(W*0.03), int(H*0.14), col_w, int(H*0.84))
    except Exception:
        return None

def _load_whitelist(root: Path, mode: str) -> Set[str]:
    files: List[Path] = []
    if 'SP500' in mode.upper():
        files.append(Path(os.getenv('SP500_FILE', str(root / 'data' / 'sp500.txt'))))
    if 'NQ100' in mode.upper() or 'NASDAQ100' in mode.upper():
        files.append(Path(os.getenv('NQ100_FILE', str(root / 'data' / 'nq100.txt'))))
    wl: Set[str] = set()
    for f in files:
        wl |= _read_symbols_file(f)
    return wl


def cmd_ingest(args):
    db = ensure_db(Path(args.db))
    root = Path(__file__).resolve().parent.parent
    whitelist: Set[str] = set()
    if args.symbol_filter and args.symbol_filter != '0':
        whitelist = _load_whitelist(root, args.symbol_filter)
    total_tickers = set()
    for p in args.images:
        path = Path(p)
        if not path.exists():
            print(f"skip (missing): {path}")
            continue
        crop = None
        if args.only_symbol:
            crop = _find_symbol_column_bbox(path)
        ticks = _ocr_image(path, crop=crop)
        if whitelist:
            ticks = [t for t in ticks if t in whitelist]
        added = add_observations(db, ticks, source=str(path))
        print(f"{path.name}: OCR={len(ticks)} inserted={added}")
        total_tickers.update(ticks)
    cleanup_retention(db, days=args.days)
    print(f"done. unique tickers in batch: {len(total_tickers)} | db={args.db}")


def cmd_summary(args):
    db = ensure_db(Path(args.db))
    rows = top_stats(db, days=args.days, limit=args.limit)
    for t,h,d in rows:
        print(f"{t}\t{h}\t{d}")


def cmd_lookup(args):
    db = ensure_db(Path(args.db))
    h,d = stats_for(db, args.ticker, days=args.days)
    print(f"{args.ticker.upper()}\thits={h}\tdays={d}")


def main():
    ap = argparse.ArgumentParser(description='OCR ingest for ticker screenshots')
    sub = ap.add_subparsers(dest='cmd', required=True)

    ap_i = sub.add_parser('ingest')
    ap_i.add_argument('--db', default='logs/pool.db')
    ap_i.add_argument('--days', type=int, default=10)
    ap_i.add_argument('--symbol-filter', default=os.getenv('SYMBOL_FILTER', 'SP500,NQ100'))
    ap_i.add_argument('--only-symbol', action='store_true', help='Heuristically crop to the Symbol column only')
    ap_i.add_argument('images', nargs='+')
    ap_i.set_defaults(func=cmd_ingest)

    ap_s = sub.add_parser('summary')
    ap_s.add_argument('--db', default='logs/pool.db')
    ap_s.add_argument('--days', type=int, default=10)
    ap_s.add_argument('--limit', type=int, default=50)
    ap_s.set_defaults(func=cmd_summary)

    ap_l = sub.add_parser('lookup')
    ap_l.add_argument('--db', default='logs/pool.db')
    ap_l.add_argument('--days', type=int, default=10)
    ap_l.add_argument('--ticker', required=True)
    ap_l.set_defaults(func=cmd_lookup)

    args = ap.parse_args()
    args.func(args)

if __name__ == '__main__':
    main()
