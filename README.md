# kalshieye

Python client for Kalshi Eye: 340B+ rows of Kalshi, Polymarket and Limitless order books and trades, plus Coinbase, Kraken, CF Benchmarks and Chainlink, as daily Parquet for pandas or Polars.

Kalshi: the order book (`book_l2`), 1-second top-10 book snapshots (`book_snap_1s`), top of book (`bbo`), one-minute bars (`bbo_1m`), `trades`, crypto spot (`spot`), and the reference tables (`markets`, `settlements`, `series`, `incidents`). Polymarket: `polymarket_l2`, `polymarket_trades`, `polymarket_fills`, `polymarket_markets`, `polymarket_resolved`. Limitless: `limitless_l2`, `limitless_trades`, `limitless_markets`. Coinbase: `coinbase_book`, `coinbase_trades`. Kraken: `kraken_book`, `kraken_trades`. CF Benchmarks: `cf_index`. Chainlink: `chainlink`. `replay_book` rebuilds Kalshi books from `book_l2`.

```bash
pip install "kalshieye[pandas]"      # or kalshieye[polars], or plain kalshieye
export KALSHIEYE_API_KEY=clab_...     # create one at https://kalshieye.com/app/api/
```

```python
from kalshieye import Client, replay_book

kx = Client()
kx.datasets()                                             # schemas, coverage, required plan
# BTC 15 min (KXBTC15M) on 2026-10-25 is the free sample: any key gets every dataset for it.
kx.estimate(["bbo_1m", "trades"], "2026-10-25", "2026-10-25", series=["KXBTC15M"])

kx.download(["bbo_1m", "trades"], "2026-10-25", "2026-10-25",
            series=["KXBTC15M"], progress=True)             # into ./kalshieye-data

df = kx.load("bbo_1m", "2026-10-25", "2026-10-25", series="KXBTC15M")
fills = kx.load("trades", "2026-10-25", "2026-10-25", tickers=["KXBTC15M-26OCT251200-00"])

# Rebuild the book from book_l2 rows (Full book; free in the sample)
book = kx.load("book_l2", "2026-10-25", "2026-10-25", tickers=["KXBTC15M-26OCT251200-00"])
for ts, ticker, bids, asks in replay_book(book):
    ...

# One Kalshi event in a zip: the datasets on your plan, metadata.json, settlement.json.
# A zip holds 31 published days; bundles() saves every zip of a longer event, each named by its days.
zip_path = kx.bundle("KXBTC15M-26OCT251200")
paths = kx.bundles("KXBTC15M-26OCT251200")

# Book replay for one market-day: every 1-second frame and every trade (all pages)
day = kx.replay("KXBTC15M-26OCT251200-00", date="2026-10-25")

# CSV.gz copy of a single file
f = next(kx.files("trades", "2026-10-25", "2026-10-25", series="KXBTC15M"))
kx.csv(f["key"])

# S3 sync (aws s3 sync, rclone, DuckDB, boto3) is coming soon: create_s3_key() answers 503 until then.
```

- Files land under `dest` (default `kalshieye-data`) in the lake layout (`bbo_1m/date=2026-10-25/series=KXBTC15M/...parquet`), so DuckDB, Polars, and Spark can read the folder as a hive-partitioned dataset. `spot`, `chainlink`, `cf_index` and the Coinbase and Kraken files are partitioned by `asset=` instead of `series=`.
- Every file is checked against its sha256. Files already on disk are skipped and do not count toward your monthly download allowance.
- `series` accepts wildcards (`KXBTC*`). `categories` keeps the Kalshi series in those categories, named as `/api/v1/categories` returns them (`Crypto`, `Climate and Weather`, ...); an unknown one is an error, not an empty result. `tickers` picks the series files holding those markets, and `load` keeps only their rows.
- Every call counts toward your plan's API limits (Explorer: 100 requests a day, 30 a minute); see https://kalshieye.com/docs/authentication/?utm_source=github&utm_medium=readme&utm_campaign=kalshieye-python.
- `bundle`, `csv`, and `replay` are built on the server the first time anyone asks, then cached. The client polls until each is ready, up to its `wait` seconds, and raises `ApiError` (504) if it is still building; call again later.
- Nothing comes back cut short. `replay` walks every page (`next_offset`) and checks the totals; `bundles` asks for each 31-day zip in turn (`next_start_date`); `bundle` raises (413) for an event that needs more than one zip; `requests` returns every saved request, or the newest `limit`.
- Errors raise `kalshieye.ApiError`. Use `err.code` to tell plan limits (`plan_required`, `history_limited`, `download_quota`) apart.

## Without an account

`replay_book` works on any `book_l2` rows, including the free one-day sample on Hugging Face ([KalshiEye/kalshi-order-book-sample](https://huggingface.co/datasets/KalshiEye/kalshi-order-book-sample)), which DuckDB reads in place:

```python
# pip install "kalshieye[pandas]" duckdb
import duckdb
from kalshieye import replay_book

# Packers vs Lions, YES if Green Bay wins: every book change up to 6 PM Eastern
book = duckdb.sql("""
  SELECT * FROM 'hf://datasets/KalshiEye/kalshi-order-book-sample/kalshieye-data/book_l2/*/series=KXNFLGAME/*.parquet'
  WHERE ticker = 'KXNFLGAME-26OCT25GBDET-GB'
    AND ts_recv::TIMESTAMPTZ <= '2026-10-25 22:00:00+00'::TIMESTAMPTZ
  ORDER BY ts_recv, seq
""").df()

*_, (ts, ticker, bids, asks) = replay_book(book, levels=3)
print(bids)  # [(0.27, 491956.37), (0.26, 329817.49), (0.25, 98823.1)]
print(asks)  # [(0.28, 1148450.19), (0.29, 315584.1), (0.3, 93874.32)]
```

More runnable examples (a backtest, spreads and depth, calibration) are in [KalshiEye/kalshieye-examples](https://github.com/KalshiEye/kalshieye-examples). Every column is described in the [data dictionary](https://kalshieye.com/docs/datasets/?utm_source=github&utm_medium=readme&utm_campaign=kalshieye-python).
