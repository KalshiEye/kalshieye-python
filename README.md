# kalshieye

Python client for Kalshi Eye: 340B+ rows of Kalshi, Polymarket and Limitless order books and trades, plus Coinbase, Kraken, CF Benchmarks and Chainlink, as daily Parquet for pandas or Polars. It loads Kalshi markets into NautilusTrader and hftbacktest for backtests ([below](#backtest-in-nautilustrader-or-hftbacktest)).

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
- Past your plan's requests a minute, or while the server is busy, the client waits the `Retry-After` the server sends (when it is a minute or less, a few times) and goes on, rather than raising.

## Backtest in NautilusTrader or hftbacktest

`kalshieye.backtest` turns one Kalshi market's files into what a backtester reads: the full order book and trades in YES terms, the market's own price steps, its fee schedule and how it settled. It downloads what is missing, and works offline on a folder that already has the files, the free sample included.

```bash
pip install "kalshieye[nautilus]"       # Python 3.12 or later; or "kalshieye[hftbacktest]", Python 3.11 or later
```

```python
from kalshieye.backtest import list_markets, load_market

tickers = list_markets("KXBTC15M", "2026-10-25")          # closed that day and settled YES or NO, by close time
m = load_market("KXBTC15M-26OCT251200-00", "2026-10-25")  # several days: load_market(ticker, first, last)
m.tick, m.settlement_value, m.fee_type, m.gaps            # gaps: times the book wasn't fully seen
m.valid_price(0.0555), m.valid_price(0.0555, up=True)     # 0.055, 0.056: the prices Kalshi accepts around it
```

Without an account, take one market series of the free sample from Hugging Face and run the same code:

```bash
pip install huggingface_hub
hf download KalshiEye/kalshi-order-book-sample --repo-type dataset --local-dir . \
  --include "kalshieye-data/*/date=2026-10-25/series=KXHIGHNY/*" --include "kalshieye-data/markets/*" \
  --include "kalshieye-data/settlements/*" --include "kalshieye-data/incidents/*"
```

NautilusTrader: `add_markets` adds the venue, books, trades, Kalshi's fee and the settlement of each market.

```python
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.enums import BookType, OrderSide, TimeInForce
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.trading.strategy import Strategy

from kalshieye.nautilus import KALSHI, add_markets, instrument_id


class BuyOnce(Strategy):
    """Shows the plumbing: 10 YES at the ask, five minutes before the close, held to settlement."""

    def __init__(self, market):
        super().__init__()
        self.id_, self.at = instrument_id(market.ticker), market.close_ns - 300 * 10**9

    def on_start(self):
        self.subscribe_order_book_deltas(self.id_, BookType.L2_MBP)
        self.clock.set_time_alert_ns("buy", self.at, self.buy)

    def buy(self, _):
        ask = self.cache.order_book(self.id_).best_ask_price()
        if ask is not None:
            self.submit_order(self.order_factory.limit(self.id_, OrderSide.BUY, Quantity(10, 2), ask,
                                                       time_in_force=TimeInForce.IOC))


engine = BacktestEngine(BacktestEngineConfig(logging=LoggingConfig(log_level="ERROR")))
add_markets(engine, [m], starting_balance=1_000, latency_ms=50)
engine.add_strategy(BuyOnce(m))
engine.run()
print(engine.trader.generate_account_report(KALSHI)["total"].iloc[-1])
```

hftbacktest (and pm-hftbacktest, which reads the same events): `to_hftbacktest` gives the event array. The fee and the payout are added after the run.

```python
from hftbacktest import BacktestAsset, HashMapMarketDepthBacktest

events = m.to_hftbacktest()   # keep a reference: hftbacktest reads it in place
asset = (
    BacktestAsset().data(events).linear_asset(1.0).constant_order_latency(50_000_000, 50_000_000)
    .risk_adverse_queue_model().no_partial_fill_exchange().trading_value_fee_model(0, 0)
    .tick_size(m.tick).lot_size(0.01)
)
hbt = HashMapMarketDepthBacktest([asset])
fees = m.fees()               # one for the whole run: it gives rounding back over an order's fills
# ... your strategy, then for each fill: fees.fill(order_id, price, contracts, buy=True, maker=False)
# and at the end: m.payout(contracts_held)
```

- Kalshi markets only. Prices keep every decimal Kalshi uses: many markets trade in tenths of a cent below 10¢ and above 90¢.
- Fees follow Kalshi's published rounding for an account held with Kalshi directly. Through a broker: `balance_step=0.01`.
- NautilusTrader walks the book, so use it for orders larger than the best price holds. hftbacktest doesn't: keep a taker order within the size at the best price. It is the one for resting orders, where the place in the queue decides.
- In NautilusTrader a run stops with an error, rather than giving a wrong number, at a price between the market's steps (use `valid_price`), an order with an expiry (cancel it with `cancel_order` instead), an order sent after the close, or a fill the account can't pay for: leave room for the fee, and 1 − P a contract for YES sold that you don't hold. NautilusTrader itself checks P there, so above 50¢ it can deny a sale Kalshi would take. hftbacktest checks none of these.
- Settlement money comes back at the close. Kalshi pays when the market settles: seconds later on crypto, hours on weather.
- Block trades are left out: they are agreed off the book.
- A fill in a backtest assumes your order changes nothing else in the market.
- Rows carry the time our recorder received them. `to_hftbacktest(clock="venue")` puts Kalshi's own time on the exchange clock.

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
""").df()

*_, (ts, ticker, bids, asks) = replay_book(book, levels=3)
print(bids)  # [(0.27, 491956.37), (0.26, 329817.49), (0.25, 98823.1)]
print(asks)  # [(0.28, 1148450.19), (0.29, 315584.1), (0.3, 93874.32)]
```

More runnable examples (a backtest, spreads and depth, calibration) are in [KalshiEye/kalshieye-examples](https://github.com/KalshiEye/kalshieye-examples). Every column is described in the [data dictionary](https://kalshieye.com/docs/datasets/?utm_source=github&utm_medium=readme&utm_campaign=kalshieye-python).
