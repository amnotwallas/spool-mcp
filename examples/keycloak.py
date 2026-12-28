"""Set up a local Keycloak realm for Spool, with one test user per agent.

For development and testing only. Keycloak must run on this machine, and the realm holds
synthetic identities with random passwords.

    KEYCLOAK_ADMIN_PASSWORD=... python examples/keycloak.py --resource http://127.0.0.1:8000/mcp

It writes the users' passwords and subjects to data/keycloak-users.json, which Git ignores.
"""

import argparse
import base64
import hashlib
import html
import json
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2

SCOPES = ("agents:read", "messages:read", "messages:write", "tasks:read", "tasks:write")
CLIENT_ID = "spool-agents"
REDIRECT_URI = "http://127.0.0.1:8765/callback"
_AUDIENCE_SCOPE = "spool-audience"


@dataclass(frozen=True)
class User:
    username: str
    password: str
    subject: str


class Admin:
    """The few Keycloak Admin REST calls needed to build a realm."""

    def __init__(self, url: str, password: str, username: str = "admin") -> None:
        if urlsplit(url).hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("this script only configures a Keycloak on this machine")
        self.url = url.rstrip("/")
        self._credentials = {
            "grant_type": "password",
            "client_id": "admin-cli",
            "username": username,
            "password": password,
        }

    def _request(self, method: str, path: str, **options: Any) -> httpx2.Response:
        with httpx2.Client(timeout=30) as http:
            login = http.post(
                f"{self.url}/realms/master/protocol/openid-connect/token", data=self._credentials
            )
            login.raise_for_status()
            headers = {"authorization": f"Bearer {login.json()['access_token']}"}
            response = http.request(
                method, f"{self.url}/admin/realms{path}", headers=headers, **options
            )
        response.raise_for_status()
        return response

    def create_realm(self, realm: str, resource: str) -> None:
        """A realm whose tokens can carry Spool's scopes and name `resource` as audience."""
        self._request("POST", "", json={"realm": realm, "enabled": True})
        for scope in SCOPES:
            self._add_scope(realm, scope, shown_in_token=True, mappers=[])
        audience = {
            "name": "spool-resource",
            "protocol": "openid-connect",
            "protocolMapper": "oidc-audience-mapper",
            "config": {"included.custom.audience": resource, "access.token.claim": "true"},
        }
        self._add_scope(realm, _AUDIENCE_SCOPE, shown_in_token=False, mappers=[audience])

    def _add_scope(
        self, realm: str, name: str, *, shown_in_token: bool, mappers: list[dict[str, Any]]
    ) -> None:
        self._request(
            "POST",
            f"/{realm}/client-scopes",
            json={
                "name": name,
                "protocol": "openid-connect",
                "attributes": {"include.in.token.scope": str(shown_in_token).lower()},
                "protocolMappers": mappers,
            },
        )

    def add_client(
        self,
        realm: str,
        client_id: str = CLIENT_ID,
        *,
        redirect_uri: str = REDIRECT_URI,
        audience: bool = True,
        token_seconds: int | None = None,
    ) -> None:
        """A public client that may only use the authorization code flow with PKCE S256."""
        attributes = {"pkce.code.challenge.method": "S256"}
        if token_seconds is not None:
            attributes["access.token.lifespan"] = str(token_seconds)
        self._request(
            "POST",
            f"/{realm}/clients",
            json={
                "clientId": client_id,
                "publicClient": True,
                "standardFlowEnabled": True,
                "directAccessGrantsEnabled": False,
                "redirectUris": [redirect_uri],
                "attributes": attributes,
                "defaultClientScopes": ["basic", *([_AUDIENCE_SCOPE] if audience else [])],
                "optionalClientScopes": list(SCOPES),
            },
        )

    def add_user(self, realm: str, username: str) -> User:
        password = secrets.token_urlsafe(18)
        created = self._request(
            "POST",
            f"/{realm}/users",
            json={
                "username": username,
                "enabled": True,
                # Keycloak asks for these on first login unless they are set.
                "firstName": username,
                "lastName": "Synthetic",
                "email": f"{username}@example.invalid",
                "emailVerified": True,
                "credentials": [{"type": "password", "value": password, "temporary": False}],
            },
        )
        return User(username, password, created.headers["location"].rsplit("/", 1)[1])

    def delete_realm(self, realm: str) -> None:
        self._request("DELETE", f"/{realm}")


