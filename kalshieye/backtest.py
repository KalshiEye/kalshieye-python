"""Kalshi markets from Kalshi Eye files, ready for a backtester.

    from kalshieye.backtest import load_market, list_markets

    m = load_market("KXBTC15M-26OCT251200-00", "2026-10-25")
    events = m.to_hftbacktest()              # hftbacktest and pm-hftbacktest event array
    book, trades = m.to_nautilus()[1:]       # see kalshieye.nautilus

Needs ``pip install "kalshieye[backtest]"``. Files are read from ``dest`` (``./kalshieye-data``) and downloaded
first when they aren't there and an API key is set. The free sample on Hugging Face has the same layout.

Everything is in YES terms: a YES bid is a bid, and a NO bid at p is an ask at 1 - p. Prices are counted in
1/10,000ths of a dollar and sizes in millionths of a contract, so nothing is lost to rounding: many Kalshi markets
trade in tenths of a cent near 0 and 1.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date as _date
from datetime import timedelta
from pathlib import Path
from typing import Any, Iterable

PRICE_UNITS = 10_000  # per dollar: Kalshi's finest price step is $0.0001
SIZE_UNITS = 1_000_000  # per contract
TAKER_RATE = 0.07
MAKER_RATE = 0.0175  # series whose fee_type is quadratic_with_maker_fees
DATASETS = ("book_l2", "trades", "settlements", "markets", "incidents")


class MissingData(RuntimeError):
    """A file or row a backtest needs isn't there."""


# --------------------------------------------------------------------------- fees


