import asyncio
import json
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from starlette.applications import Starlette

from infrastructure_sync import make_sync_handler
from mcp_oauth import OAUTH_SCOPE

CALLBACK = "https://panel.example/api/mcp/callback"
RESOURCE = "https://agent.example/mcp"
ROUTE = "/mcp/infrastructure/sync"


class OAuthFixture:
    async def load_access_token(self, credential):
        if credential == "expired":
            return None
        resource = "https://other.example/mcp" if credential == "wrong-resource" else RESOURCE
        return SimpleNamespace(resource=resource, scopes=[OAUTH_SCOPE], client_id=credential)

    async def get_client(self, client_id):
        if client_id == "static":
            return None
        uri = "https://other.example/callback" if client_id == "other" else CALLBACK
        return SimpleNamespace(redirect_uris=[uri])


class SyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        variables = {
            "MCP_SYNC_DASHBOARD_CALLBACK": CALLBACK,
            "TRAINING_COACH_URL": "http://127.0.0.1:8000/chat",
            "COACH_API_KEY": "fixture-local-key",
        }
        self.enterContext(patch.dict(os.environ, variables))
        app = Starlette()
        app.add_route(ROUTE, make_sync_handler(OAuthFixture(), RESOURCE, Path(".")), methods=["GET", "POST"])
        self.browser = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://agent.example")
        )
        self.local = AsyncMock()
        self.local.__aenter__.return_value = self.local
        self.local.post.return_value = httpx.Response(200, json={"status": "ok", "days": 7})
        self.enterContext(patch("infrastructure_sync.httpx.AsyncClient", return_value=self.local))

    def bearer(self, token="panel"):
        return {"Authorization": f"Bearer {token}"}

    async def test_only_dashboard_oauth_client_can_sync(self):
        for token, status in [("expired", 401), ("wrong-resource", 403), ("static", 403), ("other", 403)]:
            response = await self.browser.post(ROUTE, headers=self.bearer(token), json={"days": 7})
            self.assertEqual(response.status_code, status)
        self.local.post.assert_not_awaited()

    async def test_status_is_read_only_and_period_is_bounded(self):
        status = await self.browser.get(ROUTE, headers=self.bearer())
        self.assertEqual(status.json(), {"status": "ready", "busy": False})
        for days in (0, 100, True, 3.0, "7"):
            result = await self.browser.post(ROUTE, headers=self.bearer(), json={"days": days})
            self.assertEqual(result.status_code, 400)
        self.local.post.assert_not_awaited()

    async def test_uses_the_local_sync_and_rejects_a_concurrent_request(self):
        started = asyncio.Event()
        finish = asyncio.Event()

        async def hold(*args, **kwargs):
            started.set()
            await finish.wait()
            return httpx.Response(200, json={"status": "ok", "days": 7, "message": "upstream diagnostics"})

        self.local.post.side_effect = hold
        first = asyncio.create_task(self.browser.post(ROUTE, headers=self.bearer(), json={"days": 7}))
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            status = await self.browser.get(ROUTE, headers=self.bearer())
            self.assertTrue(status.json()["busy"])
            second = await self.browser.post(ROUTE, headers=self.bearer(), json={"days": 3})
            self.assertEqual(second.status_code, 409)
        finally:
            finish.set()
            response = await first
        self.assertEqual(json.loads(response.content), {"status": "ok", "days": 7})
        self.local.post.assert_awaited_once_with(
            "http://127.0.0.1:8000/sync", json={"days": 7}, headers={"Authorization": "Bearer fixture-local-key"}
        )

    async def test_unconfirmed_sync_is_not_replayed(self):
        self.local.post.side_effect = httpx.ReadTimeout("private coach details")
        result = await self.browser.post(ROUTE, headers=self.bearer(), json={"days": 7})
        self.assertEqual(result.status_code, 504)
        self.assertNotIn("private coach details", result.text)
        self.assertEqual(self.local.post.await_count, 1)


if __name__ == "__main__":
    unittest.main()
