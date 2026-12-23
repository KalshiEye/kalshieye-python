"""kalshieye.backtest and kalshieye.nautilus on small files written here. The engine tests run where nautilus_trader and
hftbacktest are installed."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pa = pytest.importorskip("pyarrow")
import pyarrow.parquet as pq  # noqa: E402

from kalshieye.backtest import KalshiFees, MissingData, list_markets, load_market  # noqa: E402

DAY = "2026-10-25"
T0 = 1_792_929_600_000_000_000  # noon UTC
SEC = 1_000_000_000
TICKER = "KXTEST-26OCT25-A"
TAPERED = [("0.0000", "0.1000", "0.0010"), ("0.1000", "0.9000", "0.0100"), ("0.9000", "1.0000", "0.0010")]
TS = pa.timestamp("ns", tz="UTC")


@pytest.fixture(autouse=True)
def _no_key(monkeypatch):
    monkeypatch.delenv("KALSHIEYE_API_KEY", raising=False)


def _write(root: Path, dataset: str, rows: list[dict], schema: list[tuple], series: str | None = "KXTEST") -> None:
    d = root / dataset / f"date={DAY}"
    d = d / f"series={series}" if series else d
    d.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=pa.schema(schema)), str(d / f"{dataset}.parquet"))


def _book(t, seq, side, price, size, snap=False, ticker=TICKER):
    return {"ts_recv": T0 + t, "ts_venue": None if snap else T0 + t - 5_000_000, "seq": seq, "ticker": ticker,
            "series": "KXTEST", "is_snapshot": snap, "side": side, "price": price, "size": size}


def _seed(root: Path, book=None, *, fee_type="quadratic", value=1.0, trades=None, market=True, blocks=()) -> Path:
    if book is None:
        book = [
            _book(0, 1, None, None, None, snap=True),
            _book(SEC, 5, "yes", 0.05, 7.0),  # before the real snapshot, which wipes it
            _book(2 * SEC, 10, "yes", 0.045, 100.0, snap=True),
            _book(2 * SEC, 10, "yes", 0.04, 50.0, snap=True),
            _book(2 * SEC, 10, "no", 0.952, 20.0, snap=True),  # an ask at 0.048
            _book(2 * SEC, 10, "no", 0.951, 30.5, snap=True),  # an ask at 0.049
            _book(3 * SEC, 11, "yes", 0.045, -40.0),
            _book(4 * SEC, 12, "yes", 0.045, -60.0),
            _book(5 * SEC, 13, "yes", 0.046, 10.0),
        ]
    _write(root, "book_l2", book, [("ts_recv", TS), ("ts_venue", TS), ("seq", pa.int64()), ("ticker", pa.string()),
                                   ("series", pa.string()), ("is_snapshot", pa.bool_()), ("side", pa.string()),
                                   ("price", pa.float64()), ("size", pa.float64())])
    if trades is None:
        trades = [(7 * SEC, "t1", 0.046, 4.0, "no"), (7 * SEC, "t1", 0.046, 4.0, "no"), (8 * SEC, "t2", 0.048, 1.5, "yes")]
    _write(root, "trades", [{"ts_recv": T0 + t, "ts_venue": T0 + t, "ticker": TICKER, "series": "KXTEST", "trade_id": i,
                             "yes_price": p, "size": q, "taker_side": s, "is_block_trade": i in blocks} for t, i, p, q, s in trades],
           [("ts_recv", TS), ("ts_venue", TS), ("ticker", pa.string()), ("series", pa.string()), ("trade_id", pa.string()),
            ("yes_price", pa.float64()), ("size", pa.float64()), ("taker_side", pa.string())]
           + ([("is_block_trade", pa.bool_())] if blocks else []))
    ranges = json.dumps([{"start": a, "end": b, "step": c} for a, b, c in TAPERED])
    _write(root, "markets", [{"ticker": TICKER, "series": "KXTEST", "open_ts": T0, "close_ts": T0 + 99 * SEC,
                              "price_ranges": ranges, "fee_type": fee_type, "fee_multiplier": 1.0}] if market else [],
           [("ticker", pa.string()), ("series", pa.string()), ("open_ts", TS), ("close_ts", TS), ("price_ranges", pa.string()),
            ("fee_type", pa.string()), ("fee_multiplier", pa.float64())], None)
    result = {1.0: "yes", 0.0: "no"}.get(value, "scalar")
    _write(root, "settlements", [{"ticker": TICKER, "series": "KXTEST", "result": result, "settlement_value": value,
                                  "close_ts": T0 + 60 * SEC}],
           [("ticker", pa.string()), ("series", pa.string()), ("result", pa.string()), ("settlement_value", pa.float64()),
            ("close_ts", TS)], None)
    _write(root, "incidents", [{"hour_start": T0, "coverage_pct": 96.2, "blind_s": 137.0, "detail": "reconnect"},
                               {"hour_start": T0 + 7200 * SEC, "coverage_pct": 50.0, "blind_s": 1800.0, "detail": "later"}],
           [("hour_start", TS), ("coverage_pct", pa.float64()), ("blind_s", pa.float64()), ("detail", pa.string())], None)
    return root


def _best(m, at):
    """Best bid and ask, with sizes, by replaying the loader's rows."""
    bid, ask = {}, {}
    for ts, side, px, qty, clear in zip(m.ts.tolist(), m.side.tolist(), m.px.tolist(), m.qty.tolist(), m.clear.tolist()):
        if ts > T0 + at:
            break
        if clear:
            bid, ask = {}, {}
            continue
        book = bid if side > 0 else ask
        book[px] = qty
        if not qty:
            del book[px]
    b, a = max(bid, default=None), min(ask, default=None)
    return b, bid.get(b), a, ask.get(a)


