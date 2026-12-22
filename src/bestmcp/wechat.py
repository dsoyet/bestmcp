import asyncio
import base64
import getpass
import json
import os
import re
import secrets
import tempfile
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import qrcode
from mcp.types import ToolAnnotations

from . import config

ORIGIN = "https://ilinkai.weixin.qq.com"
BASE = {"channel_version": "3.0.0-beta-1", "bot_agent": "bestmcp/0.1.0"}


def origin(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not parsed.hostname.endswith(".weixin.qq.com")
        or parsed.port not in (443, None)
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Invalid iLink server")
    return "https://" + parsed.hostname


def load(path):
    if not path.exists():
        return {}
    state = json.loads(path.read_bytes())
    if not all(
        isinstance(state.get(k), str) and state[k] for k in ("owner", "bot", "token")
    ):
        raise ValueError("Invalid binding")
    origin(state["origin"])
    return state


def save(path: Path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(json.dumps(data).encode())
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)


class Rejected(Exception):
    pass


class Expired(Rejected):
    pass


async def request(
    http, endpoint, timeout, *, state=None, body=None, params=None, host=ORIGIN
):
    headers = {"iLink-App-Id": "bot", "iLink-App-ClientVersion": str(3 << 16)}
    if state:
        host = state["origin"]
        headers["Authorization"] = "Bearer " + state["token"]
        body = {**body, "base_info": BASE}
    if body is not None:
        headers["AuthorizationType"] = "ilink_bot_token"
        headers["X-WECHAT-UIN"] = base64.b64encode(
            str(secrets.randbits(32)).encode()
        ).decode()
    response = await http.request(
        "GET" if body is None else "POST",
        f"{origin(host)}/ilink/bot/{endpoint}",
        params=params,
        headers=headers,
        json=body,
        timeout=timeout,
        follow_redirects=False,
    )
    if response.status_code in (401, 403):
        raise Expired
    if response.status_code in (400, 404, 429):
        raise Rejected
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise TypeError("Invalid iLink response")
    codes = [data.get("ret"), data.get("errcode")]
    if -14 in codes:
        raise Expired
    if any(code not in (None, 0) for code in codes):
        raise Rejected
    return data


async def login(cfg: config.WeChat):
    path = cfg.state_dir / "session.json"
    prior = load(path)
    body = {
        "local_token_list": [prior["token"]] if prior else [],
        "bot_spam_business_data": base64.b64encode(b'{"verify_pin":1}').decode(),
    }
    async with httpx.AsyncClient() as http:
        try:
            async with asyncio.timeout(480):
                qr = await request(
                    http,
                    "get_bot_qrcode",
                    cfg.timeout,
                    body=body,
                    params={"bot_type": "3"},
                )
                code = qrcode.QRCode(border=2)
                code.add_data(qr["qrcode_img_content"])
                code.print_ascii(invert=True)
                params = {"qrcode": qr["qrcode"]}
                host = ORIGIN
                while True:
                    try:
                        data = await request(
                            http,
                            "get_qrcode_status",
                            cfg.poll_timeout,
                            host=host,
                            params=params,
                        )
                    except httpx.ReadTimeout:
                        continue
                    status = data["status"]
                    if status == "confirmed":
                        binding = {
                            "token": data["bot_token"],
                            "owner": data["ilink_user_id"],
                            "bot": data["ilink_bot_id"],
                            "origin": origin(data.get("baseurl") or ORIGIN),
                        }
                        if not all(isinstance(v, str) and v for v in binding.values()):
                            raise Rejected
                        save(path, binding)
                        print(
                            "WeChat bound. Start bestmcp and send the bot a message to establish context."
                        )
                        return
                    if status == "scaned_but_redirect":
                        host = origin("https://" + data["redirect_host"])
                    elif "need_verifycode" in status:
                        pin = getpass.getpass("WeChat PIN: ")
                        if not re.fullmatch("[0-9]{4,8}", pin):
                            raise Rejected
                        params["verify_code"] = pin
                    elif status == "scaned":
                        params.pop("verify_code", None)
                    elif status in (
                        "expired",
                        "verify_code_blocked",
                        "binded_redirect",
                    ):
                        raise Rejected
                    await asyncio.sleep(0.5)
        except (Rejected, httpx.HTTPError, KeyError, TypeError, TimeoutError):
            raise RuntimeError(
                "WeChat login failed or expired. Run wechat-login again."
            ) from None


class WeChat:
    def __init__(self, cfg, app):
        self.cfg = cfg
        self.path = cfg.state_dir / "session.json"
        self.state = {}
        self.polling = "unavailable"
        self.lock = asyncio.Lock()
        app.tool()(self.wechat_get_status)
        app.tool(
            annotations=ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=True,
            )
        )(self.wechat_send_message)

    @asynccontextmanager
    async def lifespan(self):
        self.state = load(self.path)
        if not self.state or self.state.get("expired"):
            self.polling = "login required"
            yield
            return
        async with httpx.AsyncClient() as self.http:
            task = asyncio.create_task(self.poll())
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    def expire(self):
        self.polling = "login required"
        self.state["expired"] = True
        save(self.path, self.state)

    async def poll(self):
        while not self.state.get("expired"):
            try:
                data = await request(
                    self.http,
                    "getupdates",
                    self.cfg.poll_timeout,
                    state=self.state,
                    body={"get_updates_buf": self.state.get("cursor", "")},
                )
                changes = {}
                for msg in data.get("msgs", []):
                    token = msg.get("context_token")
                    if (
                        msg.get("message_type") == 1
                        and msg.get("from_user_id") == self.state["owner"]
                        and isinstance(token, str)
                        and token
                    ):
                        changes["context"] = token
                cursor = data.get("get_updates_buf")
                if isinstance(cursor, str):
                    changes["cursor"] = cursor
                if any(self.state.get(k) != v for k, v in changes.items()):
                    save(self.path, self.state | changes)
                    self.state.update(changes)
                self.polling = "active"
                await asyncio.sleep(0.2)
            except Expired:
                self.expire()
            except (
                Rejected,
                httpx.HTTPError,
                ValueError,
                TypeError,
                AttributeError,
                OSError,
            ):
                self.polling = "retrying"
                await asyncio.sleep(3)

    async def wechat_get_status(self) -> dict[str, Any]:
        """Report login, polling and last notification outcome without credentials."""
        return {
            "bound": bool(self.state) and not self.state.get("expired", False),
            "polling": self.polling,
            "has_context": bool(self.state.get("context")),
            "last_send": self.state.get("last_send"),
        }

    async def wechat_send_message(self, text: str) -> dict[str, Any]:
        """Send text once to the bound owner. An unknown outcome must not be retried automatically."""
        async with self.lock:
            if not text.strip() or not self.state or self.state.get("expired"):
                return {"status": "failed", "reason": "Text and active login required"}
            record = {
                "id": secrets.token_hex(16),
                "time": time.time(),
                "status": "unknown",
            }
            message = {
                "message_type": 2,
                "message_state": 2,
                "from_user_id": "",
                "to_user_id": self.state["owner"],
                "client_id": record["id"],
                "item_list": [{"type": 1, "text_item": {"text": text}}],
            }
            if self.state.get("context"):
                message["context_token"] = self.state["context"]
            # Persist uncertainty before transmission. Never replay on restart.
            try:
                save(self.path, self.state | {"last_send": record})
            except OSError:
                return {"status": "failed", "reason": "State directory unavailable"}
            self.state["last_send"] = record
            try:
                reply = await request(
                    self.http,
                    "sendmessage",
                    self.cfg.timeout,
                    state=self.state,
                    body={"msg": message},
                )
                if reply.get("ret") == 0 or reply.get("errcode") == 0:
                    record["status"] = "success"
            except Expired:
                self.state["expired"] = True
                self.polling = "login required"
                record["status"] = "failed"
            except (
                Rejected,
                httpx.ConnectError,
                httpx.ConnectTimeout,
                httpx.PoolTimeout,
            ):
                record["status"] = "failed"
            except (httpx.HTTPError, ValueError, TypeError):
                pass
            try:
                save(self.path, self.state)
            except OSError:
                record["warning"] = "Outcome not persisted"
            return record
