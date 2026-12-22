import asyncio
import base64
import re
from datetime import date
from email import policy
from email.parser import BytesParser
from typing import Annotated, Any

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientError
from pydantic import Field, PositiveInt

from .config import Email

Limit = Annotated[int, Field(ge=1, le=50)]
Offset = Annotated[int, Field(ge=0)]


def safe(value):
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("Invalid IMAP input")
    return value


def headers(mail):
    return {
        k.lower(): str(mail.get(k, ""))
        for k in (
            "From",
            "To",
            "Subject",
            "Date",
            "Message-ID",
            "References",
            "In-Reply-To",
        )
    }


def parse(raw):
    return BytesParser(policy=policy.default).parsebytes(raw)


def describe(part):
    return {"filename": part.get_filename(), "type": part.get_content_type()}


def content(client, uid, budget, index=None):
    size = client.fetch([uid], ["RFC822.SIZE"])[uid][b"RFC822.SIZE"]
    if size > budget:
        raise ValueError("Message exceeds the configured byte limit")
    mail = parse(client.fetch([uid], ["BODY.PEEK[]"])[uid][b"BODY[]"])
    parts = list(mail.iter_attachments())
    if index is not None:
        part = parts[index]
        data = part.get_payload(decode=True)
        if data is None:
            data = part.as_bytes()
        return describe(part) | {"base64": base64.b64encode(data).decode()}
    body = mail.get_body(preferencelist=("plain", "html"))
    return headers(mail) | {
        "uid": uid,
        "body": body.get_content() if body else None,
        "body_type": body.get_content_type() if body else None,
        "attachments": [describe(p) | {"index": i} for i, p in enumerate(parts)],
        "bytes": size,
    }


def register(app, config: Email):
    def execute(account, folder, query):
        if account not in config.accounts:
            raise ValueError("Unknown email account")
        cfg = config.accounts[account]
        try:
            with IMAPClient(
                cfg.host, port=cfg.port, ssl=True, timeout=config.timeout
            ) as client:
                client.login(cfg.username, cfg.password)
                if folder is None:
                    return {
                        "folders": [
                            name
                            for flags, _, name in client.list_folders()
                            if b"\\Noselect" not in flags
                        ]
                    }
                info = client.select_folder(safe(folder), readonly=True)
                return {
                    "account": account,
                    "folder": folder,
                    "uidvalidity": info.get(b"UIDVALIDITY"),
                    **query(client),
                }
        except (KeyError, IndexError):
            raise ValueError("Message or attachment unavailable") from None
        except (IMAPClientError, OSError, ValueError, LookupError, TypeError):
            raise RuntimeError(
                "IMAP query failed. Check credentials, folder and message size limit"
            ) from None

    @app.tool()
    async def email_accounts() -> dict[str, Any]:
        """List configured account aliases."""
        return {"accounts": list(config.accounts)}

    @app.tool()
    async def email_folders(account: str) -> dict[str, Any]:
        """List selectable IMAP folders."""
        return await asyncio.to_thread(execute, account, None, None)

    @app.tool()
    async def email_search(
        account: str,
        folder: str = "INBOX",
        sender: str = "",
        subject: str = "",
        keyword: str = "",
        since: date | None = None,
        before: date | None = None,
        offset: Offset = 0,
        limit: Limit = 20,
    ) -> dict[str, Any]:
        """List newest UIDs first. Optional AND filters, since inclusive and before exclusive."""
        criteria = []
        for key, value in (
            ("FROM", sender),
            ("SUBJECT", subject),
            ("TEXT", keyword),
            ("SINCE", since),
            ("BEFORE", before),
        ):
            if value:
                criteria.extend([key, safe(value) if isinstance(value, str) else value])

        def query(client):
            charset = "UTF-8" if any(not str(v).isascii() for v in criteria) else None
            ids = sorted(
                client.search(criteria or ["ALL"], charset=charset), reverse=True
            )
            page = ids[offset : offset + limit]
            data = client.fetch(page, ["BODY.PEEK[HEADER]"]) if page else {}
            return {
                "total": len(ids),
                "offset": offset,
                "items": [
                    headers(parse(data[i][b"BODY[HEADER]"])) | {"uid": i} for i in page
                ],
            }

        return await asyncio.to_thread(execute, account, folder, query)

    @app.tool()
    async def email_read(
        account: str,
        uid: PositiveInt,
        folder: str = "INBOX",
        attachment: Offset | None = None,
    ) -> dict[str, Any]:
        """Read untrusted MIME data. Set attachment to its zero-based index for base64 bytes."""
        return await asyncio.to_thread(
            execute,
            account,
            folder,
            lambda c: content(c, uid, config.max_message_bytes, attachment),
        )

    @app.tool()
    async def email_thread(
        account: str,
        uid: PositiveInt,
        folder: str = "INBOX",
        offset: Offset = 0,
        limit: Limit = 10,
    ) -> dict[str, Any]:
        """Read the same-folder thread by root Message-ID, References and In-Reply-To."""

        def query(client):
            mail = parse(
                client.fetch([uid], ["BODY.PEEK[HEADER]"])[uid][b"BODY[HEADER]"]
            )
            refs = re.findall(
                r"<[^<>\s]+>",
                " ".join(
                    str(mail.get(k, ""))
                    for k in ("References", "In-Reply-To", "Message-ID")
                ),
            )
            ids = {uid}
            if refs:
                root = safe(refs[0])
                ids.update(
                    client.search(
                        [
                            "OR",
                            "HEADER",
                            "Message-ID",
                            root,
                            "OR",
                            "HEADER",
                            "References",
                            root,
                            "HEADER",
                            "In-Reply-To",
                            root,
                        ]
                    )
                )
            budget = config.max_message_bytes
            result = []
            for i in sorted(ids)[offset : offset + limit]:
                item = content(client, i, budget)
                budget -= item["bytes"]
                result.append(item)
            return {"total": len(ids), "offset": offset, "messages": result}

        return await asyncio.to_thread(execute, account, folder, query)
