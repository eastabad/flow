#!/usr/bin/env python3
import json
from pathlib import Path
from typing import Set, Iterable

DEFAULT_WHITELIST = {"QQQ", "SPY", "IWM", "SPXW"}


def load_whitelist(path: Path) -> Set[str]:
    try:
        if not path.exists():
            return set(DEFAULT_WHITELIST)
        text = path.read_text(encoding='utf-8', errors='ignore').strip()
        if not text:
            return set(DEFAULT_WHITELIST)
        data = json.loads(text)
        if isinstance(data, list):
            return {str(x).strip().upper() for x in data if str(x).strip()}
        if isinstance(data, dict):
            items = data.get('symbols') or data.get('tickers') or []
            if isinstance(items, list):
                return {str(x).strip().upper() for x in items if str(x).strip()}
        # fallback try CSV
        syms = [s.strip() for s in text.split(',') if s.strip()]
        return {s.upper() for s in syms}
    except Exception:
        return set(DEFAULT_WHITELIST)


def save_whitelist(path: Path, symbols: Iterable[str]) -> None:
    try:
        syms = sorted({str(s).strip().upper() for s in symbols if str(s).strip()})
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"symbols": syms}, ensure_ascii=False, indent=2), encoding='utf-8')
    except Exception:
        pass


def add_symbol(path: Path, symbol: str) -> Set[str]:
    s = load_whitelist(path)
    s.add(str(symbol).strip().upper())
    save_whitelist(path, s)
    return s


def remove_symbol(path: Path, symbol: str) -> Set[str]:
    s = load_whitelist(path)
    s.discard(str(symbol).strip().upper())
    save_whitelist(path, s)
    return s