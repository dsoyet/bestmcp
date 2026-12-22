import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP

from bestmcp import config, tdx, trading
from bestmcp.server import create_app


@asynccontextmanager
async def client(settings):
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http,
        streamable_http_client("http://127.0.0.1:8000/mcp", http_client=http) as (
            rx,
            tx,
            _,
        ),
        ClientSession(rx, tx) as session,
    ):
        info = await session.initialize()
        assert info.serverInfo.name == "bestmcp"
        yield session


def test_example_disabled():
    async def run():
        async with client(config.load(Path("config.example.toml"))) as session:
            assert not (await session.list_tools()).tools

    asyncio.run(run())


def test_boundary_and_isolation(monkeypatch, tmp_path):
    for method in (
        "send_order",
        "cancel_order",
        "track_trade_history",
        "acquire_market_data",
        "preview_qmt_intent",
    ):
        with pytest.raises(ValueError):
            trading.rpc(None, "mock", 1, method)

    def rpc(client_type, address, timeout, method, *args):
        if address == "bad":
            raise RuntimeError("offline")
        if method == "get_server_status":
            return {"gateways": {"G": {"state": "READY"}}}
        if method == "get_gateway_snapshot":
            return {
                "instance_id": "A",
                "sequence": 3,
                "status": {"state": "READY", "trades_initialized": True},
                "account_positions": {
                    "positions": {
                        "state": "unavailable",
                        "sync_complete": False,
                        "items": [],
                    }
                },
                "trades": [],
            }
        if method == "get_trade_history_status":
            return {"symbol": {"synchronized": False, "coverage_start_ms": 123}}
        if method == "get_income_history":
            return {"cursor": args[1]["cursor"], "asset": args[1]["asset"]}
        raise AssertionError(method)

    monkeypatch.setattr(trading, "rpc", rpc)
    settings = config.load(Path("config.example.toml"))
    for module in ("trading", "wechat", "email", "tianqin"):
        settings[module]["enabled"] = True
    settings["trading"]["servers"] = {"one": "ok", "two": "bad"}
    settings["wechat"]["state_dir"] = tmp_path
    (tmp_path / "session.json").write_text("invalid")

    async def run():
        async with client(settings) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert not tools["wechat_send_message"].annotations.readOnlyHint
            assert tools["wechat_send_message"].annotations.idempotentHint is False
            assert set(tools["wechat_send_message"].inputSchema["properties"]) == {
                "text"
            }
            assert all(
                t.annotations.readOnlyHint
                for n, t in tools.items()
                if n != "wechat_send_message"
            )
            assert "tianqin_quotes" in tools and "email_thread" in tools
            assert (await session.call_tool("trading_send_order", {})).isError
            status = (await session.call_tool("trading_status", {})).structuredContent
            assert status["one"]["connected"] and not status["two"]["connected"]
            args = {"server": "one", "gateway": "G"}
            for table in ("positions", "trades"):
                result = (
                    await session.call_tool("trading_snapshot", args | {"table": table})
                ).structuredContent
                assert result["items"] is None and not result["synchronized"]
            assert result["trade_history"]["symbol"]["coverage_start_ms"] == 123
            response = await session.call_tool(
                "trading_income", args | {"asset": "USD", "cursor": "next"}
            )
            assert response.structuredContent["result"] == {
                "asset": "USD",
                "cursor": "next",
            }

    asyncio.run(run())


def test_tdx_sdk_schema_and_boundary(monkeypatch):
    upstream = FastMCP("mock", stateless_http=True, json_response=True)
    seen = []

    @upstream.tool()
    async def wenda_news_query(query: str, markets: list[int]) -> dict[str, Any]:
        seen.append((query, markets))
        return {"rows": [1]}

    @upstream.tool()
    async def tdx_add_stock():
        raise AssertionError

    app = upstream.streamable_http_app()
    original = tdx.streamable_http_client

    @asynccontextmanager
    async def transport(url, http_client):
        assert http_client.headers["Authorization"] == "Bearer mock"
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http,
            original(url, http_client=http) as streams,
        ):
            yield streams

    monkeypatch.setattr(tdx, "streamable_http_client", transport)

    async def run():
        async with app.router.lifespan_context(app):
            cfg = {
                "tdx": {
                    "enabled": True,
                    "url": "http://127.0.0.1:8001/mcp",
                    "token": "mock",
                }
            }
            async with client(cfg) as session:
                tools = {t.name: t for t in (await session.list_tools()).tools}
                assert set(tools) == {"tdx_status", "tdx_wenda_news_query"}
                assert (
                    tools["tdx_wenda_news_query"].inputSchema
                    == (await upstream.list_tools())[0].inputSchema
                )
                assert (await session.call_tool("tdx_add_stock", {})).isError
                response = await session.call_tool(
                    "tdx_wenda_news_query", {"query": "test", "markets": [1, 2]}
                )
                assert response.structuredContent == {"rows": [1]}
                assert seen == [("test", [1, 2])]

    asyncio.run(run())


