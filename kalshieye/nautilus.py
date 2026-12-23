"""Kalshi Eye markets in NautilusTrader (nautilus_trader 1.231).

    from kalshieye.backtest import load_market
    from kalshieye.nautilus import add_markets, instrument_id

    markets = [load_market(t, "2026-10-25") for t in tickers]
    engine = BacktestEngine(...)
    add_markets(engine, markets, starting_balance=1_000, latency_ms=50)   # venue, instruments, books, trades, fees, settlement
    engine.add_strategy(MyStrategy(instrument_id(tickers[0])))
    engine.run()

Each market is a ``BinaryOption`` in YES terms on the venue KALSHI. Orders walk every level of the book, pay Kalshi's
fee, and whatever is held at the close settles at the market's own result.

What Kalshi would not accept stops the run with an error rather than giving a number: a price between the market's steps,
an order after the close, or a fill the account can't pay for (selling YES you don't hold takes 1 - P a contract).
"""

from __future__ import annotations

from typing import Any, Iterable

from nautilus_trader.backtest.models import FeeModel, LatencyModel
from nautilus_trader.common.actor import Actor
from nautilus_trader.model.data import BookOrder, InstrumentClose, OrderBookDelta, OrderBookDeltas, TradeTick
from nautilus_trader.model.enums import (
    AccountType,
    AggressorSide,
    AssetClass,
    BookAction,
    BookType,
    CurrencyType,
    InstrumentCloseType,
    LiquiditySide,
    OmsType,
    OrderSide,
    RecordFlag,
    TimeInForce,
)
from nautilus_trader.execution.messages import CancelAllOrders
from nautilus_trader.model.events import OrderPendingCancel, OrderPendingUpdate, OrderSubmitted, OrderUpdated
from nautilus_trader.model.identifiers import InstrumentId, Symbol, TradeId, Venue
from nautilus_trader.model.instruments import BinaryOption
from nautilus_trader.model.objects import Currency, Money, Price, Quantity

from kalshieye.backtest import PRICE_UNITS, SIZE_UNITS, Market, MissingData

KALSHI = Venue("KALSHI")
# NautilusTrader keeps dollars to the cent, which would round every fee: Kalshi's balances go finer than that.
USD = Currency("USD", 6, 840, "United States dollar", CurrencyType.FIAT)
PRICE_PRECISION = 4
SIZE_PRECISION = 2


def instrument_id(ticker: str) -> InstrumentId:
    return InstrumentId(Symbol(ticker.upper()), KALSHI)


class KalshiRuleBroken(RuntimeError):
    """The strategy did something Kalshi would have refused, or the engine can't do as Kalshi would: no result, not a wrong one."""


class KalshiFeeModel(FeeModel):
    """Kalshi's fee for each market, rounded over an order's fills as Kalshi does. Settlement is free.

    With ``cash``, it also keeps the account as Kalshi would and raises at a fill the account couldn't pay for: past its
    cash NautilusTrader ends the run with a line in the log and no error."""

    def __init__(self, markets: Iterable[Market], *, balance_step: float = 0.0001, cash: float | None = None) -> None:
        super().__init__()
        self._markets, self._step, self._start = list(markets), balance_step, cash
        self.reset()

    def reset(self) -> None:
        self._fees = {instrument_id(m.ticker): m.fees(balance_step=self._step) for m in self._markets}
        self._cash, self._held = self._start, dict.fromkeys(self._fees, 0.0)
        self.total = 0.0  # the fees paid so far

    def get_commission(self, order, fill_qty, fill_px, instrument):
        buy, price, size = order.side == OrderSide.BUY, float(fill_px), float(fill_qty)
        fee = 0.0
        if not order.client_order_id.value.startswith("EXPIRATION"):
            fee = self._fees[instrument.id].fill(order.client_order_id.value, price, size, buy=buy,
                                                 maker=order.liquidity_side == LiquiditySide.MAKER)
        self.total += fee
        if self._cash is not None:
            change = size if buy else -size
            self._cash -= change * price + fee
            self._held[instrument.id] += change
            short = -sum(h for h in self._held.values() if h < 0)
            if self._cash - short < -1e-6:
                raise KalshiRuleBroken(
                    f"{instrument.id.symbol}: the account can't pay for this fill: ${self._cash:,.2f} would be left with {short:g} YES "
                    "sold. Kalshi takes the price and the fee of a buy, and 1 - P for each YES sold that isn't held")
        return Money(fee, USD)