def test_levels_keep_tenths_of_a_cent_and_restart_at_each_snapshot(tmp_path):
    m = load_market(TICKER, DAY, dest=_seed(tmp_path))
    assert _best(m, SEC) == (500, 7_000_000, None, None)
    assert _best(m, 2 * SEC) == (450, 100_000_000, 480, 20_000_000)
    assert _best(m, 3 * SEC) == (450, 60_000_000, 480, 20_000_000)
    assert _best(m, 4 * SEC)[:2] == (400, 50_000_000)
    assert _best(m, 5 * SEC)[:2] == (460, 10_000_000)
    assert (m.unanchored_rows, m.below_zero) == (0, 0)
    assert m.last.tolist().count(True) == 6  # the empty snapshot, the real one, and four changes


def test_changes_before_any_snapshot_are_left_out_and_counted(tmp_path):
    m = load_market(TICKER, DAY, dest=_seed(tmp_path, [
        _book(0, 1, "yes", 0.5, 9.0), _book(SEC, 2, "yes", 0.4, 3.0, snap=True), _book(2 * SEC, 3, "yes", 0.4, 2.0)]))
    assert m.unanchored_rows == 1
    assert _best(m, 2 * SEC)[:2] == (4000, 5_000_000)


def test_a_level_taken_below_nothing_restarts_from_empty(tmp_path):
    m = load_market(TICKER, DAY, dest=_seed(tmp_path, [
        _book(0, 1, "yes", 0.4, 3.0, snap=True), _book(SEC, 2, "yes", 0.4, -5.0), _book(2 * SEC, 3, "yes", 0.4, 2.0)]))
    assert m.below_zero == 1
    assert _best(m, SEC)[:2] == (None, None)
    assert _best(m, 2 * SEC)[:2] == (4000, 2_000_000)