def test_vnpy_local_rep(monkeypatch):
    import zmq.asyncio

    async def run():
        with zmq.asyncio.Context() as ctx, ctx.socket(zmq.REP) as rep:
            port = rep.bind_to_random_port("tcp://127.0.0.1")
            cfg = {
                "trading": {
                    "enabled": True,
                    "servers": {"mock": f"tcp://127.0.0.1:{port}"},
                    "timeout": 1,
                }
            }
            async with client(cfg) as session:
                from vnpy.rpc import RpcClient

                clients = []
                init = RpcClient.__init__

                def track(self):
                    init(self)
                    clients.append(self)

                monkeypatch.setattr(RpcClient, "__init__", track)

                async def call(tool, args, method, params, reply):
                    pending = asyncio.create_task(session.call_tool(tool, args))
                    request = await asyncio.wait_for(rep.recv_pyobj(), timeout=3)
                    assert request == [method, params, {}]
                    if reply is not None:
                        await rep.send_pyobj(reply)
                    response = await asyncio.wait_for(pending, timeout=3)
                    rpc_client = clients.pop()
                    assert rpc_client._socket_req.closed and rpc_client._context.closed
                    return response

                spot = "BINANCE_SPOT_LIVE"
                logical = "BINANCE_LIVE"
                status = {
                    "state": "READY",
                    "kind": "binance_spot",
                    "logical_name": logical,
                }
                gateways = {spot: status}
                response = await call(
                    "trading_status",
                    {},
                    "get_server_status",
                    (),
                    (True, {"gateways": gateways}),
                )
                assert (
                    response.structuredContent["mock"]["status"]["gateways"] == gateways
                )

                args = {"server": "mock", "gateway": spot}
                rows = [
                    {
                        "vt_accountid": f"{spot}.LDUSDC",
                        "accountid": "LDUSDC",
                        "balance": 100,
                    }
                ]
                snapshot = {
                    "instance_id": "A",
                    "sequence": 3,
                    "status": status,
                    "account_positions": {
                        "accounts": {
                            "state": "live",
                            "sync_complete": True,
                            "items": rows,
                        }
                    },
                }
                response = await call(
                    "trading_snapshot",
                    args | {"table": "accounts"},
                    "get_gateway_snapshot",
                    (spot,),
                    (True, snapshot),
                )
                assert response.structuredContent["items"] == rows

                tool = "trading_wallet_balances"
                method = "get_wallet_balances"
                result = {
                    "ok": True,
                    "quote_asset": "USDT",
                    "wallets": [
                        {"name": "Earn", "enabled": True, "balance": "100.00"},
                        {"name": "Spot", "enabled": True, "balance": "0.01"},
                        {"name": "Futures", "enabled": False, "balance": "0"},
                    ],
                    "total": "100.01",
                    "queried_at": "2026-01-01T00:00:00+00:00",
                }
                logical_args = args | {"gateway": logical}
                response = await call(
                    tool, logical_args, method, (logical, "USDT"), (True, result)
                )
                assert response.structuredContent == {
                    **logical_args,
                    "source": "Bridge.get_wallet_balances",
                    "result": result,
                }

                failure = dict(
                    result,
                    ok=False,
                    quote_asset="BTC",
                    wallets=[],
                    total=None,
                    error="WALLET_QUERY_FAILED",
                )
                response = await call(
                    tool,
                    args | {"quote_asset": "BTC"},
                    method,
                    (spot, "BTC"),
                    (True, failure),
                )
                assert response.structuredContent["result"] == failure

                # A legacy vn.py server returns a remote KeyError. No reply simulates timeout.
                for reply in (
                    (False, "Traceback ... KeyError: 'get_wallet_balances'"),
                    None,
                ):
                    response = await call(tool, args, method, (spot, "USDT"), reply)
                    assert response.isError and response.structuredContent is None
                    assert "Trading RPC failed or timed out" in response.content[0].text
                    assert "Traceback" not in response.content[0].text

    # zmq.asyncio needs add_reader, unavailable on Windows' default Proactor loop.
    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
