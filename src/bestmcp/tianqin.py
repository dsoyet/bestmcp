import asyncio
import math
import queue
import threading
import time
from collections.abc import Mapping
from concurrent.futures import Future
from contextlib import asynccontextmanager, suppress
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from pydantic import Field, PositiveInt

from .config import Tianqin
from .pricing import metrics

Symbol = Annotated[
    str,
    Field(
        pattern=r"^(KQ\.[mi]@)?(SHFE|DCE|CZCE|CFFEX|INE|GFEX|SSE|SZSE)\.[a-zA-Z0-9_&-]{1,48}$"
    ),
]
Symbols = Annotated[list[Symbol], Field(min_length=1, max_length=20)]
Count = Annotated[int, Field(ge=1, le=500)]
Exchange = Literal["SHFE", "DCE", "CZCE", "CFFEX", "INE", "GFEX"]
Product = Annotated[str, Field(pattern="^[A-Za-z]{1,12}$")]


def connect(cfg):
    from tqsdk import TqApi, TqAuth, TqSim

    return TqApi(
        account=TqSim(),
        auth=TqAuth(cfg.username, cfg.password),
        web_gui=False,
        debug=False,
        disable_print=True,
    )


def clean(value):
    if isinstance(value, Mapping):
        return {
            str(k): clean(v) for k, v in value.items() if not str(k).startswith("_")
        }
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, date):
        return value.isoformat()
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value if isinstance(value, (str, int, float, bool)) else None


def records(frame):
    return frame.to_dict(orient="records")