class KalshiFees:
    """Kalshi's trade fee for one market, with its rounding, fill by fill (docs.kalshi.com, Fee Rounding).

    A fill costs rate x contracts x P x (1 - P), rounded up to $0.000001; the account's balance is then rounded to
    ``balance_step`` and what that overcharges is given back across the order's later fills. ``balance_step`` is
    $0.0001 for an account opened with Kalshi directly, $0.01 for one held through a broker. A series that charges
    makers does so at a quarter of the taker rate; the others charge takers only."""

    def __init__(self, fee_type: str | None = "quadratic", multiplier: float | None = 1.0, *, balance_step: float = 0.0001) -> None:
        kind = fee_type or "quadratic"
        if not kind.startswith("quadratic"):
            raise ValueError(f"fee_type {kind!r} isn't one this knows (quadratic, quadratic_with_maker_fees)")
        m = 1.0 if multiplier is None else float(multiplier)
        self.taker_rate = TAKER_RATE * m
        self.maker_rate = MAKER_RATE * m if "maker" in kind else 0.0
        self._step = round(balance_step * 1e6)
        self._carry: dict[Any, int] = {}

    def fill(self, order: Any, price: float, size: float, *, buy: bool = True, maker: bool = False) -> float:
        """The fee in dollars of one fill of ``order`` (any key that names the order)."""
        from fractions import Fraction

        p, q = Fraction(round(price * PRICE_UNITS), PRICE_UNITS), Fraction(round(size * SIZE_UNITS), SIZE_UNITS)
        rate = Fraction(str(round(self.maker_rate if maker else self.taker_rate, 10)))
        micro = 1_000_000
        trade_fee = -((-rate * q * p * (1 - p) * micro) // 1)
        change = (-p * q if buy else p * q) * micro - trade_fee
        aligned = (change // self._step) * self._step
        rounding = change - aligned
        carry = self._carry.get(order, 0) + rounding
        net = trade_fee + rounding
        rebate = min((carry // self._step) * self._step, (net // self._step) * self._step)
        self._carry[order] = carry - rebate
        return float(net - rebate) / micro


# --------------------------------------------------------------------------- one market


@dataclass
class Market:
    """One Kalshi market over the days asked for.

    ``ts``, ``px``, ``qty``, ``side``, ``clear``, ``snapshot``, ``last``: the book as level sizes, in order.
    ``qty`` is the size now resting at ``px`` (not the change); ``side`` is 1 for bids, -1 for asks; a ``clear`` row
    empties both sides before a snapshot; ``last`` ends a message, when the book is whole again."""

    ticker: str
    series: str
    ts: Any
    ts_venue: Any
    seq: Any
    side: Any
    px: Any
    qty: Any
    clear: Any
    snapshot: Any
    last: Any
    trade_ts: Any
    trade_ts_venue: Any
    trade_px: Any
    trade_qty: Any
    trade_side: Any
    trade_ids: Any
    open_ns: int | None = None
    close_ns: int | None = None
    end_ns: int | None = None  # the end of the last day loaded
    settlement_value: float | None = None
    fee_type: str | None = None
    fee_multiplier: float | None = None
    price_ranges: list[tuple[float, float, float]] = field(default_factory=list)
    gaps: list[dict[str, Any]] = field(default_factory=list)
    unanchored_rows: int = 0  # changes before the first snapshot: there is no book to add them to, so they're left out
    below_zero: int = 0  # changes that took a level below nothing (a message was missed); the level is taken as empty

    @property
    def tick(self) -> float:
        """The market's finest price step. Tapered markets use a coarser one in the middle: see ``valid_price``."""
        return min(step for _, _, step in self._ranges())

    def _ranges(self) -> list[tuple[float, float, float]]:
        if not self.price_ranges:
            raise MissingData(f"{self.ticker} isn't in the markets files loaded, so its price steps and fees aren't known "
                              "(a market listed late in a day is in the next day's file: load that day too)")
        return self.price_ranges

    def valid_price(self, price: float, *, up: bool = False) -> float:
        """The nearest price Kalshi accepts at or below ``price`` (at or above with ``up``)."""
        units = price * PRICE_UNITS
        grid = set()
        for lo, hi, step in self._ranges():
            a, b, s = (round(x * PRICE_UNITS) for x in (lo, hi, step))
            k = min(max((units - a) // s, 0), (b - a) // s)
            grid.update(a + s * j for j in (k, k + 1) if a <= a + s * j <= b)
        ok = [g for g in grid if (g >= units - 1e-6 if up else g <= units + 1e-6) and 0 < g < PRICE_UNITS]
        if not ok:
            raise ValueError(f"no valid price {'at or above' if up else 'at or below'} {price}")
        return (min(ok) if up else max(ok)) / PRICE_UNITS

    def fees(self, *, balance_step: float = 0.0001) -> KalshiFees:
        if self.fee_type is None:
            self._ranges()  # says so when the market's row isn't there
            raise MissingData(f"{self.ticker} has no fee_type in the markets file, so its fee isn't known")
        return KalshiFees(self.fee_type, self.fee_multiplier, balance_step=balance_step)

    def payout(self, contracts: float) -> float:
        """What ``contracts`` of YES pay at settlement (negative contracts: YES sold)."""
        if self.settlement_value is None:
            raise MissingData(f"{self.ticker} has no settlement in the days loaded: add the day it settled")
        return contracts * self.settlement_value

    def to_hftbacktest(self, *, clock: str = "recv", until_close: bool = True) -> Any:
        """The market as an hftbacktest event array (hftbacktest 2.x and pm-hftbacktest).

        ``clock``: "recv" puts the recorder's receive time on both of hftbacktest's clocks. "venue" puts Kalshi's
        own time on the exchange clock, so your strategy sees each change as late as our recorder did. Keep a
        reference to the array while the backtest runs: hftbacktest reads it in place."""
        import numpy as np
        from hftbacktest.types import (
            BUY_EVENT,
            DEPTH_CLEAR_EVENT,
            DEPTH_EVENT,
            EXCH_EVENT,
            LOCAL_EVENT,
            SELL_EVENT,
            TRADE_EVENT,
            event_dtype,
        )

        if clock not in ("recv", "venue"):
            raise ValueError("clock must be recv or venue")
        # hftbacktest clears one side at a time, so each clear row becomes two: bids down to 0, asks up to 1.
        row = np.repeat(np.arange(len(self.ts)), np.where(self.clear, 2, 1))
        second = np.r_[False, row[1:] == row[:-1]]
        clear = self.clear[row]
        bid = np.where(clear, ~second, self.side[row] > 0)
        book_ev = np.where(clear, DEPTH_CLEAR_EVENT, DEPTH_EVENT) | np.where(bid, BUY_EVENT, SELL_EVENT)
        book_px = np.where(clear, np.where(second, PRICE_UNITS, 0), self.px[row])
        trade_ev = TRADE_EVENT | np.where(self.trade_side > 0, BUY_EVENT, SELL_EVENT)
        # Trades first: at one time the trade comes before the level it took from, so the queue counts it once.
        ts = np.concatenate([self.trade_ts, self.ts[row]])
        venue = np.concatenate([self.trade_ts_venue, self.ts_venue[row]])
        ev = np.concatenate([trade_ev, book_ev])
        px = np.concatenate([self.trade_px, book_px])
        qty = np.concatenate([self.trade_qty, self.qty[row]])
        keep = np.ones(len(ts), bool)
        if until_close and self.close_ns is not None:
            keep = ts <= self.close_ns
        idx = np.flatnonzero(keep)
        idx = idx[np.argsort(ts[idx], kind="stable")]
        out = np.zeros(len(idx), event_dtype)
        out["ev"] = ev[idx].astype("u8") | np.uint64(EXCH_EVENT | LOCAL_EVENT)
        out["px"] = px[idx] / PRICE_UNITS
        out["qty"] = qty[idx] / SIZE_UNITS
        out["local_ts"] = ts[idx]
        if clock == "recv":
            out["exch_ts"] = ts[idx]
        else:
            # Kalshi's time where the message has one, never going back and never after we received it.
            out["exch_ts"] = np.minimum(np.maximum.accumulate(np.minimum(np.where(venue[idx] > 0, venue[idx], 0), ts[idx])), ts[idx])
            first = np.flatnonzero(out["exch_ts"] > 0)
            if len(first):
                out["exch_ts"][: first[0]] = np.minimum(out["exch_ts"][first[0]], out["local_ts"][: first[0]])
            else:
                out["exch_ts"] = ts[idx]
        return out

    def to_nautilus(self, *, trades: bool = True) -> Any:
        """``(instrument, book, trades)`` for NautilusTrader: see ``kalshieye.nautilus``."""
        from kalshieye.nautilus import convert

        return convert(self, trades=trades)


# --------------------------------------------------------------------------- reading files


DAY_NS = 86_400_000_000_000


def _day_ns(day: str) -> int:
    return (_date.fromisoformat(day) - _date(1970, 1, 1)).days * DAY_NS


def _days(start: str, end: str | None) -> list[str]:
    a = _date.fromisoformat(str(start))
    b = _date.fromisoformat(str(end or start))
    if b < a:
        raise ValueError("end_date is before start_date")
    return [(a + timedelta(days=i)).isoformat() for i in range((b - a).days + 1)]


def _paths(root: Path, dataset: str, days: Iterable[str], series: str) -> list[Path]:
    out: list[Path] = []
    for d in days:
        base = root / dataset / f"date={d}"
        out += sorted((base / f"series={series}").glob("*.parquet")) or sorted(base.glob("*.parquet"))
    return out


def _read(paths: list[Path], columns: list[str], ticker: str | None = None, series: str | None = None) -> Any:
    """One table, file after file in day order, with only the rows asked for (whole row groups are skipped unread)."""
    import pyarrow as pa
    import pyarrow.dataset as ds

    def table(path: Path) -> Any:
        d = ds.dataset(str(path), format="parquet", partitioning=None)
        t = d.to_table(columns=[c for c in columns if c in d.schema.names], filter=keep)
        for c in columns:  # a column added later: older files don't have it
            if c not in t.column_names:
                if c != "is_block_trade":
                    raise MissingData(f"{path} has no {c} column")
                t = t.append_column(c, pa.nulls(t.num_rows))
        return t.select(columns)

    keep = None
    if ticker is not None:
        keep = ds.field("ticker") == ticker
    elif series is not None:
        keep = ds.field("series") == series
    tables = [table(p) for p in paths]
    return pa.concat_tables(tables, promote_options="permissive") if tables else None


def _ns(column: Any) -> Any:
    """Nanoseconds since 1970 as int64, 0 for a missing time."""
    import numpy as np
    import pyarrow as pa
    import pyarrow.compute as pc

    whole = column.combine_chunks() if isinstance(column, pa.ChunkedArray) else column
    if pa.types.is_timestamp(whole.type):
        whole = whole.cast(pa.timestamp("ns", tz=whole.type.tz))
    return np.asarray(pc.fill_null(whole.cast(pa.int64()), 0))


_ASKED: set[tuple[str, ...]] = set()  # asked for once in this process: a file that doesn't exist isn't asked for per market


def _ensure(root: Path, days: list[str], series: str, client: Any, datasets: Iterable[str]) -> None:
    asked = (str(root), days[0], days[-1], series)
    missing = [d for d in datasets if (*asked, d) not in _ASKED and any(not _paths(root, d, [day], series) for day in days)]
    if not missing:
        return
    if client is None:
        from kalshieye.client import Client

        client = Client()
        if not client.api_key:
            if "book_l2" in missing or "settlements" in missing:
                raise MissingData(f"no {', '.join(missing)} files for {series} in {root}, and no API key to download them "
                                  "(set KALSHIEYE_API_KEY, or point dest at a folder that has them)")
            return
    client.download(missing, days[0], days[-1], series=[series], dest=root)
    _ASKED.update((*asked, d) for d in missing)


def _settlements(root: Path, days: list[str], series: str, client: Any) -> list[Path]:
    """The settlements files of ``days`` and, when it can be had, of the day after: a market closing at midnight is in it."""
    after = (_date.fromisoformat(days[-1]) + timedelta(days=1)).isoformat()
    if (str(root), after, series) not in _ASKED and not _paths(root, "settlements", [after], series):
        from kalshieye.client import ApiError, Client

        client = client or Client()
        if client.api_key:
            try:
                client.download(["settlements"], after, after, series=[series], dest=root)
            except ApiError as e:
                if e.status not in (400, 402, 403, 404, 422):  # not published yet, or past the plan's days
                    raise
            _ASKED.add((str(root), after, series))
    return _paths(root, "settlements", [*days, after], series)


def list_markets(series: str, start_date: str, end_date: str | None = None, *, dest: str | Path = "kalshieye-data",
                 client: Any = None) -> list[str]:
    """The tickers of ``series`` that closed on those days (UTC) and settled YES or NO, by close time. A day's last
    market often settles just after midnight, so the next day's settlements are read too when they can be had."""
    root, days, series = Path(dest), _days(start_date, end_date), series.upper()
    _ensure(root, days, series, client, ("settlements",))
    t = _read(_settlements(root, days, series, client), ["ticker", "result", "close_ts"], series=series)
    rows = {} if t is None else {r["ticker"]: c for r, c in zip(t.select(["ticker", "result"]).to_pylist(), _ns(t["close_ts"]).tolist())
                                 if r["result"] in ("yes", "no") and _day_ns(days[0]) < c <= _day_ns(days[-1]) + DAY_NS}
    return sorted(rows, key=lambda k: (rows[k], k))


def load_market(ticker: str, start_date: str, end_date: str | None = None, *, dest: str | Path = "kalshieye-data",
                client: Any = None, series: str | None = None) -> Market:
    """One market's book and trades from ``start_date`` to ``end_date`` (UTC days, both included), with how it settled,
    its price steps, its fee schedule and the times the book or trades weren't fully seen (``gaps``). ``series`` is for the few tickers that don't start with
    their series' name."""
    import numpy as np
    import pyarrow as pa
    import pyarrow.compute as pc

    ticker = ticker.upper()
    series = (series or ticker.split("-")[0]).upper()
    root, days = Path(dest), _days(start_date, end_date)
    _ensure(root, days, series, client, DATASETS)
    raw = _read(_paths(root, "book_l2", days, series), ["ts_recv", "ts_venue", "seq", "is_snapshot", "side", "price", "size"], ticker)
    if raw is None or not raw.num_rows:
        raise MissingData(f"no order book rows for {ticker} from {days[0]} to {days[-1]}")
    book, unknown = _levels(raw)
    tr = _read(_paths(root, "trades", days, series), ["ts_recv", "ts_venue", "trade_id", "yes_price", "size", "taker_side", "is_block_trade"], ticker)
    if tr is not None:  # block trades are agreed off the book: they take nothing from it
        tr = tr.filter(pc.and_(pc.invert(pc.fill_null(tr["is_block_trade"].cast(pa.bool_()), False)), pc.is_valid(tr["taker_side"])))
    if tr is not None and tr.num_rows:
        tts = _ns(tr["ts_recv"])
        ids = np.asarray(tr["trade_id"].to_pylist(), dtype=object)
        _, once = np.unique([i if i is not None else f"row {n}" for n, i in enumerate(ids)], return_index=True)
        o = np.sort(once)
        o = o[np.argsort(tts[o], kind="stable")]
        trades = {
            "trade_ts": tts[o], "trade_ts_venue": _ns(tr["ts_venue"])[o], "trade_ids": ids[o],
            "trade_px": np.rint(tr["yes_price"].to_numpy()[o] * PRICE_UNITS).astype("i8"),
            "trade_qty": np.rint(tr["size"].to_numpy()[o] * SIZE_UNITS).astype("i8"),
            "trade_side": np.where(np.asarray(tr["taker_side"].to_pylist(), dtype=object)[o] == "yes", 1, -1).astype("i1"),
        }
    else:
        none = np.zeros(0, "i8")
        trades = {"trade_ts": none, "trade_ts_venue": none, "trade_px": none, "trade_qty": none,
                  "trade_side": none.astype("i1"), "trade_ids": none.astype(object)}
    m = Market(ticker=ticker, series=series, **book, **trades, end_ns=_day_ns(days[-1]) + DAY_NS)

    ref = _read(_paths(root, "markets", days, series),
                ["ticker", "open_ts", "close_ts", "price_ranges", "fee_type", "fee_multiplier"], ticker)
    if ref is not None and ref.num_rows:
        last = {c: ref[c][ref.num_rows - 1].as_py() for c in ("price_ranges", "fee_type", "fee_multiplier")}
        m.open_ns = int(_ns(ref["open_ts"])[-1]) or None
        m.close_ns = int(_ns(ref["close_ts"])[-1]) or None
        m.fee_type, m.fee_multiplier = last["fee_type"], last["fee_multiplier"]
        m.price_ranges = [(float(r["start"]), float(r["end"]), float(r["step"])) for r in json.loads(last["price_ranges"] or "[]")]
    columns = ["ticker", "result", "settlement_value", "close_ts"]
    st = _read(_paths(root, "settlements", days, series), columns, ticker)
    if st is None or not st.num_rows:
        st = _read(_settlements(root, days, series, client), columns, ticker)
    if st is not None and st.num_rows:
        value = st["settlement_value"][st.num_rows - 1].as_py()
        m.settlement_value = value if value is not None else {"yes": 1.0, "no": 0.0}.get(str(st["result"][st.num_rows - 1].as_py()))
        m.close_ns = int(_ns(st["close_ts"])[-1]) or m.close_ns
    inc = _read(_paths(root, "incidents", days, series), ["hour_start", "coverage_pct", "blind_s", "detail"])
    first = min(int(m.ts[0]), max(m.open_ns or int(m.ts[0]), _day_ns(days[0])))
    end = min(m.close_ns or m.end_ns, m.end_ns)
    if inc is not None:
        for i, h in enumerate(_ns(inc["hour_start"]).tolist()):
            if h < end and h + 3_600_000_000_000 > first:
                m.gaps.append({"start_ns": h, "end_ns": h + 3_600_000_000_000,
                               **{c: inc[c][i].as_py() for c in ("coverage_pct", "blind_s", "detail")}})
    for d in days:
        h = _day_ns(d)
        for dataset, what in (("book_l2", "order book"), ("trades", "trades"), ("incidents", "incidents")):
            if h < end and h + DAY_NS > first and not _paths(root, dataset, [d], series):
                m.gaps.append({"start_ns": h, "end_ns": h + DAY_NS, "coverage_pct": 0.0 if dataset == "book_l2" else None,
                               "blind_s": 86_400.0 if dataset == "book_l2" else None, "detail": f"no {what} file for {d}"})
    opened = max(m.open_ns or int(m.ts[0]), _day_ns(days[0]))
    if int(m.ts[0]) - opened > 1_000_000_000:
        unknown.insert(0, (opened, int(m.ts[0])))
    for a, b in unknown:
        b = min(b or end, end)
        if b > a:
            m.gaps.append({"start_ns": a, "end_ns": b, "coverage_pct": 0.0, "blind_s": (b - a) / 1e9, "detail": "book unknown"})
    m.gaps.sort(key=lambda g: g["start_ns"])
    return m


def _levels(raw: Any) -> tuple[dict[str, Any], list[tuple[int, int | None]]]:
    """book_l2 rows as the size resting at each level after every change, with a clear before each snapshot; and the times
    the book was unknown, each until the next snapshot (None: to the end)."""
    import numpy as np
    import pyarrow.compute as pc

    ts, seq = _ns(raw["ts_recv"]), np.asarray(pc.fill_null(raw["seq"], 0).combine_chunks())
    # The files' own order, never by seq: a book can come from two connections, and each counts for itself.
    order = np.argsort(ts, kind="stable")
    ts, seq = ts[order], seq[order]
    venue = _ns(raw["ts_venue"])[order]
    snap = np.asarray(raw["is_snapshot"].combine_chunks().to_numpy(zero_copy_only=False)).astype(bool)[order]
    side_col = raw["side"].combine_chunks()
    yes = np.asarray(pc.fill_null(pc.equal(side_col, "yes"), False).to_numpy(zero_copy_only=False))[order]
    has = np.asarray(pc.and_(pc.is_valid(side_col), pc.is_valid(raw["price"].combine_chunks())).to_numpy(zero_copy_only=False))[order]
    price = np.asarray(pc.fill_null(raw["price"], 0.0).combine_chunks())[order]
    size = np.asarray(pc.fill_null(raw["size"], 0.0).combine_chunks())[order]
    side = np.where(yes, 1, -1).astype("i1")
    units = np.rint(price * PRICE_UNITS).astype("i8")
    px = np.where(yes, units, PRICE_UNITS - units)
    change = np.rint(size * SIZE_UNITS).astype("i8")

    prev_ts, prev_snap = np.r_[np.int64(-1), ts[:-1]], np.r_[False, snap[:-1]]
    starts = snap & (~prev_snap | (ts != prev_ts))
    era = np.cumsum(starts)
    use = has & (era > 0)
    unanchored = int((has & (era == 0)).sum())

    # An empty snapshot is Kalshi's own (a seq, no venue time: a book with no orders) or ours: the book is unknown.
    seen = np.asarray(pc.is_valid(raw["seq"].combine_chunks()).to_numpy(zero_copy_only=False))[order]
    at = np.flatnonzero(starts)
    unknown = [(int(ts[a]), int(ts[at[j + 1]]) if j + 1 < len(at) else None)
               for j, a in enumerate(at.tolist()) if not has[a] and (not seen[a] or venue[a] > 0)]

    # A level's size is the running sum of its changes since the last snapshot.
    i = np.flatnonzero(use)
    o = i[np.lexsort((i, px[i], side[i], era[i]))]
    new = np.ones(len(o), bool)
    if len(o):
        new[1:] = (era[o][1:] != era[o][:-1]) | (side[o][1:] != side[o][:-1]) | (px[o][1:] != px[o][:-1])
    total = np.cumsum(change[o])
    begin = np.flatnonzero(new)
    base = np.repeat(total[begin] - change[o][begin], np.diff(np.r_[begin, len(o)])) if len(o) else total
    now = total - base
    below = 0
    if len(o) and (now < 0).any():  # a missed message: that level restarts from empty, as Book does
        group = np.cumsum(new) - 1
        ends = np.r_[begin[1:], len(o)]
        for g in np.unique(group[now < 0]):
            left = 0
            for k in range(begin[g], ends[g]):
                left += int(change[o[k]])
                if left < 0:
                    below, left = below + 1, 0
                now[k] = left
    qty = np.zeros(len(ts), "i8")
    qty[o] = now

    # One clear row ahead of each snapshot's rows.
    s = np.flatnonzero(starts)
    pos = np.concatenate([s, i])
    clear = np.r_[np.ones(len(s), bool), np.zeros(len(i), bool)]
    k = np.lexsort((~clear, pos))
    pos, clear = pos[k], clear[k]
    is_snap = snap[pos]
    last = np.ones(len(pos), bool)
    if len(pos) > 1:  # a snapshot's rows are one message; every change is its own
        last[:-1] = ~(is_snap[:-1] & is_snap[1:] & (era[pos][:-1] == era[pos][1:]))
    return {
        "ts": ts[pos], "ts_venue": venue[pos], "seq": seq[pos], "side": np.where(clear, 0, side[pos]).astype("i1"),
        "px": np.where(clear, 0, px[pos]), "qty": np.where(clear, 0, qty[pos]), "clear": clear, "snapshot": is_snap,
        "last": last, "unanchored_rows": unanchored, "below_zero": below,
    }, unknown
