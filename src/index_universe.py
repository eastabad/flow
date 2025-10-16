#!/usr/bin/env python3
from pathlib import Path
from typing import Iterable, Optional, Set, Dict, List
import json
import os

# Normalization map for index universe names
_NAME_MAP: Dict[str, str] = {
    'SP500': 'sp500', 'S&P500': 'sp500', 'S&P 500': 'sp500', 'SPX': 'sp500', 'SP-500': 'sp500',
    'NQ100': 'nasdaq100', 'NASDAQ100': 'nasdaq100', 'NASDAQ 100': 'nasdaq100', 'NDX': 'nasdaq100', 'NDX100': 'nasdaq100'
}

# Minimal built-in fallbacks to keep the tool functional without external files.
# Recommend placing full lists in data/sp500.txt and data/nasdaq100.txt (one ticker per line).
_FALLBACK_SP500: Set[str] = {
    'AAPL','MSFT','NVDA','AMZN','GOOGL','GOOG','META','BRK.B','UNH','XOM','JPM','JNJ','V','PG','AVGO','HD','CVX','MA','PEP','LLY','MRK','KO','COST','BAC','ABBV','WMT','DIS','ADBE','PFE','TMO','NFLX','CRM','CSCO','ABT','ACN','DHR','MCD','INTC','LIN','AMD','CMCSA','TXN','NEE','NKE','HON','PM','LOW','COP','AMGN','MS','UPS','QCOM','SCHW','RTX','ORCL','IBM','CVS','CAT','GE','NOW','AMD','BKNG','SPGI','BLK','AXP','GS','BA','MDT','LMT','TJX','ADP','FI','ISRG','INTU','AMAT','MU','DE','MMC','C','PGR','PLD','SYK','CI','ELV','DUK','SO','BDX','PNC','ZTS','CL','ETN','CSX','EOG','T','GM','F','Ford','APH','ADSK','EQIX','MAR','GILD','REGN','VRTX','AON','SHW','HUM','PAYX','AEP','EMR','ITW','TRV','MO','USB'
}
_FALLBACK_NQ100: Set[str] = {
    'AAPL','MSFT','NVDA','AMZN','META','GOOGL','GOOG','TSLA','AVGO','ADBE','COST','PEP','NFLX','AMD','CSCO','CMCSA','TXN','INTC','QCOM','AMAT','PDD','BKNG','HON','CHTR','VRTX','REGN','ADP','MDLZ','MRVL','LRCX','INTU','PYPL','SBUX','GILD','TEAM','PANW','SNPS','KLAC','ISRG','MU','ABNB','CRWD','MRNA','LULU','MNST','CDNS','CSX','FTNT','KDP','IDXX','MELI','CEG','ORLY','AEP','AZN','ODFL','PCAR','CTAS','CPRT','KHC','PAYX','MAR','VRSK','WDAY','ZS','DDOG','ROST','ANSS','FAST','CTSH','VRSN','ODFL','ON','TTD','LCID','BIDU','WDAY','EA','DOCU','ALGN','BKR','XEL','EXC','MNST','CSGP','SPLK','OKTA','BMRN'
}


def _norm_name(name: str) -> str:
    key = (name or '').strip().upper()
    return _NAME_MAP.get(key, key.lower())


def _read_symbol_file(p: Path) -> Set[str]:
    try:
        if not p.exists():
            return set()
        if p.suffix.lower() in {'.json'}:
            data = json.loads(p.read_text(encoding='utf-8', errors='ignore'))
            if isinstance(data, list):
                return {str(x).strip().upper() for x in data if str(x).strip()}
            if isinstance(data, dict):
                # support {"symbols": [...]} or {"sp500":[...],...}
                if 'symbols' in data and isinstance(data['symbols'], list):
                    return {str(x).strip().upper() for x in data['symbols'] if str(x).strip()}
                out = set()
                for v in data.values():
                    if isinstance(v, list):
                        out |= {str(x).strip().upper() for x in v if str(x).strip()}
                return out
            return set()
        # txt/csv
        items: List[str] = []
        for ln in p.read_text(encoding='utf-8', errors='ignore').splitlines():
            ln = ln.strip()
            if not ln or ln.startswith('#'):
                continue
            if ',' in ln:
                items += [x.strip() for x in ln.split(',')]
            else:
                items.append(ln)
        return {x.upper() for x in items if x}
    except Exception:
        return set()


def universe_set(names: Iterable[str], data_dir: Optional[Path] = None) -> Set[str]:
    names = list(names or [])
    if not names:
        return set()
    data_dir = (Path(os.getenv('INDEX_DATA_DIR')).expanduser().resolve() if os.getenv('INDEX_DATA_DIR') else (data_dir or Path(__file__).resolve().parent.parent / 'data'))
    out: Set[str] = set()
    for nm in names:
        key = _norm_name(nm)
        # Try files first
        for ext in ('.txt', '.csv', '.json'):
            cand = data_dir / f'{key}{ext}'
            out |= _read_symbol_file(cand)
        # Fallback to built-ins
        if key == 'sp500' and not out:
            out |= set(_FALLBACK_SP500)
        if key == 'nasdaq100' and not out:
            out |= set(_FALLBACK_NQ100)
    return {s.strip().upper() for s in out if s and s.strip()}