def test_rows_stay_in_the_files_order_when_two_connections_number_them(tmp_path):
    """Dec 21, 2026: at one instant, a change from the second connection carried a lower seq than those before it."""
    m = load_market(TICKER, DAY, dest=_seed(tmp_path, [
        _book(0, 500, "yes", 0.4, 3.0, snap=True), _book(SEC, 900, "yes", 0.4, 5.0), _book(SEC, 7, "yes", 0.4, -6.0)]))
    assert (m.below_zero, _best(m, SEC)[:2]) == (0, (4000, 2_000_000))


def test_an_unknown_book_is_a_gap_and_an_empty_one_is_not(tmp_path):
    ours = _book(10 * SEC, None, None, None, None, snap=True)
    m = load_market(TICKER, DAY, dest=_seed(tmp_path, [
        _book(0, 1, None, None, None, snap=True), _book(SEC, 2, "yes", 0.4, 3.0), ours,
        _book(20 * SEC, 9, "yes", 0.4, 3.0, snap=True)]))
    assert [(g["start_ns"] - T0, g["end_ns"] - T0) for g in m.gaps if g["detail"] == "book unknown"] == [(10 * SEC, 20 * SEC)]


def test_market_facts(tmp_path):
    m = load_market(TICKER, DAY, dest=_seed(tmp_path))
    assert (m.tick, m.settlement_value, m.close_ns) == (0.001, 1.0, T0 + 60 * SEC)  # closed early: the settlement's time
    assert m.trade_ids.tolist() == ["t1", "t2"]  # the repeated trade once
    assert m.trade_side.tolist() == [-1, 1]
    assert [g["coverage_pct"] for g in m.gaps] == [96.2]
    assert m.payout(-3) == -3.0
    assert list_markets("KXTEST", DAY, dest=tmp_path) == [TICKER]


def test_block_trades_are_left_out_and_unnamed_trades_kept(tmp_path):
    trades = [(7 * SEC, "t1", 0.046, 4.0, "no"), (8 * SEC, "block", 0.046, 500.0, "no"), (9 * SEC, None, 0.046, 1.0, "no"),
              (9 * SEC, None, 0.046, 2.0, "no")]
    m = load_market(TICKER, DAY, dest=_seed(tmp_path, trades=trades, blocks=("block",)))
    assert m.trade_qty.tolist() == [4_000_000, 1_000_000, 2_000_000]


def test_gaps_reach_the_close_and_name_missing_files(tmp_path):
    import shutil

    _seed(tmp_path, [_book(0, 1, "yes", 0.4, 3.0, snap=True), _book(10 * SEC, None, None, None, None, snap=True)])
    shutil.rmtree(tmp_path / "trades")

    class NoFiles:
        api_key = None

        def download(self, *a, **k):
            return []

    m = load_market(TICKER, DAY, dest=tmp_path, client=NoFiles())
    said = {g["detail"]: g for g in m.gaps}
    assert (said["book unknown"]["start_ns"] - T0, said["book unknown"]["end_ns"] - T0) == (10 * SEC, 60 * SEC)
    assert f"no trades file for {DAY}" in said


def test_a_market_closing_at_midnight_is_found_in_the_next_days_settlements(tmp_path):
    import shutil

    _seed(tmp_path)
    end = T0 + 43_200 * SEC
    folder = tmp_path / "settlements" / "date=2026-10-26"
    shutil.move(tmp_path / "settlements" / f"date={DAY}", folder)
    t = pq.read_table(folder / "settlements.parquet")
    pq.write_table(t.set_column(4, "close_ts", pa.array([end], TS)), folder / "settlements.parquet")
    pq.write_table(t.slice(0, 0), (tmp_path / "settlements" / f"date={DAY}").mkdir() or tmp_path / "settlements" / f"date={DAY}" / "s.parquet")
    assert list_markets("KXTEST", DAY, dest=tmp_path) == [TICKER]
    assert load_market(TICKER, DAY, dest=tmp_path).settlement_value == 1.0


def test_a_first_book_later_than_the_open_is_a_gap(tmp_path):
    m = load_market(TICKER, DAY, dest=_seed(tmp_path, [_book(30 * SEC, 1, "yes", 0.4, 3.0, snap=True)]))
    assert [(g["start_ns"] - T0, g["end_ns"] - T0) for g in m.gaps if g["detail"] == "book unknown"] == [(0, 30 * SEC)]


