import asyncio
import importlib
import os
import sys
import unittest
from types import ModuleType
from unittest.mock import MagicMock, patch

import httpx
from starlette.requests import Request
from starlette.responses import Response

os.environ.setdefault("MCP_ENABLE_EMBEDDING_TOOLS", "false")
mcp_bridge = importlib.import_module("mcp_bridge")


async def request(method: str, path: str, headers: dict[str, str] | None = None):
    transport = httpx.ASGITransport(app=mcp_bridge.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, headers=headers)


class McpBridgeAuthTests(unittest.TestCase):
    def test_embedding_dependent_tools_can_be_disabled(self):
        names = {
            tool.name
            for tool in mcp_bridge._tools_for_embedding_setting(
                mcp_bridge.COACH_TOOLS, enabled=False
            )
        }

        self.assertNotIn("search_training_logs", names)
        self.assertIn("add_training_note", names)
        self.assertIn("get_latest_metrics", names)

    def test_embedding_dependent_tools_remain_available_when_enabled(self):
        names = {
            tool.name
            for tool in mcp_bridge._tools_for_embedding_setting(
                mcp_bridge.COACH_TOOLS, enabled=True
            )
        }

        self.assertIn("search_training_logs", names)
        self.assertIn("add_training_note", names)

    def test_agent_memory_defers_sentence_transformers_until_encoding(self):
        from agent_memory import SupabaseAgentMemory

        connection = MagicMock()
        with (
            patch.dict(os.environ, {"SUPABASE_POOLER_DB_URI": "postgresql://test"}),
            patch("psycopg2.connect", return_value=connection),
            patch.dict(sys.modules, {"sentence_transformers": None}),
        ):
            memory = SupabaseAgentMemory()

        self.assertIsNone(memory.encoder)

    def test_agent_memory_loads_embedding_model_only_when_encoding(self):
        from agent_memory import SupabaseAgentMemory

        connection = MagicMock()
        encoder = MagicMock()
        encoder.encode.return_value.tolist.return_value = [0.1, 0.2]
        sentence_transformers = ModuleType("sentence_transformers")
        sentence_transformers.SentenceTransformer = MagicMock(return_value=encoder)
        with (
            patch.dict(os.environ, {"SUPABASE_POOLER_DB_URI": "postgresql://test"}),
            patch("psycopg2.connect", return_value=connection),
            patch.dict(sys.modules, {"sentence_transformers": sentence_transformers}),
        ):
            memory = SupabaseAgentMemory()
            result = memory.encode("a training note")

        self.assertEqual(result, [0.1, 0.2])
        sentence_transformers.SentenceTransformer.assert_called_once_with("all-MiniLM-L6-v2")
        encoder.encode.assert_called_once_with("a training note")

    def test_agent_memory_semantic_search_uses_parameterized_vector_query(self):
        from agent_memory import SupabaseAgentMemory

        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        memory.encode = MagicMock(return_value=[0.1, 0.2])
        cursor = MagicMock()
        cursor.fetchall.return_value = [{"original_text": "easy week", "similarity": 0.8}]
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = cursor
        memory._cursor = MagicMock(return_value=cursor_context)

        result = memory.semantic_search(
            "injury_logs",
            "embedding",
            "knee pain",
            "original_text",
            threshold=0.2,
            limit=4,
        )

        self.assertEqual(result, [{"original_text": "easy week", "similarity": 0.8}])
        memory.encode.assert_called_once_with("knee pain")
        self.assertEqual(
            cursor.execute.call_args.args[1],
            ("[0.1, 0.2]", "[0.1, 0.2]", 0.2, 4),
        )

    def test_agent_memory_rejects_unsafe_semantic_table_name(self):
        from agent_memory import SupabaseAgentMemory

        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        memory.encode = MagicMock()

        with self.assertRaisesRegex(ValueError, "Unsafe SQL identifier"):
            memory.semantic_search(
                "injury_logs; DROP TABLE users",
                "embedding",
                "query",
                "original_text",
            )

        memory.encode.assert_not_called()

    def test_training_note_can_be_saved_without_embedding(self):
        from agent_memory import SupabaseAgentMemory

        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        memory.encode = MagicMock()
        memory.conn = MagicMock()
        cursor = MagicMock()
        cursor.fetchone.return_value = {"id": 42}
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = cursor
        memory._cursor = MagicMock(return_value=cursor_context)

        result = memory.add_training_note("easy run", "2026-01-02", generate_embedding=False)

        self.assertEqual(result, {"status": "saved", "id": 42, "date": "2026-01-02"})
        memory.encode.assert_not_called()
        self.assertEqual(cursor.execute.call_args.args[1], ("2026-01-02", "easy run", None))

    def test_training_note_generates_embedding_by_default(self):
        from agent_memory import SupabaseAgentMemory

        memory = SupabaseAgentMemory.__new__(SupabaseAgentMemory)
        memory.encode = MagicMock(return_value=[0.1, 0.2])
        memory.conn = MagicMock()
        cursor = MagicMock()
        cursor.fetchone.return_value = {"id": 42}
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = cursor
        memory._cursor = MagicMock(return_value=cursor_context)

        memory.add_training_note("easy run", "2026-01-02")

        memory.encode.assert_called_once_with("easy run")
        self.assertEqual(cursor.execute.call_args.args[1], ("2026-01-02", "easy run", "[0.1, 0.2]"))

    def test_lightweight_note_tool_saves_without_embedding(self):
        handler = next(
            tool for tool in mcp_bridge.mcp._tool_manager.list_tools()
            if tool.name == "add_training_note"
        )
        with (
            patch("coach_tools.memory.add_training_note", return_value={"status": "saved"}) as save,
            patch("coach_tools.IntervalsClient.from_env", return_value=None),
        ):
            result = asyncio.run(handler.run({"note": "easy run", "note_date": "2026-01-02"}))

        self.assertEqual(result, {"status": "saved", "intervals_icu_comment": False})
        save.assert_called_once_with("easy run", "2026-01-02", generate_embedding=False)

    def test_lightweight_note_tool_also_posts_intervals_comment(self):
        handler = next(
            tool for tool in mcp_bridge.mcp._tool_manager.list_tools()
            if tool.name == "add_training_note"
        )
        client = MagicMock()
        with (
            patch("coach_tools.memory.add_training_note", return_value={"status": "saved"}),
            patch("coach_tools.memory.get_activity_ids_for_date", return_value=[
                {"activity_id": "i123", "activity_name": "Morning run"}
            ]),
            patch("coach_tools.IntervalsClient.from_env", return_value=client),
        ):
            result = asyncio.run(handler.run({"note": "easy run", "note_date": "2026-01-02"}))

        client.post_activity_message.assert_called_once_with("i123", "easy run")
        self.assertEqual(result["intervals_icu_comment"], True)

    def test_full_note_tool_still_generates_embedding(self):
        from coach_tools import add_training_note

        with (
            patch("coach_tools.memory.add_training_note", return_value={"status": "saved"}) as save,
            patch("coach_tools.IntervalsClient.from_env", return_value=None),
        ):
            add_training_note.invoke({"note": "easy run", "note_date": "2026-01-02"})

        save.assert_called_once_with("easy run", "2026-01-02", generate_embedding=True)

    def test_direct_tools_keep_their_argument_schemas(self):
        tools = {
            tool.name: tool
            for tool in mcp_bridge.mcp._tool_manager.list_tools()
        }

        self.assertIn("get_latest_metrics", tools)
        self.assertIn("query_activities", tools)
        self.assertIn("query_wellness", tools)
        self.assertNotIn("search_training_logs", tools)
        self.assertIn("add_training_note", tools)
        self.assertEqual(set(tools["add_training_note"].parameters["properties"]), {"note", "note_date"})
        self.assertIn("get_running_workout_details", tools)
        self.assertEqual(set(tools["get_running_workout_details"].parameters["properties"]), {"intervals_workout_id"})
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