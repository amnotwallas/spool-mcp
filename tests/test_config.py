import pytest
from pydantic import ValidationError

from spool_mcp.config import Settings

OAUTH = {
    "auth_mode": "oauth",
    "public_url": "https://spool.example.com",
    "oauth_issuer": "https://id.example.com/",
    "oauth_jwks_url": "https://id.example.com/jwks",
}


@pytest.mark.parametrize(
    "settings",
    [
        {"public_url": "https://spool.example.com"},
        {"host": "0.0.0.0"},
        {**OAUTH, "public_url": "http://spool.example.com"},
        {**OAUTH, "oauth_jwks_url": "http://id.example.com/jwks"},
        {"auth_mode": "oauth"},
        {"public_url": "http://127.0.0.1:8000/mcp"},
    ],
)
def test_unsafe_deployments_are_refused(settings: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        Settings.model_validate(settings)


def test_environment_is_read_and_typos_are_rejected() -> None:
    settings = Settings.from_env({f"SPOOL_{k.upper()}": v for k, v in OAUTH.items()})
    assert settings.resource_url == settings.audience == "https://spool.example.com/mcp"
    Settings.from_env({"SPOOL_TOKEN": "used by clients", "SPOOL_URL": "also"})
    with pytest.raises(ValidationError):
        Settings.from_env({"SPOOL_AUTHMODE": "oauth"})