def test_a_market_without_a_fee_type_is_not_charged_a_guess(tmp_path):
    with pytest.raises(MissingData, match="fee_type"):
        load_market(TICKER, DAY, dest=_seed(tmp_path, fee_type=None)).fees()


def test_valid_price_follows_the_markets_own_steps(tmp_path):
    m = load_market(TICKER, DAY, dest=_seed(tmp_path))
    assert [m.valid_price(p) for p in (0.0555, 0.4555, 0.9555, 0.1, 0.9)] == [0.055, 0.45, 0.955, 0.1, 0.9]
    assert [m.valid_price(p, up=True) for p in (0.0555, 0.4555, 0.0999)] == [0.056, 0.46, 0.1]
    with pytest.raises(ValueError):
        m.valid_price(0.0)


def test_unknown_price_steps_and_fees_are_never_guessed(tmp_path):
    m = load_market(TICKER, DAY, dest=_seed(tmp_path, market=False))
    for ask in (lambda: m.tick, lambda: m.valid_price(0.5), m.fees):
        with pytest.raises(MissingData, match="markets files"):
            ask()


def test_missing_files_and_a_missing_day_are_said(tmp_path, monkeypatch):
    monkeypatch.delenv("KALSHIEYE_API_KEY", raising=False)
    with pytest.raises(MissingData, match="KALSHIEYE_API_KEY"):
        load_market(TICKER, DAY, dest=tmp_path)
    _seed(tmp_path)
    with pytest.raises(MissingData, match="no order book rows"):
        load_market("KXTEST-26OCT25-B", DAY, dest=tmp_path)


def test_a_file_that_is_not_there_is_asked_for_once(tmp_path):
    import shutil

    _seed(tmp_path)
    shutil.rmtree(tmp_path / "trades")
    calls = []

    class NoFiles:
        api_key = "k"

        def download(self, datasets, *a, **k):
            calls.append(list(datasets))
            return []

    for _ in range(3):
        load_market(TICKER, DAY, dest=tmp_path, client=NoFiles())
    assert calls == [["trades"]]


def test_two_downloads_of_one_file_do_not_meet(tmp_path):
    import hashlib
    from concurrent.futures import ThreadPoolExecutor

    from kalshieye import Client

    body = b"x" * 200_000
    entry = {"path": "a/b.parquet", "key": "k", "url": "u", "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}

    class Fake(Client):
        def files(self, *a, **k):
            return iter([entry])

        def links(self, keys):
            return [entry] * len(keys)

        def _fetch(self, url, dest):
            dest.write_bytes(body)

    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda _: Fake(api_key="k").download("trades", DAY, DAY, dest=tmp_path), range(24)))
    assert [p.name for p in (tmp_path / "a").iterdir()] == ["b.parquet"] and (tmp_path / "a" / "b.parquet").read_bytes() == body


def test_fee_is_kalshis_with_its_rounding():
    # 0.07 x 10 x 0.095 x 0.905 = 0.0601825, up to 0.060183; the balance lands on a hundredth of a cent
    assert KalshiFees().fill("a", 0.095, 10) == pytest.approx(0.0602, abs=1e-12)
    assert KalshiFees(balance_step=0.01).fill("a", 0.5, 1) == pytest.approx(0.02, abs=1e-12)
    assert KalshiFees().fill("a", 0.5, 10, maker=True) == 0
    assert KalshiFees("quadratic_with_maker_fees").fill("a", 0.5, 100, maker=True) == pytest.approx(0.4375, abs=1e-12)
    assert KalshiFees("quadratic", 0.5).fill("a", 0.5, 100) == pytest.approx(0.875, abs=1e-12)
    assert KalshiFees("quadratic", 0).fill("a", 0.5, 100) == 0
    with pytest.raises(ValueError):
        KalshiFees("flat")


