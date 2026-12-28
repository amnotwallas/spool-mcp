"""Server configuration, read from SPOOL_* environment variables."""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

ENV_PREFIX = "SPOOL_"
# Read by the example clients, not by the server.
_CLIENT_VARIABLES = frozenset({"url", "token"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_loopback_url(url: str) -> bool:
    return urlsplit(url).hostname in LOOPBACK_HOSTS


def _is_secure_url(url: str) -> bool:
    scheme = urlsplit(url).scheme
    return scheme == "https" or (scheme == "http" and is_loopback_url(url))


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    db: Path = Path("data/spool.db")
    auth_mode: Literal["token", "oauth"] = "token"
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    public_url: str = ""
    allow_nonloopback_bind: bool = False
    log_level: Literal["debug", "info", "warning", "error"] = "info"

    oauth_issuer: str | None = None
    oauth_jwks_url: str | None = None
    oauth_audience: str | None = None
    oauth_algorithm: Literal["RS256", "RS384", "RS512", "PS256", "ES256", "ES384", "EdDSA"] = (
        "RS256"
    )

    lease_seconds: int = Field(default=300, ge=1)
    min_lease_seconds: int = Field(default=5, ge=1)
    max_lease_seconds: int = Field(default=3600, ge=1)
    default_max_attempts: int = Field(default=3, ge=1, le=10)
    max_delegation_depth: int = Field(default=3, ge=0, le=20)
    requests_per_minute: int = Field(default=120, ge=1)
    writes_per_minute: int = Field(default=60, ge=1)
    pair_hourly_limit: int = Field(default=100, ge=1)
    max_open_tasks_per_pair: int = Field(default=25, ge=1)
    max_thread_messages: int = Field(default=100, ge=1)
    duplicate_window_seconds: int = Field(default=60, ge=0)
    idempotency_retention_hours: int = Field(default=168, ge=1)
    audit_retention_days: int = Field(default=30, ge=1)
    # 0 keeps content until an administrator deletes it.
    message_retention_days: int = Field(default=0, ge=0)
    task_retention_days: int = Field(default=0, ge=0)
    max_request_bytes: int = Field(default=262_144, ge=16_384)

    @property
    def base_url(self) -> str:
        return (self.public_url or f"http://127.0.0.1:{self.port}").rstrip("/")

    @property
    def resource_url(self) -> str:
        return f"{self.base_url}/mcp"

    @property
    def audience(self) -> str:
        return self.oauth_audience or self.resource_url

    @model_validator(mode="after")
    def _refuse_unsafe_deployments(self) -> Self:
        parts = urlsplit(self.base_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("public_url must be an absolute http(s) URL")
        if parts.path not in {"", "/"} or parts.query or parts.fragment:
            raise ValueError("public_url must not contain a path, query or fragment")
        if self.auth_mode == "token":
            if not is_loopback_url(self.base_url):
                raise ValueError(
                    "token auth is for local development; a public URL requires auth_mode=oauth"
                )
            if self.host not in LOOPBACK_HOSTS and not self.allow_nonloopback_bind:
                raise ValueError(
                    "refusing to bind token auth to a non-loopback address; "
                    "set allow_nonloopback_bind only behind a loopback-only port mapping"
                )
        else:
            if not self.oauth_issuer or not self.oauth_jwks_url:
                raise ValueError("oauth mode requires oauth_issuer and oauth_jwks_url")
            for name, url in (
                ("public_url", self.base_url),
                ("oauth_issuer", self.oauth_issuer),
                ("oauth_jwks_url", self.oauth_jwks_url),
            ):
                if not _is_secure_url(url):
                    raise ValueError(f"{name} must use https")
        return self

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Self:
        source = os.environ if env is None else env
        values = {
            key.removeprefix(ENV_PREFIX).lower(): value
            for key, value in source.items()
            if key.startswith(ENV_PREFIX) and value != ""
        }
        for name in _CLIENT_VARIABLES:
            values.pop(name, None)
        return cls.model_validate(values)
