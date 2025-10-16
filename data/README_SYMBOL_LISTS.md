# Symbol Whitelists for Filtering

Put one symbol per line (uppercase). Lines starting with `#` are ignored. CSV with a `Symbol` column is also accepted.

These lists are used when SYMBOL_FILTER is enabled (default: "SP500,NQ100").

- data/sp500.txt  -> Constituents of S&P 500
- data/nq100.txt  -> Constituents of Nasdaq-100

If the files are missing or empty, the whitelist filter is disabled and realtime events are not filtered.

Example (nq100.txt):
AAPL
MSFT
NVDA
AMZN
META
TSLA
GOOGL
GOOG
AVGO
COST