class _Kalshi(Actor):
    """Holds the run to Kalshi's rules, and wakes the engine at the moment each order, change or cancel arrives.

    NautilusTrader looks at orders on their way only when the next data comes in, after applying it. In a quiet market that is an order filling against a book from well after it arrived."""

    def __init__(self, markets: list[Market], fees: KalshiFeeModel, latency_ns: int) -> None:
        super().__init__()
        self._markets = {instrument_id(m.ticker): m for m in markets}
        self._account, self._latency, self._n = fees, latency_ns, 0

    def on_start(self) -> None:
        self.msgbus.subscribe(topic="events.order.*", handler=self._event)

    def on_stop(self) -> None:
        self.msgbus.unsubscribe(topic="events.order.*", handler=self._event)

    def on_reset(self) -> None:
        self._account.reset()

    def watch(self, engine: Any) -> None:
        """Hear ``cancel_all_orders``: unlike every other command, no event says it was sent."""
        execute = engine.kernel.exec_engine.execute

        def heard(command: Any) -> None:
            execute(command)
            if isinstance(command, CancelAllOrders):
                self._wake(self.clock.timestamp_ns() + self._latency)

        engine.kernel.msgbus.deregister(endpoint="ExecEngine.execute", handler=execute)
        engine.kernel.msgbus.register(endpoint="ExecEngine.execute", handler=heard)

    def _wake(self, at: int) -> None:
        if at > self.clock.timestamp_ns():
            self._n += 1
            self.clock.set_time_alert_ns(f"kalshi-{self._n}", at, lambda _: None)

    def _price(self, event: Any, price: Any) -> None:
        if price is not None and not event.client_order_id.value.startswith("EXPIRATION"):
            m, p = self._markets[event.instrument_id], float(price)
            if not 0 < p < 1 or abs(m.valid_price(p) - p) > 1e-9:
                raise KalshiRuleBroken(f"{m.ticker}: {p:.4f} isn't a price Kalshi accepts there: use market.valid_price()")

    def _event(self, event: Any) -> None:
        if getattr(event, "instrument_id", None) not in self._markets:
            return
        if isinstance(event, (OrderSubmitted, OrderPendingUpdate, OrderPendingCancel)):
            self._wake(self.clock.timestamp_ns() + self._latency)
            order = self.cache.order(event.client_order_id)
            if isinstance(event, OrderSubmitted) and order is not None:
                m = self._markets[event.instrument_id]
                if self.clock.timestamp_ns() >= m.close_ns:
                    raise KalshiRuleBroken(f"{m.ticker}: an order sent once the market had closed: check market.close_ns")
                self._price(event, order.price if order.has_price else None)
                if order.time_in_force == TimeInForce.GTD:
                    raise KalshiRuleBroken("NautilusTrader ends an order with an expiry only at the market's next data, which can be "
                                           "after it filled: send it good till canceled, and cancel_order() at that time")
        elif isinstance(event, OrderUpdated):
            self._price(event, event.price)


