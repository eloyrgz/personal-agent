import asyncio
import base64
import hashlib
import importlib
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import httpx
os.environ.setdefault("MCP_ENABLE_EMBEDDING_TOOLS", "false")
mcp_bridge = importlib.import_module("mcp_bridge")
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationParams,
    OAuthClientInformationFull,
    TokenError,
)
from pydantic import AnyUrl

from mcp_oauth import OAUTH_SCOPE, PersonalAgentOAuthProvider


class OAuthProviderTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "oauth.sqlite3"
        self.provider = PersonalAgentOAuthProvider(
            issuer_url="https://mcp.example.test",
            resource_url="https://mcp.example.test/mcp",
            database_path=self.database_path,
            username="owner",
            password="owner-password",
            static_token="local-static-token",
        )
        self.client = OAuthClientInformationFull(
            client_id="chatgpt-test-client",
            redirect_uris=[AnyUrl("https://client.example.test/callback")],
            token_endpoint_auth_method="none",
        )
        asyncio.run(self.provider.register_client(self.client))

    def tearDown(self):
        self.temp_dir.cleanup()

    def _authorize(self):
        verifier = secrets.token_urlsafe(32)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).decode().rstrip("=")
        redirect_uri = self.client.redirect_uris[0]
        params = AuthorizationParams(
            state="test-state",
            scopes=[OAUTH_SCOPE],
            code_challenge=challenge,
            redirect_uri=redirect_uri,
            redirect_uri_provided_explicitly=True,
            resource="https://mcp.example.test/mcp",
        )
        consent_url = asyncio.run(self.provider.authorize(self.client, params))
        transaction_id = parse_qs(urlsplit(consent_url).query)["tx"][0]
        return verifier, transaction_id

    def test_authorization_code_refresh_and_token_rotation(self):
        verifier, transaction_id = self._authorize()
        self.assertIsNone(
            self.provider.complete_authorization(
                transaction_id, "owner", "incorrect-password"
            )
        )
        callback_url = self.provider.complete_authorization(
            transaction_id, "owner", "owner-password"
        )
        callback = urlsplit(callback_url)
        code = parse_qs(callback.query)["code"][0]
        self.assertEqual(parse_qs(callback.query)["state"], ["test-state"])

        authorization_code = asyncio.run(
            self.provider.load_authorization_code(self.client, code)
        )
        self.assertIsNotNone(authorization_code)
        self.assertEqual(authorization_code.code_challenge, base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).decode().rstrip("="))

        tokens = asyncio.run(
            self.provider.exchange_authorization_code(self.client, authorization_code)
        )
        access = asyncio.run(self.provider.load_access_token(tokens.access_token))
        self.assertIsInstance(access, AccessToken)
        self.assertEqual(access.scopes, [OAUTH_SCOPE])
        self.assertEqual(access.resource, "https://mcp.example.test/mcp")
        self.assertIsNone(asyncio.run(self.provider.load_authorization_code(self.client, code)))

        refreshed = asyncio.run(
            self.provider.exchange_refresh_token(
                self.client,
                asyncio.run(self.provider.load_refresh_token(self.client, tokens.refresh_token)),
                [OAUTH_SCOPE],
            )
        )
        self.assertNotEqual(tokens.refresh_token, refreshed.refresh_token)
        self.assertIsNone(
            asyncio.run(self.provider.load_refresh_token(self.client, tokens.refresh_token))
        )
        self.assertIsNotNone(
            asyncio.run(self.provider.load_access_token(refreshed.access_token))
        )

    def test_static_token_is_accepted_only_as_bearer(self):
        token = asyncio.run(self.provider.load_access_token("local-static-token"))
        self.assertIsNotNone(token)
        self.assertIsNone(asyncio.run(self.provider.load_access_token("wrong-token")))

    def test_oauth_tokens_survive_provider_restart(self):
        _, transaction_id = self._authorize()
        callback_url = self.provider.complete_authorization(
            transaction_id, "owner", "owner-password"
        )
        code = parse_qs(urlsplit(callback_url).query)["code"][0]
        authorization_code = asyncio.run(
            self.provider.load_authorization_code(self.client, code)
        )
        tokens = asyncio.run(
            self.provider.exchange_authorization_code(self.client, authorization_code)
        )

        restarted = PersonalAgentOAuthProvider(
            issuer_url="https://mcp.example.test",
            resource_url="https://mcp.example.test/mcp",
            database_path=self.database_path,
            username="owner",
            password="owner-password",
        )
        self.assertIsNotNone(asyncio.run(restarted.load_access_token(tokens.access_token)))

    def test_login_transaction_expires_after_five_bad_attempts(self):
        _, transaction_id = self._authorize()
        for _ in range(5):
            self.assertIsNone(
                self.provider.complete_authorization(transaction_id, "owner", "wrong")
            )
        self.assertFalse(self.provider.pending_authorization_exists(transaction_id))

    def test_invalid_authorization_code_cannot_be_exchanged(self):
        with self.assertRaises(TokenError):
            asyncio.run(
                self.provider.exchange_authorization_code(
                    self.client,
                    # The provider must reject this arbitrary code before issuing tokens.
                    self.provider_code("not-a-real-code"),
                )
            )

    @staticmethod
    def provider_code(code):
        from mcp.server.auth.provider import AuthorizationCode

        return AuthorizationCode(
            code=code,
            scopes=[OAUTH_SCOPE],
            expires_at=9999999999,
            client_id="chatgpt-test-client",
            code_challenge="challenge",
            redirect_uri="https://client.example.test/callback",
            redirect_uri_provided_explicitly=True,
        )


class OAuthHttpFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.provider = mcp_bridge.oauth_provider
        self.original_path = self.provider.database_path
        self.original_password = self.provider.password
        self.original_static_token = self.provider.static_token
        self.provider.database_path = Path(self.temp_dir.name) / "flow.sqlite3"
        self.provider._initialize_database()
        self.provider.password = "test-owner-password"
        self.provider.static_token = "test-static-token"
        self.password_patch = patch.object(
            mcp_bridge, "MCP_OAUTH_PASSWORD", "test-owner-password"
        )
        self.password_patch.start()

    def tearDown(self):
        self.password_patch.stop()
        self.provider.database_path = self.original_path
        self.provider.password = self.original_password
        self.provider.static_token = self.original_static_token
        self.temp_dir.cleanup()

    def test_chatgpt_style_authorization_code_pkce_and_refresh_flow(self):
        asyncio.run(self._run_flow())

    async def _run_flow(self):
        transport = httpx.ASGITransport(app=mcp_bridge.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://webui.err-hass.duckdns.org",
            follow_redirects=False,
        ) as client:
            metadata = await client.get("/.well-known/oauth-authorization-server")
            self.assertEqual(metadata.status_code, 200)
            self.assertEqual(metadata.json()["issuer"], "https://webui.err-hass.duckdns.org/")

            registration = await client.post(
                "/register",
                json={
                    "client_name": "ChatGPT test",
                    "redirect_uris": ["https://client.example.test/callback"],
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                },
            )
            self.assertEqual(registration.status_code, 201)
            client_id = registration.json()["client_id"]

            verifier = secrets.token_urlsafe(32)
            challenge = base64.urlsafe_b64encode(
                hashlib.sha256(verifier.encode()).digest()
            ).decode().rstrip("=")
            redirect_uri = "https://client.example.test/callback"
            authorize = await client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "chatgpt-state",
                    "scope": "personal-agent",
                    "resource": "https://webui.err-hass.duckdns.org/mcp",
                },
            )
            self.assertEqual(authorize.status_code, 302)
            consent_location = urlsplit(authorize.headers["location"])

            consent = await client.get(
                f"{consent_location.path}?{consent_location.query}"
            )
            self.assertEqual(consent.status_code, 200)
            transaction_id = parse_qs(consent_location.query)["tx"][0]
            login = await client.post(
                "/oauth/consent",
                data={
                    "tx": transaction_id,
                    "username": "owner",
                    "password": "test-owner-password",
                },
            )
            self.assertEqual(login.status_code, 303)
            callback = urlsplit(login.headers["location"])
            self.assertEqual(callback.netloc, "client.example.test")
            callback_params = parse_qs(callback.query)
            self.assertEqual(callback_params["state"], ["chatgpt-state"])

            token_response = await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": callback_params["code"][0],
                    "redirect_uri": redirect_uri,
                    "code_verifier": verifier,
                },
            )
            self.assertEqual(token_response.status_code, 200)
            tokens = token_response.json()
            self.assertIn("access_token", tokens)
            self.assertIn("refresh_token", tokens)

            refresh = await client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "refresh_token": tokens["refresh_token"],
                },
            )
            self.assertEqual(refresh.status_code, 200)
            self.assertNotEqual(refresh.json()["refresh_token"], tokens["refresh_token"])

            unauthorized = await client.get("/mcp")
            self.assertEqual(unauthorized.status_code, 401)


if __name__ == "__main__":
    unittest.main()