def issuer_url(keycloak_url: str, realm: str) -> str:
    return f"{keycloak_url.rstrip('/')}/realms/{realm}"


def sign_in(
    issuer: str,
    user: User,
    *,
    resource: str,
    client_id: str = CLIENT_ID,
    scopes: tuple[str, ...] = SCOPES,
    redirect_uri: str = REDIRECT_URI,
) -> str:
    """Run the authorization code flow with PKCE, filling in Keycloak's login form as the
    user would in a browser, and return the access token."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    state = secrets.token_urlsafe(16)
    with httpx2.Client(timeout=30) as http:
        metadata = http.get(f"{issuer}/.well-known/openid-configuration").json()
        page = http.get(
            metadata["authorization_endpoint"],
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": " ".join(scopes),
                "state": state,
                "code_challenge": challenge.rstrip(b"=").decode(),
                "code_challenge_method": "S256",
                "resource": resource,
            },
        )
        page.raise_for_status()
        form = re.search(r'<form[^>]*\saction="([^"]+)"', page.text)
        if form is None:
            raise RuntimeError("Keycloak did not show a login form")
        # Keycloak marks its cookies Secure even over loopback HTTP, so send them by hand.
        cookies = "; ".join(f"{name}={value}" for name, value in page.cookies.items())
        answer = http.post(
            html.unescape(form.group(1)),
            data={"username": user.username, "password": user.password},
            headers={"cookie": cookies},
        )
        if answer.status_code != 302:
            raise RuntimeError(f"sign-in failed with status {answer.status_code}")
        callback = parse_qs(urlsplit(answer.headers["location"]).query)
        if callback.get("state") != [state]:
            raise RuntimeError("the callback does not belong to this sign-in")
        tokens = http.post(
            metadata["token_endpoint"],
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": callback["code"][0],
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
                "resource": resource,
            },
        )
        tokens.raise_for_status()
    access_token: str = tokens.json()["access_token"]
    return access_token


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--keycloak", default="http://127.0.0.1:8180")
    parser.add_argument("--realm", default="spool")
    parser.add_argument("--resource", required=True, help="Spool's MCP URL, the token audience")
    parser.add_argument("--redirect-uri", default=REDIRECT_URI, help="of the MCP client")
    parser.add_argument("--agent", action="append", help="repeatable; default: byte and bit")
    parser.add_argument("--output", type=Path, default=Path("data/keycloak-users.json"))
    args = parser.parse_args()
    password = os.environ.get("KEYCLOAK_ADMIN_PASSWORD")
    if not password:
        raise SystemExit("set KEYCLOAK_ADMIN_PASSWORD to the local Keycloak admin password")

    admin = Admin(args.keycloak, password)
    admin.create_realm(args.realm, args.resource)
    admin.add_client(args.realm, redirect_uri=args.redirect_uri)
    users = {
        name: admin.add_user(args.realm, f"{name}-test") for name in args.agent or ("byte", "bit")
    }

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.touch(mode=0o600)
    args.output.chmod(0o600)
    args.output.write_text(json.dumps({n: u.__dict__ for n, u in users.items()}, indent=2))
    issuer = issuer_url(args.keycloak, args.realm)
    print(f"SPOOL_OAUTH_ISSUER={issuer}")
    print(f"SPOOL_OAUTH_JWKS_URL={issuer}/protocol/openid-connect/certs")
    print(f"client_id: {CLIENT_ID}")
    for name, user in users.items():
        print(f"spool oauth bind {name} --subject {user.subject} --client-id {CLIENT_ID}")
    print(f"sign-in details: {args.output}")


if __name__ == "__main__":
    main()