def convert(m: Market, *, trades: bool = True) -> tuple[BinaryOption, list[Any], list[TradeTick]]:
    """``(instrument, book, trades)``. ``book`` holds one ``OrderBookDeltas`` per message, so a strategy never sees half
    a snapshot. A snapshot of a book already known is given as what it changes, so a resting order keeps its place in the
    queue. Rows after the close are left out, and the book is emptied at the close."""
    if m.close_ns is None:
        raise MissingData(f"{m.ticker} has no close time in the files loaded")
    iid = instrument_id(m.ticker)
    tick = f"{m.tick:.4f}"
    inst = BinaryOption(
        instrument_id=iid,
        raw_symbol=Symbol(m.ticker),
        asset_class=AssetClass.ALTERNATIVE,
        currency=USD,
        price_precision=PRICE_PRECISION,
        price_increment=Price.from_str(tick),
        size_precision=SIZE_PRECISION,
        size_increment=Quantity.from_str("0.01"),
        activation_ns=m.open_ns or 0,
        expiration_ns=m.close_ns,
        ts_event=0,
        ts_init=0,
        outcome="Yes",
    )
    n = int((m.ts <= m.close_ns).sum())
    ts, seq, side, px, qty = (a[:n].tolist() for a in (m.ts, m.seq, m.side, m.px, m.qty))
    clear, snap, last = (a[:n].tolist() for a in (m.clear, m.snapshot, m.last))
    prices: dict[int, Price] = {}
    book: list[Any] = []

    def level(action: BookAction, bid: bool, p: int, q: int, flags: int, i: int) -> OrderBookDelta:
        price = prices.get(p)
        if price is None:
            price = prices[p] = Price(p / PRICE_UNITS, PRICE_PRECISION)
        order = BookOrder(OrderSide.BUY if bid else OrderSide.SELL, price, Quantity(q / SIZE_UNITS, SIZE_PRECISION), 0)
        return OrderBookDelta(iid, action, order, flags, max(seq[i], 0), ts[i], ts[i])

    def send(rows: list[tuple[BookAction, bool, int, int]], i: int, *, wipe: bool = False, snapshot: bool = False) -> None:
        kind = RecordFlag.F_SNAPSHOT if snapshot else 0
        out = [OrderBookDelta(iid, BookAction.CLEAR, None, kind | (0 if rows else RecordFlag.F_LAST), max(seq[i], 0), ts[i], ts[i])] if wipe else []
        out += [level(*r, kind | (RecordFlag.F_LAST if k == len(rows) - 1 else 0), i) for k, r in enumerate(rows)]
        if out:
            book.append(OrderBookDeltas(iid, out))

    hundredth = SIZE_UNITS // 100
    now: dict[tuple[bool, int], int] = {}
    i = 0
    while i < n:
        if not clear[i]:
            key, q = (side[i] > 0, px[i]), qty[i]
            if q < hundredth // 2:
                now.pop(key, None)
                send([(BookAction.DELETE, *key, 0)], i)
            else:
                now[key] = q
                send([(BookAction.UPDATE, *key, q)], i)
            i += 1
            continue
        j = i
        while not last[j] and j + 1 < n:
            j += 1
        new = {(side[k] > 0, px[k]): qty[k] for k in range(i + 1, j + 1) if qty[k] >= hundredth // 2}
        if now and new:
            gone = [(BookAction.DELETE, *k, 0) for k in now if k not in new]
            send(gone + [(BookAction.UPDATE, *k, q) for k, q in new.items() if now.get(k) != q], i)
        else:
            send([(BookAction.ADD, *k, q) for k, q in new.items()], i, wipe=True, snapshot=True)
        now, i = new, j + 1
    end = min(m.close_ns, m.end_ns or m.close_ns)  # nothing trades after the close, or past the days loaded
    book.append(OrderBookDeltas(iid, [OrderBookDelta(iid, BookAction.CLEAR, None, RecordFlag.F_SNAPSHOT | RecordFlag.F_LAST, 0, end, end)]))
    ticks: list[TradeTick] = []
    if trades:
        for t, p, q, s, tid in zip(m.trade_ts.tolist(), m.trade_px.tolist(), m.trade_qty.tolist(), m.trade_side.tolist(), m.trade_ids):
            size = Quantity(q / SIZE_UNITS, SIZE_PRECISION)
            if t <= m.close_ns and size > 0:
                ticks.append(TradeTick(iid, Price(p / PRICE_UNITS, PRICE_PRECISION), size,
                                       AggressorSide.BUYER if s > 0 else AggressorSide.SELLER, TradeId(str(tid)), t, t))
    return inst, book, ticks


def settlement(m: Market) -> InstrumentClose:
    """The event that settles a market at its close. The venue needs the same value in ``settlement_prices``."""
    if m.settlement_value is None or m.close_ns is None:
        raise MissingData(f"{m.ticker} has no settlement in the days loaded: add the day it settled")
    return InstrumentClose(instrument_id(m.ticker), Price(m.settlement_value, PRICE_PRECISION), InstrumentCloseType.CONTRACT_EXPIRED,
                           m.close_ns, m.close_ns)


def add_markets(engine: Any, markets: Iterable[Market], *, starting_balance: float = 1_000.0, latency_ms: float = 0.0,
                balance_step: float = 0.0001, trades: bool = True, settle: bool = True, **venue: Any) -> KalshiFeeModel:
    """Add the KALSHI venue and every market to a ``BacktestEngine``: instrument, book, trades, and settlement at the
    close. ``latency_ms`` is how long an order, change or cancel takes to reach Kalshi. ``settle=False`` is for markets that settle after the days loaded: what you hold stays open. ``venue`` goes to ``engine.add_venue`` (``queue_position=True``). Returns the fee
    model, whose ``total`` is the exact fee paid."""
    markets = list(markets)
    cash = None if venue.get("allow_cash_borrowing") else starting_balance
    fee = KalshiFeeModel(markets, balance_step=balance_step, cash=cash)
    settled = [settlement(m) if settle else None for m in markets]
    options: dict[str, Any] = {
        "venue": KALSHI, "oms_type": OmsType.NETTING, "account_type": AccountType.CASH, "base_currency": USD,
        "starting_balances": [Money(starting_balance, USD)], "book_type": BookType.L2_MBP, "fee_model": fee,
        "liquidity_consumption": True,
        "settlement_prices": {instrument_id(m.ticker): float(m.settlement_value) for m in markets if settle},
    }
    if "latency_model" in venue or "starting_balances" in venue:
        raise ValueError("give latency_ms and starting_balance instead: the checks against Kalshi's rules need them")
    delay = round(latency_ms * 1_000_000)
    if delay:
        options["latency_model"] = LatencyModel(base_latency_nanos=delay)
    rules = _Kalshi(markets, fee, delay)
    engine.add_actor(rules)
    if delay:
        rules.watch(engine)
    engine.add_venue(**{**options, **venue})
    for m, close in zip(markets, settled):
        inst, book, ticks = convert(m, trades=trades)
        engine.add_instrument(inst)
        if ticks:  # before the book: at one time the trade comes before the level it took from
            engine.add_data(ticks, sort=False)
        engine.add_data(book, sort=False)
        if close is not None:
            engine.add_data([close], sort=False)
    engine.sort_data()
    return fee