def test_kalshis_own_worked_examples():
    """docs.kalshi.com/getting_started/fee_rounding, both for a $0.01 balance."""
    assert KalshiFees(balance_step=0.01).fill("a", 0.055, 1) == pytest.approx(0.005, abs=1e-12)
    fees = KalshiFees(balance_step=0.01)  # 3.2 at 50c adds $0.004 of rounding a fill: the third gives a cent back
    assert [fees.fill("b", 0.5, 3.2) for _ in range(3)] == pytest.approx([0.06, 0.06, 0.05], abs=1e-12)


def test_rounding_is_given_back_over_an_orders_fills():
    one, many = KalshiFees(), KalshiFees()
    whole = one.fill("a", 0.33, 5)
    parts = sum(many.fill("b", 0.33, 0.05) for _ in range(100))
    exact = 0.07 * 5 * 0.33 * 0.67
    assert exact <= whole < exact + 0.0002
    assert exact <= parts < exact + 0.0003  # without the give-back 100 fills would cost up to a cent more
    assert all(many.fill("c", p, 0.01) >= 0 for p in (0.001, 0.5, 0.999))


# --------------------------------------------------------------------------- engines


def test_hftbacktest_book_and_clocks(tmp_path):
    hb = pytest.importorskip("hftbacktest")
    from hftbacktest.types import DEPTH_CLEAR_EVENT, TRADE_EVENT

    m = load_market(TICKER, DAY, dest=_seed(tmp_path))
    ev = m.to_hftbacktest()
    kinds = ev["ev"] & 0xFF
    assert (kinds == DEPTH_CLEAR_EVENT).sum() == 4 and (kinds == TRADE_EVENT).sum() == 2
    venue = m.to_hftbacktest(clock="venue")
    assert (venue["exch_ts"] <= venue["local_ts"]).all() and (np.diff(venue["exch_ts"]) >= 0).all()
    asset = (hb.BacktestAsset().data(ev).linear_asset(1.0).constant_order_latency(0, 0).risk_adverse_queue_model()
             .no_partial_fill_exchange().trading_value_fee_model(0, 0).tick_size(m.tick).lot_size(0.01))
    h = hb.HashMapMarketDepthBacktest([asset])
    h.wait_next_feed(False, 10**17)
    h.elapse(T0 + 2 * SEC - h.current_timestamp)
    d = h.depth(0)
    assert (round(d.best_bid, 6), d.best_bid_qty, round(d.best_ask, 6), d.best_ask_qty) == (0.045, 100.0, 0.048, 20.0)
    h.elapse(3 * SEC)
    assert round(h.depth(0).best_bid, 6) == 0.046
    h.close()


@pytest.mark.parametrize("value", [1.0, 0.0, 0.5])
def test_nautilus_fills_fee_and_settlement_match_the_sum_by_hand(tmp_path, value):
    pytest.importorskip("nautilus_trader")
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.enums import OrderSide, TimeInForce
    from nautilus_trader.model.objects import Price, Quantity
    from nautilus_trader.trading.strategy import Strategy

    from kalshieye.nautilus import KALSHI, USD, add_markets, instrument_id

    iid, fills = instrument_id(TICKER), []

    class Buy(Strategy):
        def on_start(self):
            self.clock.set_time_alert_ns("go", T0 + 6 * SEC, self.go)

        def go(self, _):
            self.submit_order(self.order_factory.limit(iid, OrderSide.BUY, Quantity(40, 2), Price(0.049, 4),
                                                       time_in_force=TimeInForce.IOC))

        def on_order_filled(self, e):
            fills.append((str(e.last_px), str(e.last_qty)))

    m = load_market(TICKER, DAY, dest=_seed(tmp_path, value=value))
    engine = BacktestEngine(BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True)))
    fee = add_markets(engine, [m], starting_balance=1_000)
    engine.add_strategy(Buy())
    engine.run()
    assert fills[:2] == [("0.0480", "20.00"), ("0.0490", "20.00")]
    # 0.07 x 20 x P x (1 - P): 0.0639744 and 0.0652386, each up to a millionth. Balances land on $0.0001:
    # 0.064, then 0.0653 with too little left over to give back.
    assert fee.total == pytest.approx(0.1293, abs=1e-9)
    end = engine.portfolio.account(KALSHI).balance_total(USD).as_decimal()
    assert end == Decimal(1000) - Decimal("1.94") - Decimal("0.1293") + 40 * Decimal(str(value))
    assert not engine.cache.positions_open()
    engine.dispose()


