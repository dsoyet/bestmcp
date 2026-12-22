import tomllib
from pathlib import Path

from pydantic import BaseModel, Field, PositiveFloat, PositiveInt


class HTTP(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(8000, ge=1, le=65535)


class Trading(BaseModel):
    timeout: PositiveFloat = 10
    servers: dict[str, str] = Field(min_length=1)


class Tianqin(BaseModel):
    username: str
    password: str
    timeout: PositiveFloat = 20
    max_subscriptions: PositiveInt = 96
    idle_seconds: PositiveFloat = 600
    max_pending: PositiveInt = 8


class TDX(BaseModel):
    url: str
    token: str
    timeout: PositiveFloat = 45


class Account(BaseModel):
    host: str
    port: int = 993
    username: str
    password: str


class Email(BaseModel):
    accounts: dict[str, Account] = Field(min_length=1)
    timeout: PositiveFloat = 15
    max_message_bytes: PositiveInt = 10485760


class WeChat(BaseModel):
    state_dir: Path
    timeout: PositiveFloat = 15
    poll_timeout: PositiveFloat = 37


def load(path: Path):
    with path.open("rb") as stream:
        return tomllib.load(stream)
