import asyncio
import unittest
from unittest.mock import patch

import httpx
from starlette.requests import Request
from starlette.responses import Response

import mcp_bridge


async def request(method: str, path: str, headers: dict[str, str] | None = None):
    transport = httpx.ASGITransport(app=mcp_bridge.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, headers=headers)


class McpBridgeAuthTests(unittest.TestCase):
    def test_direct_tools_keep_their_argument_schemas(self):
        tools = {
            tool.name: tool
            for tool in mcp_bridge.mcp._tool_manager.list_tools()
        }

        self.assertIn("get_latest_metrics", tools)
        self.assertIn("query_activities", tools)
        self.assertIn("query_wellness", tools)
        self.assertIn("schedule_running_workout", tools)
        self.assertIn("search_ntc_workouts", tools)
        self.assertNotIn("ask_personal_agent", tools)
        self.assertIn("activity_type", tools["query_activities"].parameters["properties"])
        self.assertEqual(
            set(tools["query_wellness"].parameters["properties"]),
            {"start_date", "end_date", "metrics", "group_by"},
        )
        self.assertEqual(
            set(tools["query_wellness"].parameters["required"]),
            {"start_date", "end_date"},
        )

    def test_wellness_direct_tool_returns_structured_data_without_router(self):
        handler = next(
            tool for tool in mcp_bridge.mcp._tool_manager.list_tools()
            if tool.name == "query_wellness"
        )
        expected = {"records": [], "summary": {}, "groups": []}
        with patch("coach_tools.memory.query_wellness", return_value=expected) as query:
            result = asyncio.run(handler.run({
                "start_date": "2026-10-01", "end_date": "2026-10-31",
                "metrics": ["sleep_seconds"], "group_by": "week",
            }))

        self.assertEqual(result, expected)
        query.assert_called_once_with(
            "2026-10-01", "2026-10-31", ["sleep_seconds"], "week",
        )

    def test_health_is_public(self):
        response = asyncio.run(request("GET", "/health"))

        self.assertEqual(response.status_code, 200)

    def test_mcp_requires_configured_bearer_token(self):
        old_static_token = mcp_bridge.oauth_provider.static_token
        mcp_bridge.oauth_provider.static_token = "secret"
        try:
            missing = asyncio.run(request("GET", "/mcp"))
            wrong = asyncio.run(request("GET", "/mcp", {"Authorization": "Bearer wrong"}))
            valid = asyncio.run(mcp_bridge.oauth_provider.load_access_token("secret"))
        finally:
            mcp_bridge.oauth_provider.static_token = old_static_token

        self.assertEqual(missing.status_code, 401)
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(valid.client_id, "local-stack-check")


if __name__ == "__main__":
    unittest.main()