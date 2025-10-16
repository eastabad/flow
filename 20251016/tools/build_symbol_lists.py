#!/usr/bin/env python3
import csv
import sys
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / 'data'
SP_IN = (DATA / 'sp500.csv')
NQ_IN = (DATA / 'nq100.csv')
SP_OUT = (DATA / 'sp500.txt')
NQ_OUT = (DATA / 'nq100.txt')

TICKER_RE = re.compile(r'^[A-Z][A-Z0-9.-]{0,7}$')


def extract_symbols_from_csv(path: Path) -> set[str]:
    syms: set[str] = set()
    if not path.exists():
        return syms
    with path.open('r', encoding='utf-8', errors='ignore') as fp:
        sniffer = csv.Sniffer()
        sample = fp.read(4096)
        fp.seek(0)
        dialect = None
        try:
            dialect = sniffer.sniff(sample)
        except Exception:
            pass
        reader = csv.reader(fp, dialect) if dialect else csv.reader(fp)
        for row in reader:
            if not row:
                continue
            # Try common header names or any cell that looks like a ticker
            for cell in row:
                t = cell.strip().upper()
                if t in {'SYMBOL','TICKER','SECURITY','COMPANY','NAME','CONSTITUENT'}:
                    continue
                if TICKER_RE.match(t):
                    syms.add(t)
                    break
    return syms


def write_list(path: Path, syms: set[str]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8') as fp:
        for s in sorted(syms):
            fp.write(s + '\n')


def main() -> int:
    sp_syms = extract_symbols_from_csv(SP_IN)
    nq_syms = extract_symbols_from_csv(NQ_IN)

    if sp_syms:
        write_list(SP_OUT, sp_syms)
        print(f"Wrote {len(sp_syms)} symbols -> {SP_OUT}")
    else:
        print(f"No symbols found in {SP_IN} (skip)")

    if nq_syms:
        write_list(NQ_OUT, nq_syms)
        print(f"Wrote {len(nq_syms)} symbols -> {NQ_OUT}")
    else:
        print(f"No symbols found in {NQ_IN} (skip)")

    merged = set()
    merged |= sp_syms
    merged |= nq_syms
    print(f"Merged unique symbols: {len(merged)}")
    print("Done.")
    return 0


if __name__ == '__main__':
    sys.exit(main())
