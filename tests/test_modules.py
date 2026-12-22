import asyncio
import base64
import json
import threading
from datetime import date
from email.message import EmailMessage

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from bestmcp import config, email, tianqin, wechat
from bestmcp.pricing import metrics


def test_sdk_owner_recovery_and_permissions(monkeypatch):
    events = []

    class SDK:
        def __init__(self, cfg):
            self.owner = threading.get_ident()
            events.append("open")

        def close(self):
            assert threading.get_ident() == self.owner
            events.append("close")

        def wait_update(self, deadline):
            pass

        def get_quote(self, symbol):
            assert threading.get_ident() == self.owner
            events.append(symbol)
            if symbol == "DCE.m1":
                raise ConnectionError("private")
            if symbol == "DCE.m2":
                raise PermissionError("private")
            return {"datetime": "2026-10-10 13:00:00", "last_price": float("nan")}

    monkeypatch.setattr(tianqin, "connect", SDK)

    async def run():
        app = FastMCP()
        worker = tianqin.Worker(config.Tianqin(username="test", password="test"), app)
        async with worker.lifespan():

            async def quote(s):
                return await app.call_tool("tianqin_quotes", {"symbols": [s]})

            with pytest.raises(Exception, match="connection") as error:
                await quote("DCE.m1")
            assert "private" not in str(error.value)
            first, second = await asyncio.gather(quote("DCE.m3"), quote("DCE.m3"))
            assert first[1]["data"] == second[1]["data"]
            assert first[1]["data"][0]["last_price"] is None
            with pytest.raises(Exception, match="permission denied"):
                await quote("DCE.m2")
            await quote("DCE.m4")
        assert worker.state == "stopped"

    asyncio.run(run())
    assert events == [
        "open",
        "DCE.m1",
        "close",
        "open",
        "DCE.m3",
        "DCE.m2",
        "close",
        "open",
        "DCE.m4",
        "close",
    ]


def test_black76():
    option = {
        "option_class": "CALL",
        "strike_price": 100,
        "exercise_type": "E",
        "expire_datetime": 365 * 86400,
        "last_price": 7.96556746,
    }
    value = metrics(
        option, {"last_price": 100, "ins_class": "FUTURE"}, 0, 0, "auto", "last"
    )
    assert value["iv"] == pytest.approx(0.2)
    assert value["delta"] == pytest.approx(0.53983, abs=0.00001)
    assert value["gamma"] > 0 and value["theta_per_day"] < 0
    # At zero rates early exercise adds no value to a futures option.
    american = metrics(
        option | {"exercise_type": "A"},
        {"last_price": 100, "ins_class": "FUTURE"},
        0,
        0,
        "auto",
        "last",
    )
    assert american["iv"] == pytest.approx(0.2, abs=0.001)
    assert american["gamma"] == pytest.approx(value["gamma"], rel=0.02)


def test_read_only_mail(monkeypatch):
    mail = EmailMessage()
    mail["Subject"] = "结算单"
    mail["Message-ID"] = "<test@example.org>"
    mail.set_content("untrusted text")
    mail.add_attachment(
        b"mock", maintype="application", subtype="pdf", filename="account.pdf"
    )
    raw = mail.as_bytes()
    closed = []

    class IMAP:
        def __init__(self, host, port, ssl, timeout):
            assert ssl

        def __enter__(self):
            return self

        def __exit__(self, *args):
            closed.append(True)

        def login(self, *args):
            pass

        def select_folder(self, name, readonly):
            assert name == "INBOX" and readonly
            return {b"UIDVALIDITY": 45}

        def search(self, criteria, charset=None):
            if criteria[0] == "OR":
                assert "<test@example.org>" in criteria
                return [1, 2]
            assert charset == "UTF-8"
            assert criteria == [
                "FROM",
                "broker",
                "SUBJECT",
                "结算",
                "TEXT",
                "cash",
                "SINCE",
                date(2026, 1, 1),
                "BEFORE",
                date(2026, 2, 1),
            ]
            return [1]

        def fetch(self, ids, data):
            key = {
                "BODY.PEEK[]": b"BODY[]",
                "BODY.PEEK[HEADER]": b"BODY[HEADER]",
                "RFC822.SIZE": b"RFC822.SIZE",
            }[data[0]]
            return {i: {key: len(raw) if key == b"RFC822.SIZE" else raw} for i in ids}

    monkeypatch.setattr(email, "IMAPClient", IMAP)

    async def run():
        app = FastMCP()
        email.register(
            app,
            config.Email(
                accounts={
                    "test": {"host": "mock", "username": "test", "password": "mock"}
                }
            ),
        )

        async def call(name, **kwargs):
            return (await app.call_tool(name, dict(account="test", **kwargs)))[1]

        result = await call(
            "email_search",
            sender="broker",
            subject="结算",
            keyword="cash",
            since="2026-01-01",
            before="2026-02-01",
        )
        assert result["items"][0]["subject"] == "结算单"
        assert "untrusted" in (await call("email_read", uid=1))["body"]
        assert (
            base64.b64decode((await call("email_read", uid=1, attachment=0))["base64"])
            == b"mock"
        )
        assert len((await call("email_thread", uid=1))["messages"]) == 2

    asyncio.run(run())
    assert len(closed) == 4


def test_wechat_pin_binding_poll_and_send(tmp_path, monkeypatch):
    cfg = config.WeChat(state_dir=tmp_path)
    responses = iter([{"ret": 0}, {"ret": -2}, None])
    calls = []

    def mock(req):
        path = req.url.path.split("/")[-1]
        if path == "get_bot_qrcode":
            return httpx.Response(
                200, json={"qrcode": "qr", "qrcode_img_content": "mock"}
            )
        if path == "get_qrcode_status":
            if req.url.params.get("verify_code") != "1234":
                return httpx.Response(200, json={"status": "need_verifycode"})
            return httpx.Response(
                200,
                json={
                    "status": "confirmed",
                    "bot_token": "secret",
                    "ilink_user_id": "me",
                    "ilink_bot_id": "bot",
                },
            )
        assert req.headers["Authorization"] == "Bearer secret"
        if path == "getupdates":
            return httpx.Response(
                200,
                json={
                    "get_updates_buf": "cursor",
                    "msgs": [
                        {
                            "message_type": 1,
                            "from_user_id": user,
                            "context_token": user + "-token",
                        }
                        for user in ["me", "other"]
                    ],
                },
            )
        assert path == "sendmessage"
        msg = json.loads(req.content)["msg"]
        assert msg["to_user_id"] == "me" and msg["context_token"] == "me-token"
        calls.append(msg["client_id"])
        data = next(responses)
        if data is None:
            raise httpx.ReadTimeout("ambiguous")
        return httpx.Response(200, json=data)

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda: original(transport=httpx.MockTransport(mock))
    )
    monkeypatch.setattr(wechat.getpass, "getpass", lambda prompt: "1234")

    async def run():
        await wechat.login(cfg)
        service = wechat.WeChat(cfg, FastMCP())
        async with service.lifespan():
            await asyncio.sleep(0)
            assert service.state["cursor"] == "cursor"
            for status in ["success", "failed", "unknown"]:
                result = await service.wechat_send_message("notice")
                assert result["status"] == status
            assert "secret" not in str(await service.wechat_get_status())
        assert wechat.load(service.path)["last_send"]["status"] == "unknown"
        async with wechat.WeChat(cfg, FastMCP()).lifespan():
            await asyncio.sleep(0)
        assert len(calls) == 3

    asyncio.run(run())
