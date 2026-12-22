import argparse
import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import ValidationError

from . import config, email, tdx, tianqin, trading, wechat

logger = logging.getLogger(__name__)


class Server(FastMCP):
    research = None

    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            if tool.annotations is None:
                tool.annotations = ToolAnnotations(readOnlyHint=True)
        if self.research:
            await self.research.discover()
            tools.extend(self.research.tools.values())
        return tools

    async def call_tool(self, name, arguments):
        if self.research and name in tdx.ALLOWED:
            return await self.research.call(name, arguments)
        return await super().call_tool(name, arguments)


def create_app(settings):
    http = config.HTTP.model_validate(settings.get("http", {}))
    server = Server(
        "bestmcp",
        host=http.host,
        port=http.port,
        json_response=True,
        stateless_http=True,
        log_level="WARNING",
    )
    services = []
    for name, model in (
        ("trading", config.Trading),
        ("email", config.Email),
        ("tianqin", config.Tianqin),
        ("tdx", config.TDX),
        ("wechat", config.WeChat),
    ):
        section = settings.get(name)
        if not isinstance(section, dict) or section.get("enabled") is not True:
            continue
        try:
            options = model.model_validate(section)
        except ValidationError:
            logger.error("Invalid %s configuration, module disabled", name)
            continue
        if name == "tdx":
            server.research = tdx.Research(options)
            services.append(server.research)

            @server.tool()
            async def tdx_status() -> dict[str, Any]:
                """Report read-only research tool discovery status."""
                return {
                    "state": server.research.state,
                    "tools": list(server.research.tools),
                }
        elif name == "wechat":
            services.append(wechat.WeChat(options, server))
        elif name == "tianqin":
            services.append(tianqin.Worker(options, server))
        elif name == "email":
            email.register(server, options)
        else:
            trading.register(server, options)

    app = server.streamable_http_app()
    # FastMCP v1 runs its per-session callback once per client. Wrap the MCP
    # HTTP manager's lifespan so the SDK owner and poller span all sessions.
    manager = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            for service in services:
                try:
                    await stack.enter_async_context(service.lifespan())
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    RuntimeError,
                    TypeError,
                    AttributeError,
                ):
                    logger.error("%s startup failed", type(service).__name__)
            async with manager(app):
                yield

    app.router.lifespan_context = lifespan
    return app


def main():
    parser = argparse.ArgumentParser(prog="bestmcp")
    parser.add_argument("command", choices=["serve", "wechat-login"])
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    args = parser.parse_args()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        settings = config.load(args.config)
        if args.command == "wechat-login":
            asyncio.run(
                wechat.login(config.WeChat.model_validate(settings.get("wechat", {})))
            )
        else:
            http = config.HTTP.model_validate(settings.get("http", {}))
            uvicorn.run(
                create_app(settings), host=http.host, port=http.port, access_log=False
            )
    except (OSError, ValueError):
        parser.error("Check configuration, login details and file permissions")
    except RuntimeError as exc:
        parser.error(str(exc))