def _run(m, steps, again=False, **options):
    """Run ``steps`` (seconds after noon, function of the strategy) on ``m``; the fills and the final balance."""
    pytest.importorskip("nautilus_trader")
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.enums import OrderSide, TimeInForce
    from nautilus_trader.model.objects import Price, Quantity
    from nautilus_trader.trading.strategy import Strategy

    from kalshieye.nautilus import KALSHI, USD, add_markets, instrument_id

    iid, fills = instrument_id(TICKER), []

    class Steps(Strategy):
        def on_start(self):
            self.orders = []
            for n, (at, do) in enumerate(steps):
                self.clock.set_time_alert_ns(f"step{n}", T0 + round(at * SEC), lambda _, do=do: do(self))

        def order(self, side, size, price, tif="GTC", **more):
            o = self.order_factory.limit(iid, OrderSide[side], Quantity(size, 2), Price(price, 4), time_in_force=TimeInForce[tif], **more)
            self.orders.append(o)
            self.submit_order(o)

        def on_order_filled(self, e):
            fills.append((round((e.ts_event - T0) / SEC, 3), e.order_side.name, float(e.last_px), float(e.last_qty)))

    engine = BacktestEngine(BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True)))
    try:
        add_markets(engine, [m], **options)
        engine.add_strategy(Steps())
        engine.run()
        if again:
            fills.clear()
            engine.reset()
            engine.run()
        return fills, float(engine.portfolio.account(KALSHI).balance_total(USD))
    finally:
        engine.dispose()


def _quiet(tmp_path, later=50, **more):
    """A book that says nothing between 2 and ``later`` seconds, then loses its best ask."""
    return load_market(TICKER, DAY, dest=_seed(tmp_path, [
        _book(0, 1, "yes", 0.22, 5_000.0, snap=True), _book(0, 1, "no", 0.7, 100.0, snap=True), _book(2 * SEC, 2, "yes", 0.21, 1.0),
        _book(later * SEC, 3, "no", 0.7, -100.0)], **more))


def test_nautilus_order_meets_the_book_at_its_arrival_not_at_the_next_message(tmp_path):
    fills, _ = _run(_quiet(tmp_path), [(10, lambda s: s.order("BUY", 10, 0.3, "IOC"))], latency_ms=200)
    assert fills[0] == (10.2, "BUY", 0.3, 10.0)


def test_nautilus_a_short_the_account_cannot_cover_stops_the_run(tmp_path):
    pytest.importorskip("nautilus_trader")
    from kalshieye.nautilus import KalshiRuleBroken

    m = _quiet(tmp_path, trades=[])
    with pytest.raises(KalshiRuleBroken, match="1 - P"):  # 4,000 sold at 22c takes $3,120
        _run(m, [(10, lambda s: s.order("SELL", 4000, 0.22, "IOC"))], starting_balance=900)
    fills, end = _run(m, [(10, lambda s: s.order("SELL", 1000, 0.22, "IOC"))], starting_balance=900)
    fee = 0.07 * 1000 * 0.22 * 0.78
    assert end == pytest.approx(900 + 220 - fee - 1000, abs=1e-3)  # settled YES: the loss is there


