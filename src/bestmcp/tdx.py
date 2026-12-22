import asyncio
import time
from contextlib import asynccontextmanager

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import PaginatedRequestParams, ToolAnnotations

from .config import TDX

# Only reviewed research operations. Discovery never expands this boundary.
ALLOWED = {
    name if name.startswith("tdx_") else "tdx_" + name: name
    for name in (
        "tdx_lookup_stock",
        "tdx_quotes",
        "tdx_futures_quotes",
        "tdx_option_t_quote",
        "tdx_kline",
        "tdx_api_data",
        "tdx_security_deep_info",
        "tdx_screener",
        "tdx_indicator_select",
        "tdx_technical_indicator_lookup",
        "tdx_technical_indicator_query",
        "wenda_news_query",
        "wenda_notice_query",
        "wenda_report_query",
        "wenda_macro_query",
    )
}


class Research:
    def __init__(self, config: TDX):
        self.config = config
        self.tools = {}
        self.state = "pending"
        self.retry_at = 0
        self.discovery = None

    @asynccontextmanager
    async def session(self):
        async with (
            asyncio.timeout(self.config.timeout),
            streamable_http_client(self.config.url, http_client=self.http) as (
                rx,
                tx,
                _,
            ),
            ClientSession(rx, tx) as session,
        ):
            await session.initialize()
            yield session

    @asynccontextmanager
    async def lifespan(self):
        headers = {"Authorization": "Bearer " + self.config.token}
        async with httpx.AsyncClient(
            headers=headers, timeout=self.config.timeout
        ) as self.http:
            self.discovery = asyncio.create_task(self.refresh())
            try:
                yield
            finally:
                self.discovery.cancel()
                await asyncio.gather(self.discovery, return_exceptions=True)

    async def discover(self):
        # Keep the entire server's tools/list usable during a long upstream outage.
        if self.state == "ready" or time.monotonic() < self.retry_at:
            return
        if self.discovery is None or self.discovery.done():
            self.discovery = asyncio.create_task(self.refresh())
        await asyncio.wait([self.discovery], timeout=2)

    async def refresh(self):
        try:
            found = {}
            async with self.session() as session:
                params = None
                while True:
                    page = await session.list_tools(params=params)
                    for tool in page.tools:
                        if tool.name in ALLOWED.values() and not (
                            tool.annotations and tool.annotations.readOnlyHint is False
                        ):
                            found[tool.name] = tool
                    if not page.nextCursor:
                        break
                    params = PaginatedRequestParams(cursor=page.nextCursor)
            self.tools = {
                local: found[remote].model_copy(
                    update={
                        "name": local,
                        "annotations": ToolAnnotations(readOnlyHint=True),
                    }
                )
                for local, remote in ALLOWED.items()
                if remote in found
            }
            self.state = "ready" if self.tools else "no reviewed tools"
        except (ExceptionGroup, OSError, httpx.HTTPError, ValueError, RuntimeError):
            self.state = "unavailable"
        self.retry_at = time.monotonic() + 10

    async def call(self, name, arguments):
        if name not in ALLOWED or name not in self.tools:
            raise ValueError("Unknown TDX tool")
        try:
            async with self.session() as session:
                return await session.call_tool(ALLOWED[name], arguments)
        except (ExceptionGroup, OSError, httpx.HTTPError, ValueError, RuntimeError):
            self.state = "unavailable"
            raise RuntimeError("TDX query failed or timed out") from None
