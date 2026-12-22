import asyncio
import math
import signal
from dataclasses import is_dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import Field

from .config import Trading

READS = frozenset(
    {
        "get_server_status",
        "get_wallet_balances",
        "get_gateway_snapshot",
        "get_trade_history_status",
        "get_income_history",
    }
)
Limit = Annotated[int, Field(ge=1, le=200)]


def rpc(client_type, address, timeout, method, *args):
    if method not in READS:
        raise ValueError("RPC method denied")
    client = client_type()
    try:
        # A fresh request socket avoids a stale REQ state after timeout and needs no PUB listener.
        client._socket_req.connect(address)
        return getattr(client, method)(*args, timeout=max(1, int(timeout * 1000)))
    except Exception:  # noqa: BLE001 - never forward remote tracebacks or pickle errors
        raise RuntimeError("Trading RPC failed or timed out") from None
    finally:
        client._context.destroy(linger=0)


def serialize(value):
    if is_dataclass(value):
        value = vars(value)  # includes dynamically assigned vt_* IDs and source_account
    if isinstance(value, dict):
        return {
            str(k): serialize(v) for k, v in value.items() if not str(k).startswith("_")
        }
    if isinstance(value, (list, tuple, set)):
        return [serialize(v) for v in value]
    if isinstance(value, Enum):
        return value.name
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def register(app, config: Trading):
    # vn.py 4.6 registers SIGINT on import, which must happen on the main
    # thread. Leave interrupt handling to the HTTP server.
    previous = signal.getsignal(signal.SIGINT)
    try:
        from vnpy.rpc import RpcClient
    finally:
        signal.signal(signal.SIGINT, previous)

    async def read(server, method, *args):
        if server not in config.servers:
            raise ValueError("Unknown trading server")
        return await asyncio.to_thread(
            rpc, RpcClient, config.servers[server], config.timeout, method, *args
        )

    @app.tool()
    async def trading_status(server: str | None = None) -> dict[str, Any]:
        """List servers and gateway status. Use gateway keys for snapshots and income."""

        async def status(name):
            try:
                data = await read(name, "get_server_status")
                return {"connected": True, "status": serialize(data)}
            except RuntimeError:
                return {"connected": False, "error": "RPC unavailable"}

        names = list(config.servers) if server is None else [server]
        return dict(zip(names, await asyncio.gather(*(status(n) for n in names))))

    @app.tool()
    async def trading_wallet_balances(
        server: str, gateway: str, quote_asset: str = "USDT"
    ) -> dict[str, Any]:
        """Read Binance wallet valuations by logical name or live Spot gateway.

        Check result.ok before using result.total. Never add OMS account balances.
        """
        data = await read(server, "get_wallet_balances", gateway, quote_asset)
        return {
            "server": server,
            "gateway": gateway,
            "source": "Bridge.get_wallet_balances",
            "result": serialize(data),
        }

    @app.tool()
    async def trading_snapshot(
        server: str,
        gateway: str,
        table: Literal["accounts", "positions", "orders", "active_orders", "trades"],
        symbol: str | None = None,
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Limit = 100,
    ) -> dict[str, Any]:
        """Read one gateway's OMS table. Accounts show trading equity only.

        Pages are live snapshots. Check sync and history before inferring absence.
        """
        snap = await read(server, "get_gateway_snapshot", gateway)
        status = snap["status"]
        if table in ("positions", "accounts"):
            evidence = dict(snap["account_positions"][table])
            rows = evidence.pop("items")
            synced = (
                evidence.get("sync_complete") is True
                and evidence.get("state") == "live"
            )
        else:
            rows = snap[table]
            key = "orders" if table == "active_orders" else table
            synced = (
                bool(status.get(key + "_initialized"))
                and status.get("state") == "READY"
            )
            evidence = {"sync_complete": synced, "scope": "OMS snapshot"}
        history = None
        if table == "trades":
            history = await read(server, "get_trade_history_status", gateway, symbol)
            scoped = history.get("symbol") or history
            complete = scoped.get(
                "synchronized", history.get("sync_complete", history.get("initialized"))
            )
            synced = bool(
                status.get("state") == "READY"
                and history.get("scope")
                and complete
                and scoped.get("state") in ("synchronized", "synchronized_empty")
            )
            evidence = {"sync_complete": synced, "scope": history.get("scope")}
        if symbol:
            if table == "accounts":
                raise ValueError("Accounts do not have symbols")
            rows = [
                r
                for r in rows
                if (
                    r.get("vt_symbol")
                    if isinstance(r, dict)
                    else getattr(r, "vt_symbol", None)
                )
                == symbol
            ]
        end = offset + limit
        return serialize(
            {
                "server": server,
                "gateway": gateway,
                "table": table,
                "source": "Trading Server OMS",
                "retrieved_at": datetime.now(UTC),
                "instance_id": snap["instance_id"],
                "sequence": snap["sequence"],
                "status": status,
                "evidence": evidence,
                "trade_history": history,
                "synchronized": synced,
                "items": rows[offset:end] if rows or synced else None,
                "observed_count": len(rows) if rows or synced else None,
                "offset": offset,
                "limit": limit,
                "next_offset": end if end < len(rows) else None,
            }
        )

    @app.tool()
    async def trading_income(
        server: str,
        gateway: str,
        account: str | None = None,
        contract: str | None = None,
        asset: str | None = None,
        income_type: str | None = None,
        start: str | None = None,
        end: str | None = None,
        product_type: str | None = None,
        product_id: str | None = None,
        original_income_type: str | None = None,
        limit: Limit = 100,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Read the gateway ledger. Use ISO timestamps with offsets, end exclusive. Preserve returned cursor."""
        filters = {
            "account": account,
            "contract": contract,
            "asset": asset,
            "income_type": income_type,
            "start": start,
            "end": end,
            "limit": limit,
            "cursor": cursor,
        }
        filters.update(
            {
                k: v
                for k, v in {
                    "product_type": product_type,
                    "product_id": product_id,
                    "original_income_type": original_income_type,
                }.items()
                if v is not None
            }
        )
        data = await read(server, "get_income_history", gateway, filters)
        return {"server": server, "gateway": gateway, "result": serialize(data)}