def test_nautilus_spending_more_than_the_balance_stops_the_run(tmp_path):
    pytest.importorskip("nautilus_trader")
    from kalshieye.nautilus import KalshiRuleBroken

    with pytest.raises(KalshiRuleBroken, match="can't pay"):  # 40 at 30c is all of the $12, and the fee is more
        _run(_quiet(tmp_path), [(10, lambda s: s.order("BUY", 40, 0.3, "IOC"))], starting_balance=12)


def test_nautilus_a_second_run_starts_from_the_same_money(tmp_path):
    m = _quiet(tmp_path, trades=[])
    sell = [(10, lambda s: s.order("SELL", 600, 0.22, "IOC"))]
    assert _run(m, sell, starting_balance=900) == _run(m, sell, starting_balance=900, again=True)


def test_nautilus_an_order_after_the_close_stops_the_run(tmp_path):
    pytest.importorskip("nautilus_trader")
    from kalshieye.nautilus import KalshiRuleBroken

    m = _quiet(tmp_path, later=50, trades=[])
    with pytest.raises(KalshiRuleBroken, match="closed"):
        _run(m, [(60, lambda s: s.order("BUY", 10, 0.3))])


def test_nautilus_nothing_fills_after_the_close(tmp_path):
    m = _quiet(tmp_path, later=70, trades=[])
    fills, end = _run(m, [(59.9, lambda s: s.order("BUY", 10, 0.3, "IOC"))], latency_ms=200)
    assert (fills, end) == ([], 1000.0)


def test_nautilus_refuses_a_price_between_steps(tmp_path):
    pytest.importorskip("nautilus_trader")
    from kalshieye.nautilus import KalshiRuleBroken

    with pytest.raises(KalshiRuleBroken, match="valid_price"):
        _run(_quiet(tmp_path), [(10, lambda s: s.order("BUY", 10, 0.225))])


def test_nautilus_keeps_the_queue_through_a_snapshot(tmp_path):
    book = [_book(0, 1, "yes", 0.4, 100.0, snap=True), _book(0, 1, "no", 0.5, 9.0, snap=True),
            _book(20 * SEC, 5, "yes", 0.4, 100.0, snap=True), _book(20 * SEC, 5, "no", 0.5, 9.0, snap=True)]
    behind = [(30 * SEC, "a", 0.4, 30.0, "no")]
    m = load_market(TICKER, DAY, dest=_seed(tmp_path / "1", book, trades=behind))
    assert _run(m, [(10, lambda s: s.order("BUY", 10, 0.4))], queue_position=True)[0] == []
    m = load_market(TICKER, DAY, dest=_seed(tmp_path / "2", book, trades=behind + [(31 * SEC, "b", 0.4, 90.0, "no")]))
    assert [f[:3] for f in _run(m, [(10, lambda s: s.order("BUY", 10, 0.4))], queue_position=True)[0]][:1] == [(31.0, "BUY", 0.4)]


def test_nautilus_cancels_on_time_and_refuses_an_expiry_it_would_miss(tmp_path):
    pytest.importorskip("nautilus_trader")
    from datetime import datetime, timezone

    from kalshieye.nautilus import KalshiRuleBroken

    late = [(15 * SEC, "a", 0.21, 5_000.0, "no")]
    m = _quiet(tmp_path, trades=late)
    place = (5, lambda s: s.order("BUY", 10, 0.25))
    assert _run(m, [place], latency_ms=100)[0][0][0] == 15.0
    assert _run(m, [place, (8, lambda s: s.cancel_order(s.orders[0]))], latency_ms=100)[0] == []
    assert _run(m, [place, (8, lambda s: s.cancel_all_orders(s.orders[0].instrument_id))], latency_ms=100)[0] == []
    until = datetime.fromtimestamp(T0 // SEC + 12, timezone.utc)
    with pytest.raises(KalshiRuleBroken, match="cancel_order"):
        _run(m, [(5, lambda s: s.order("BUY", 10, 0.25, "GTD", expire_time=until))], latency_ms=100)
