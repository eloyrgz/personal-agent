"""Single-owner OAuth provider for the Personal Agent MCP bridge."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

OAUTH_SCOPE = "personal-agent"
ACCESS_TOKEN_TTL = 3600
REFRESH_TOKEN_TTL = 30 * 24 * 60 * 60
AUTHORIZATION_CODE_TTL = 300
PENDING_AUTH_TTL = 600
MAX_LOGIN_ATTEMPTS = 5


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class PersonalAgentOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    def __init__(
        self,
        issuer_url: str,
        resource_url: str,
        database_path: str | Path,
        username: str,
        password: str,
        static_token: str = "",
    ):
        self.issuer_url = issuer_url.rstrip("/")
        self.resource_url = resource_url.rstrip("/")
        self.database_path = Path(database_path).expanduser()
        self.username = username
        self.password = password
        self.static_token = static_token
        self.database_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.database_path.parent, 0o700)
        self._initialize_database()

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.database_path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
        finally:
            connection.close()

    def _initialize_database(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS oauth_clients (
                    client_id TEXT PRIMARY KEY,
                    client_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pending_authorizations (
                    transaction_id TEXT PRIMARY KEY,
                    authorization_json TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS oauth_codes (
                    code_hash TEXT PRIMARY KEY,
                    code_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_access_tokens (
                    token_hash TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    resource TEXT,
                    subject TEXT
                );
                CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
                    token_hash TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    resource TEXT,
                    subject TEXT
                );
                """
            )
        if self.database_path.exists():
            os.chmod(self.database_path, 0o600)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT client_json FROM oauth_clients WHERE client_id = ?",
                (client_id,),
            ).fetchone()
        if not row:
            return None
        return OAuthClientInformationFull.model_validate_json(row["client_json"])

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.client_id:
            raise ValueError("Registered OAuth clients must have a client_id")
        with self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO oauth_clients (client_id, client_json) VALUES (?, ?)",
                (client_info.client_id, client_info.model_dump_json()),
            )
            connection.commit()

    async def authorize(
        self,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
    ) -> str:
        if not client.client_id:
            raise ValueError("OAuth client is missing client_id")
        redirect_uri = client.validate_redirect_uri(params.redirect_uri)
        if params.resource is not None and params.resource != self.resource_url:
            raise AuthorizeError("invalid_request", "Resource does not match this MCP server")
        requested_scopes = params.scopes or [OAUTH_SCOPE]
        if requested_scopes != [OAUTH_SCOPE] and set(requested_scopes) != {OAUTH_SCOPE}:
            raise ValueError("Unsupported OAuth scope")

        transaction_id = secrets.token_urlsafe(32)
        authorization = {
            "client_id": client.client_id,
            "state": params.state,
            "scopes": [OAUTH_SCOPE],
            "code_challenge": params.code_challenge,
            "redirect_uri": str(redirect_uri),
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "resource": self.resource_url,
        }
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO pending_authorizations (transaction_id, authorization_json, expires_at) VALUES (?, ?, ?)",
                (
                    transaction_id,
                    json.dumps(authorization),
                    time.time() + PENDING_AUTH_TTL,
                ),
            )
            connection.commit()
        return f"{self.issuer_url}/oauth/consent?{urlencode({'tx': transaction_id})}"

    def pending_authorization_exists(self, transaction_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT expires_at, attempts FROM pending_authorizations WHERE transaction_id = ?",
                (transaction_id,),
            ).fetchone()
        return bool(
            row
            and row["expires_at"] > time.time()
            and row["attempts"] < MAX_LOGIN_ATTEMPTS
        )

    def complete_authorization(
        self,
        transaction_id: str,
        username: str,
        password: str,
    ) -> str | None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT authorization_json, expires_at, attempts FROM pending_authorizations WHERE transaction_id = ?",
                (transaction_id,),
            ).fetchone()
            if (
                not row
                or row["expires_at"] <= time.time()
                or row["attempts"] >= MAX_LOGIN_ATTEMPTS
            ):
                connection.execute(
                    "DELETE FROM pending_authorizations WHERE transaction_id = ?",
                    (transaction_id,),
                )
                connection.commit()
                return None

            username_ok = hmac.compare_digest(username, self.username)
            password_ok = bool(self.password) and hmac.compare_digest(password, self.password)
            if not (username_ok and password_ok):
                connection.execute(
                    "UPDATE pending_authorizations SET attempts = attempts + 1 WHERE transaction_id = ?",
                    (transaction_id,),
                )
                connection.commit()
                return None

            authorization = json.loads(row["authorization_json"])
            if authorization["resource"] != self.resource_url:
                connection.execute(
                    "DELETE FROM pending_authorizations WHERE transaction_id = ?",
                    (transaction_id,),
                )
                connection.commit()
                return None
            code_value = secrets.token_urlsafe(32)
            code = AuthorizationCode(
                code=code_value,
                scopes=authorization["scopes"],
                expires_at=time.time() + AUTHORIZATION_CODE_TTL,
                client_id=authorization["client_id"],
                code_challenge=authorization["code_challenge"],
                redirect_uri=authorization["redirect_uri"],
                redirect_uri_provided_explicitly=authorization[
                    "redirect_uri_provided_explicitly"
                ],
                resource=authorization["resource"],
                subject=self.username,
            )
            code_json = code.model_dump(mode="json", exclude={"code"})
            connection.execute(
                "INSERT INTO oauth_codes (code_hash, code_json, expires_at) VALUES (?, ?, ?)",
                (_token_hash(code_value), json.dumps(code_json), code.expires_at),
            )
            connection.execute(
                "DELETE FROM pending_authorizations WHERE transaction_id = ?",
                (transaction_id,),
            )
            connection.commit()

        redirect = urlsplit(authorization["redirect_uri"])
        query = dict(parse_qsl(redirect.query, keep_blank_values=True))
        query["code"] = code_value
        if authorization["state"] is not None:
            query["state"] = authorization["state"]
        return urlunsplit(
            (redirect.scheme, redirect.netloc, redirect.path, urlencode(query), redirect.fragment)
        )

    async def load_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: str,
    ) -> AuthorizationCode | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT code_json, expires_at FROM oauth_codes WHERE code_hash = ?",
                (_token_hash(authorization_code),),
            ).fetchone()
        if not row or row["expires_at"] <= time.time():
            return None
        code_data = json.loads(row["code_json"])
        if (
            code_data["client_id"] != client.client_id
            or code_data.get("resource") != self.resource_url
        ):
            return None
        return AuthorizationCode(code=authorization_code, **code_data)

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        if authorization_code.resource != self.resource_url:
            raise TokenError("invalid_grant", "Authorization code resource no longer matches this MCP server")
        code_hash = _token_hash(authorization_code.code)
        failure: str | None = None
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT code_json, expires_at FROM oauth_codes WHERE code_hash = ?",
                (code_hash,),
            ).fetchone()
            if not row or row["expires_at"] <= time.time():
                connection.execute(
                    "DELETE FROM oauth_codes WHERE code_hash = ?", (code_hash,)
                )
                connection.commit()
                failure = "Authorization code is invalid or expired"
            else:
                code_data = json.loads(row["code_json"])
                if (
                    code_data["client_id"] != client.client_id
                    or code_data.get("resource") != self.resource_url
                ):
                    connection.rollback()
                    failure = "Authorization code client or resource does not match"
                else:
                    connection.execute(
                        "DELETE FROM oauth_codes WHERE code_hash = ?", (code_hash,)
                    )
                    connection.commit()
        if failure:
            raise TokenError("invalid_grant", failure)
        return self._issue_tokens(
            client_id=client.client_id or "",
            scopes=authorization_code.scopes,
            resource=authorization_code.resource or self.resource_url,
            subject=authorization_code.subject or self.username,
        )

    async def load_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: str,
    ) -> RefreshToken | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM oauth_refresh_tokens WHERE token_hash = ?",
                (_token_hash(refresh_token),),
            ).fetchone()
        if (
            not row
            or row["expires_at"] <= int(time.time())
            or row["client_id"] != client.client_id
            or row["resource"] != self.resource_url
        ):
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes_json"]),
            expires_at=row["expires_at"],
            resource=row["resource"],
            subject=row["subject"],
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        if refresh_token.resource != self.resource_url:
            raise TokenError("invalid_grant", "Refresh token resource no longer matches this MCP server")
        token_hash = _token_hash(refresh_token.token)
        failure: str | None = None
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT client_id, expires_at, resource FROM oauth_refresh_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if (
                not row
                or row["client_id"] != client.client_id
                or row["expires_at"] <= int(time.time())
                or row["resource"] != self.resource_url
            ):
                connection.rollback()
                failure = "Refresh token is invalid or expired"
            else:
                connection.execute(
                    "DELETE FROM oauth_refresh_tokens WHERE token_hash = ?", (token_hash,)
                )
                connection.commit()
        if failure:
            raise TokenError("invalid_grant", failure)
        return self._issue_tokens(
            client_id=client.client_id or "",
            scopes=scopes,
            resource=refresh_token.resource or self.resource_url,
            subject=refresh_token.subject or self.username,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        token_hash = _token_hash(token)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM oauth_access_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if row and row["expires_at"] <= int(time.time()):
                connection.execute(
                    "DELETE FROM oauth_access_tokens WHERE token_hash = ?",
                    (token_hash,),
                )
                connection.commit()
                return None
        if not row:
            if self.static_token and hmac.compare_digest(token, self.static_token):
                return AccessToken(
                    token=token,
                    client_id="local-stack-check",
                    scopes=[OAUTH_SCOPE],
                    resource=self.resource_url,
                    subject="local-owner",
                )
            return None
        if row["resource"] != self.resource_url:
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes_json"]),
            expires_at=row["expires_at"],
            resource=row["resource"],
            subject=row["subject"],
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        token_hash = _token_hash(token.token)
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM oauth_access_tokens WHERE token_hash = ?", (token_hash,)
            )
            connection.execute(
                "DELETE FROM oauth_refresh_tokens WHERE token_hash = ?", (token_hash,)
            )
            connection.commit()

    def _issue_tokens(
        self,
        client_id: str,
        scopes: list[str],
        resource: str,
        subject: str,
    ) -> OAuthToken:
        access_value = secrets.token_urlsafe(48)
        refresh_value = secrets.token_urlsafe(48)
        now = int(time.time())
        access_expiry = now + ACCESS_TOKEN_TTL
        refresh_expiry = now + REFRESH_TOKEN_TTL
        scopes_json = json.dumps(scopes)
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO oauth_access_tokens VALUES (?, ?, ?, ?, ?, ?)",
                (
                    _token_hash(access_value), client_id, scopes_json,
                    access_expiry, resource, subject,
                ),
            )
            connection.execute(
                "INSERT INTO oauth_refresh_tokens VALUES (?, ?, ?, ?, ?, ?)",
                (
                    _token_hash(refresh_value), client_id, scopes_json,
                    refresh_expiry, resource, subject,
                ),
            )
            connection.commit()
        return OAuthToken(
            access_token=access_value,
            expires_in=ACCESS_TOKEN_TTL,
            scope=" ".join(scopes),
            refresh_token=refresh_value,
        )