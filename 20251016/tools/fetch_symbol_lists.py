#!/usr/bin/env python3
import re
import sys
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / 'data'
SP_OUT = DATA / 'sp500.txt'
NQ_OUT = DATA / 'nq100.txt'

SP_URL = 'https://en.wikipedia.org/wiki/List_of_S%26P_500_companies'
NQ_URL = 'https://en.wikipedia.org/wiki/Nasdaq-100'

TICKER_RE = re.compile(r'^[A-Z][A-Z0-9.-]{0,7}$')


def fetch(url: str) -> str:
    try:
        req = Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urlopen(req, timeout=20) as resp:
            return resp.read().decode('utf-8', errors='ignore')
    except (URLError, HTTPError) as e:
        print(f'Fetch failed: {url} -> {e}', file=sys.stderr)
        return ''


def strip_html(text: str) -> str:
    text = re.sub(r'<script[\s\S]*?</script>', '', text, flags=re.I)
    text = re.sub(r'<style[\s\S]*?</style>', '', text, flags=re.I)
    text = re.sub(r'<[^>]+>', '', text)
    return re.sub(r'\s+', ' ', text).strip()


def parse_wikitable_symbols(html: str) -> list[str]:
    tables = re.findall(r'<table[^>]*class="[^"]*wikitable[^"]*"[^>]*>([\s\S]*?)</table>', html, re.I)
    symbols: list[str] = []
    for t in tables:
        # Extract header
        m_head = re.search(r'<tr[\s\S]*?</tr>', t, re.I)
        if not m_head:
            continue
        head_row = m_head.group(0)
        headers = [strip_html(h).lower() for h in re.findall(r'<th[^>]*>([\s\S]*?)</th>', head_row, re.I)]
        if not headers:
            continue
        # Look for a column named Symbol or Ticker
        try:
            if 'symbol' in headers:
                col_idx = headers.index('symbol')
            elif 'ticker' in headers:
                col_idx = headers.index('ticker')
            else:
                # If header contains e.g., 'ticker symbol'
                found = [i for i,h in enumerate(headers) if 'symbol' in h or 'ticker' in h]
                if not found:
                    continue
                col_idx = found[0]
        except Exception:
            continue
        # Parse body rows
        for row in re.findall(r'<tr[\s\S]*?</tr>', t, re.I):
            cells = re.findall(r'<td[^>]*>([\s\S]*?)</td>', row, re.I)
            if not cells or len(cells) <= col_idx:
                continue
            cell_text = strip_html(cells[col_idx]).upper()
            cell_text = cell_text.replace('\u200b','').strip()
            # Normalize some variants (BRK.B vs BRK-B vs BRK/B -> BRK.B)
            cell_text = cell_text.replace('/', '.').replace('-', '.')
            # Filter obvious non-tickers
            if TICKER_RE.match(cell_text):
                symbols.append(cell_text)
    return symbols


def write_list(path: Path, syms: set[str]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8') as fp:
        for s in sorted(syms):
            fp.write(s + '\n')


def main() -> int:
    sp_html = fetch(SP_URL)
    nq_html = fetch(NQ_URL)

    sp_syms = set(parse_wikitable_symbols(sp_html)) if sp_html else set()
    nq_syms = set(parse_wikitable_symbols(nq_html)) if nq_html else set()

    if sp_syms:
        write_list(SP_OUT, sp_syms)
        print(f"Wrote {len(sp_syms)} symbols -> {SP_OUT}")
    else:
        print("Failed to extract S&P 500 symbols.")

    if nq_syms:
        write_list(NQ_OUT, nq_syms)
        print(f"Wrote {len(nq_syms)} symbols -> {NQ_OUT}")
    else:
        print("Failed to extract Nasdaq-100 symbols.")

    merged = sp_syms | nq_syms
    print(f"Merged unique symbols: {len(merged)}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