class Worker:
    """Only the owner thread touches TqApi or its mutable snapshots."""

    def __init__(self, cfg: Tianqin, app):
        self.cfg = cfg
        self.queue = queue.Queue(cfg.max_pending)
        self.stop = threading.Event()
        self.state = "idle"
        self.api = None
        self.subscriptions = {}
        self.register(app)

    @asynccontextmanager
    async def lifespan(self):
        thread = threading.Thread(target=self.run, name="tianqin")
        thread.start()
        try:
            yield
        finally:
            self.stop.set()
            await asyncio.to_thread(thread.join)

    def close(self):
        if self.api is not None:
            with suppress(Exception):
                self.api.close()
            self.api = None
        self.subscriptions.clear()

    def run(self):
        last = time.monotonic()
        try:
            while not self.stop.is_set():
                try:
                    deadline, query, future = self.queue.get(timeout=0.1)
                except queue.Empty:
                    if self.api is not None:
                        try:
                            if time.monotonic() - last >= self.cfg.idle_seconds:
                                self.close()
                                self.state = "idle"
                            else:
                                self.api.wait_update(deadline=time.time() + 0.1)
                        except Exception:  # noqa: BLE001 - wait_update propagates untyped SDK task failures
                            self.close()
                            self.state = "disconnected"
                    continue
                if not future.set_running_or_notify_cancel():
                    continue
                try:
                    self.deadline = deadline
                    self.check()
                    if self.api is None:
                        self.state = "connecting"
                        self.api = connect(self.cfg)
                    else:
                        # Pump live subscriptions even if the queue never goes idle.
                        self.api.wait_update(deadline=time.time() + 0.01)
                    self.state = "connected"
                    self.check()
                    result = clean(query(self.api))
                    self.check()
                    future.set_result(
                        {
                            "source": "TqSdk",
                            "retrieved_at": datetime.now(UTC).isoformat(),
                            "data": result,
                        }
                    )
                except Exception as exc:  # noqa: BLE001 - TqSdk reports permissions with plain Exception
                    denied = isinstance(exc, PermissionError) or any(
                        word in str(exc).lower()
                        for word in (
                            "权限",
                            "授权",
                            "购买",
                            "专业版",
                            "permission",
                            "forbidden",
                            "401",
                            "403",
                        )
                    )
                    self.close()
                    self.state = "disconnected"
                    if denied:
                        reason = "Tianqin permission denied"
                    elif (
                        isinstance(exc, TimeoutError)
                        or type(exc).__name__ == "TqTimeoutError"
                    ):
                        reason = "Tianqin request timed out"
                    elif isinstance(exc, QueryError):
                        reason = str(exc)
                    else:
                        reason = "Tianqin connection or query failed"
                    future.set_exception(RuntimeError(reason))
                last = time.monotonic()
                if len(self.subscriptions) >= self.cfg.max_subscriptions:
                    self.close()
                    self.state = "idle"
        finally:
            self.close()
            self.state = "stopped"

    def check(self):
        if self.stop.is_set() or time.monotonic() >= self.deadline:
            raise TimeoutError

    async def submit(self, query):
        future = Future()
        try:
            self.queue.put_nowait((time.monotonic() + self.cfg.timeout, query, future))
        except queue.Full:
            raise RuntimeError("Tianqin queue full") from None
        try:
            return await asyncio.wait_for(asyncio.wrap_future(future), self.cfg.timeout)
        except TimeoutError:
            raise RuntimeError("Tianqin request timed out") from None

    def subscribe(self, key, create):
        self.check()
        if key not in self.subscriptions:
            if len(self.subscriptions) >= self.cfg.max_subscriptions:
                raise QueryError("Subscription limit reached. Retry with fewer symbols")
            self.subscriptions[key] = create()
        return self.subscriptions[key]

    def quote(self, symbol):
        q = self.subscribe(("quote", symbol), lambda: self.api.get_quote(symbol))
        while not (q.get("datetime") or q.get("expired")):
            self.check()
            self.api.wait_update(deadline=time.time() + 0.2)
        return dict(q, symbol=symbol)

    def register(self, app):
        @app.tool()
        async def tianqin_status() -> dict[str, Any]:
            """Report the lazy SDK worker connection state."""
            return {"state": self.state}

        @app.tool()
        async def tianqin_quotes(symbols: Symbols) -> dict[str, Any]:
            """Latest futures or option quotes, e.g. ["SHFE.rb2705"]. Check Asia/Shanghai quote timestamps."""
            return await self.submit(lambda api: [self.quote(s) for s in symbols])

        @app.tool()
        async def tianqin_series(
            symbol: Symbol,
            period_seconds: Annotated[int, Field(ge=0, le=86400)] = 60,
            count: Count = 100,
        ) -> dict[str, Any]:
            """Recent K lines in whole minutes, or ticks when period_seconds=0. Timestamps in ns."""
            if period_seconds % 60:
                raise ValueError("Use whole minute periods")

            def fetch(api):
                series = self.subscribe(
                    (symbol, period_seconds),
                    lambda: (
                        api.get_kline_serial(symbol, period_seconds, data_length=500)
                        if period_seconds
                        else api.get_tick_serial(symbol, data_length=500)
                    ),
                )
                while not api.is_serial_ready(series):
                    self.check()
                    api.wait_update(deadline=time.time() + 0.2)
                return [
                    row
                    for row in records(series.tail(count))
                    if row.get("datetime", 0) > 0
                ]

            return await self.submit(fetch)

        @app.tool()
        async def tianqin_contracts(symbols: Symbols) -> dict[str, Any]:
            """Look up contract specifications for the supplied symbols."""
            return await self.submit(
                lambda api: records(api.query_symbol_info(symbols))
            )

        @app.tool()
        async def tianqin_main(
            exchange: Exchange,
            product: Product,
            history_days: Annotated[int, Field(ge=0, le=500)] = 0,
        ) -> dict[str, Any]:
            """Main mapping (underlying_symbol) and optional historical main contracts."""
            symbol = f"KQ.m@{exchange}.{product}"

            def fetch(api):
                result = {"current": self.quote(symbol)}
                if history_days:
                    result["history"] = records(
                        api.query_his_cont_quotes(symbol, n=history_days)
                    )
                return result

            return await self.submit(fetch)

        @app.tool()
        async def tianqin_calendar(start: date, end: date) -> dict[str, Any]:
            """Exchange calendar for an inclusive date range."""
            check_range(start, end)
            return await self.submit(
                lambda api: records(api.get_trading_calendar(start, end))
            )

        @app.tool()
        async def tianqin_term_structure(
            exchange: Exchange, product: Product
        ) -> dict[str, Any]:
            """Unexpired futures prices ordered by expiration."""

            def fetch(api):
                symbols = api.query_quotes(
                    ins_class="FUTURE",
                    exchange_id=exchange,
                    product_id=product,
                    expired=False,
                )
                return sorted(
                    (self.quote(s) for s in symbols), key=lambda q: q["expire_datetime"]
                )

            return await self.submit(fetch)

        @app.tool()
        async def tianqin_option_chain(
            underlying: Symbol,
            offset: Annotated[int, Field(ge=0)] = 0,
            limit: Count = 100,
        ) -> dict[str, Any]:
            """Unexpired option contracts by expiry and strike. Use tianqin_quotes for prices."""

            def fetch(api):
                codes = list(
                    api.query_options(underlying_symbol=underlying, expired=False)
                )
                rows = records(api.query_symbol_info(codes)) if codes else []
                rows.sort(
                    key=lambda x: (
                        x["expire_datetime"],
                        x["strike_price"],
                        x["option_class"],
                    )
                )
                return {
                    "total": len(rows),
                    "offset": offset,
                    "items": rows[offset : offset + limit],
                }

            return await self.submit(fetch)

        @app.tool()
        async def tianqin_greeks(
            symbol: Symbol,
            rate: Annotated[float, Field(ge=-0.2, le=1)] = 0.025,
            model: Literal[
                "auto", "american_futures", "black76", "black_scholes"
            ] = "auto",
            price_source: Literal["mid", "last"] = "mid",
        ) -> dict[str, Any]:
            """Estimate implied volatility and per-unit Greeks. ACT/365, flat rate, no dividends."""

            def fetch(api):
                option = self.quote(symbol)
                base = self.quote(option["underlying_symbol"])
                try:
                    return metrics(option, base, time.time(), rate, model, price_source)
                except ValueError as exc:
                    raise QueryError(str(exc)) from None

            return await self.submit(fetch)

        @app.tool()
        async def tianqin_rankings(
            symbol: Symbol,
            ranking: Literal["LONG", "SHORT", "VOLUME"] = "LONG",
            days: Annotated[int, Field(ge=1, le=20)] = 1,
        ) -> dict[str, Any]:
            """Public exchange member rankings."""
            return await self.submit(
                lambda api: records(
                    api.query_symbol_ranking(symbol, ranking_type=ranking, days=days)
                )
            )

        @app.tool()
        async def tianqin_edb(
            ids: Annotated[list[PositiveInt], Field(min_length=1, max_length=20)],
            start: date,
            end: date,
        ) -> dict[str, Any]:
            """Sparse EDB observations by indicator ID, without alignment or filling."""
            check_range(start, end)
            return await self.submit(
                lambda api: records(
                    api.query_edb_data(ids, start, end).reset_index(names="date")
                )
            )


class QueryError(Exception):
    pass


def check_range(start, end):
    if not 0 <= (end - start).days <= 366:
        raise ValueError("Use an ordered range up to 366 days")
