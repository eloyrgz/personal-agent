import asyncio
import base64
import hashlib
import importlib
import os
import secrets
import sys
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
    AuthorizeError,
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
            resource=self.provider.resource_url,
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

    def test_authorization_rejects_resource_with_wrong_port(self):
        params = AuthorizationParams(
            state="state",
            scopes=[OAUTH_SCOPE],
            code_challenge="challenge",
            redirect_uri=self.client.redirect_uris[0],
            redirect_uri_provided_explicitly=True,
            resource="https://mcp.example.test:8443/mcp",
        )
        with self.assertRaises(AuthorizeError) as error:
            asyncio.run(self.provider.authorize(self.client, params))
        self.assertEqual(error.exception.error, "invalid_request")

    def test_public_url_change_invalidates_old_grants_but_keeps_clients(self):
        self.provider = PersonalAgentOAuthProvider(
            issuer_url="https://mcp.example.test:8443",
            resource_url="https://mcp.example.test:8443/mcp",
            database_path=self.database_path,
            username="owner",
            password="owner-password",
        )
        _, transaction_id = self._authorize()
        callback = self.provider.complete_authorization(
            transaction_id, "owner", "owner-password"
        )
        code = parse_qs(urlsplit(callback).query)["code"][0]
        authorization_code = asyncio.run(
            self.provider.load_authorization_code(self.client, code)
        )
        tokens = asyncio.run(
            self.provider.exchange_authorization_code(self.client, authorization_code)
        )
        refresh_token = asyncio.run(
            self.provider.load_refresh_token(self.client, tokens.refresh_token)
        )
        _, pending_transaction = self._authorize()
        _, code_transaction = self._authorize()
        old_callback = self.provider.complete_authorization(
            code_transaction, "owner", "owner-password"
        )
        old_code = parse_qs(urlsplit(old_callback).query)["code"][0]

        migrated = PersonalAgentOAuthProvider(
            issuer_url="https://mcp.example.test",
            resource_url="https://mcp.example.test/mcp",
            database_path=self.database_path,
            username="owner",
            password="owner-password",
        )
        self.assertIsNotNone(asyncio.run(migrated.get_client(self.client.client_id)))
        self.assertIsNone(asyncio.run(migrated.load_access_token(tokens.access_token)))
        self.assertIsNone(
            asyncio.run(migrated.load_refresh_token(self.client, tokens.refresh_token))
        )
        self.assertIsNone(asyncio.run(migrated.load_authorization_code(self.client, old_code)))
        self.assertIsNone(
            migrated.complete_authorization(pending_transaction, "owner", "owner-password")
        )
        with self.assertRaises(TokenError):
            asyncio.run(migrated.exchange_refresh_token(self.client, refresh_token, [OAUTH_SCOPE]))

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

    def test_default_origin_allows_portless_mcp_and_rejects_old_origin(self):
        async def check():
            origin = "https://webui.err-hass.duckdns.org"
            transport = httpx.ASGITransport(app=mcp_bridge.app)
            async with mcp_bridge.app.router.lifespan_context(mcp_bridge.app):
                async with httpx.AsyncClient(transport=transport, base_url=origin) as client:
                    payload = {
                        "jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "port-test", "version": "1"},
                        },
                    }
                    headers = {
                        "Authorization": "Bearer test-static-token",
                        "Origin": origin,
                        "Accept": "application/json, text/event-stream",
                    }
                    response = await client.post("/mcp", json=payload, headers=headers)
                    self.assertEqual(response.status_code, 200)
                    response = await client.post(
                        "/mcp", json=payload, headers={**headers, "Origin": f"{origin}:8443"}
                    )
                    self.assertEqual(response.status_code, 403)

        asyncio.run(check())

    def test_explicit_issuer_drives_discovery_and_transport_allowlists(self):
        origin = "https://alternate.example.test:9443"
        spec = importlib.util.spec_from_file_location(
            "mcp_bridge_config_test", Path(mcp_bridge.__file__)
        )
        configured_bridge = importlib.util.module_from_spec(spec)
        with (
            patch.dict(os.environ, {
                "MCP_OAUTH_ISSUER_URL": f"{origin}/",
                "MCP_OAUTH_DB_PATH": str(Path(self.temp_dir.name) / "configured.sqlite3"),
                "MCP_BRIDGE_TOKEN": "configured-token",
            }),
            patch.dict(sys.modules, {spec.name: configured_bridge}),
            patch("dotenv.load_dotenv"),
        ):
            os.environ.pop("MCP_ALLOWED_HOSTS", None)
            os.environ.pop("MCP_ALLOWED_ORIGINS", None)
            spec.loader.exec_module(configured_bridge)

        async def check():
            transport = httpx.ASGITransport(app=configured_bridge.app)
            async with configured_bridge.app.router.lifespan_context(configured_bridge.app):
                async with httpx.AsyncClient(transport=transport, base_url=origin) as client:
                    metadata = await client.get("/.well-known/oauth-authorization-server")
                    self.assertEqual(metadata.json()["issuer"], f"{origin}/")
                    resource = await client.get("/.well-known/oauth-protected-resource/mcp")
                    self.assertEqual(resource.json()["resource"], f"{origin}/mcp")
                    payload = {
                        "jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "port-test", "version": "1"},
                        },
                    }
                    headers = {
                        "Authorization": "Bearer configured-token",
                        "Origin": origin,
                        "Accept": "application/json, text/event-stream",
                    }
                    initialized = await client.post("/mcp", json=payload, headers=headers)
                    self.assertEqual(initialized.status_code, 200)
                    wrong_origin = await client.post(
                        "/mcp", json=payload, headers={**headers, "Origin": "https://alternate.example.test"}
                    )
                    self.assertEqual(wrong_origin.status_code, 403)
                    wrong_host = await client.post(
                        "/mcp", json=payload, headers={**headers, "Host": "alternate.example.test:8443"}
                    )
                    self.assertEqual(wrong_host.status_code, 421)

        asyncio.run(check())

    async def _run_flow(self):
        transport = httpx.ASGITransport(app=mcp_bridge.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://webui.err-hass.duckdns.org",
            follow_redirects=False,
        ) as client:
            metadata = await client.get("/.well-known/oauth-authorization-server")
            self.assertEqual(metadata.status_code, 200)
            origin = "https://webui.err-hass.duckdns.org"
            self.assertEqual(metadata.json()["issuer"], f"{origin}/")
            forwarded = await client.get(
                "/.well-known/oauth-authorization-server",
                headers={"X-Forwarded-Host": "untrusted.example", "X-Forwarded-Port": "443"},
            )
            self.assertEqual(forwarded.json(), metadata.json())
            for key, path in (
                ("authorization_endpoint", "/authorize"),
                ("token_endpoint", "/token"),
                ("registration_endpoint", "/register"),
            ):
                self.assertEqual(metadata.json()[key], f"{origin}{path}")
            unauthorized = await client.get("/mcp")
            self.assertEqual(unauthorized.status_code, 401)
            self.assertIn(
                f'resource_metadata="{origin}/.well-known/oauth-protected-resource/mcp"',
                unauthorized.headers["www-authenticate"],
            )
            resource_metadata = await client.get("/.well-known/oauth-protected-resource/mcp")
            self.assertEqual(resource_metadata.status_code, 200)
            self.assertEqual(resource_metadata.json()["resource"], f"{origin}/mcp")
            self.assertEqual(resource_metadata.json()["authorization_servers"], [f"{origin}/"])
            root_metadata = await client.get("/.well-known/oauth-protected-resource")
            self.assertEqual(root_metadata.status_code, 200)
            self.assertEqual(root_metadata.json(), resource_metadata.json())
            self.assertIn("none", metadata.json()["token_endpoint_auth_methods_supported"])
            preflight = await client.options(
                "/.well-known/oauth-protected-resource",
                headers={
                    "Origin": "https://chatgpt.com",
                    "Access-Control-Request-Method": "GET",
                },
            )
            self.assertEqual(preflight.status_code, 200)
            self.assertEqual(preflight.headers["access-control-allow-origin"], "*")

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
            wrong_resource = await client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": "https://webui.err-hass.duckdns.org:8443/mcp",
                },
            )
            self.assertEqual(wrong_resource.status_code, 302)
            error_params = parse_qs(urlsplit(wrong_resource.headers["location"]).query)
            self.assertEqual(error_params["error"], ["invalid_request"])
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
                    "resource": f"{origin}/mcp",
                },
            )
            self.assertEqual(authorize.status_code, 302)
            consent_location = urlsplit(authorize.headers["location"])
            self.assertEqual(consent_location.netloc, "webui.err-hass.duckdns.org")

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
            access = await self.provider.load_access_token(tokens["access_token"])
            self.assertEqual(access.resource, f"{origin}/mcp")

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
            refreshed_access = await self.provider.load_access_token(refresh.json()["access_token"])
            self.assertEqual(refreshed_access.resource, f"{origin}/mcp")

            unauthorized = await client.get("/mcp")
            self.assertEqual(unauthorized.status_code, 401)


if __name__ == "__main__":
    unittest.main()