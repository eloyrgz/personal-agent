import asyncio
import os
from pathlib import Path

from dotenv import dotenv_values
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

MCP_URL = os.getenv("MCP_CHECK_URL", "http://127.0.0.1:8102/mcp")
REQUIRED_TOOLS = {
    "get_latest_metrics",
    "query_activities",
    "query_wellness",
    "analyze_activity",
    "add_training_note",
    "get_scheduled_workouts",
    "search_running_workouts",
    "search_ntc_workouts",
}
EMBEDDING_TOOLS = {"search_training_logs"}


async def main() -> None:
    configuration = dotenv_values(
        Path.home() / ".config" / "personal-agent" / "mcp.env"
    )
    token = os.getenv("MCP_BRIDGE_TOKEN") or configuration.get("MCP_BRIDGE_TOKEN")
    if not token:
        raise RuntimeError("Set MCP_BRIDGE_TOKEN in the environment before running this check")

    async with streamablehttp_client(
        MCP_URL,
        headers={"Authorization": f"Bearer {token}"},
    ) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            response = await session.list_tools()

    names = {tool.name for tool in response.tools}
    missing = REQUIRED_TOOLS - names
    unexpected = EMBEDDING_TOOLS & names
    if missing:
        raise RuntimeError(f"Required MCP tools are missing: {', '.join(sorted(missing))}")
    if unexpected:
        raise RuntimeError(f"Embedding-dependent tools are enabled: {', '.join(sorted(unexpected))}")
    print(f"MCP ready: {len(names)} direct tools available; embedding tools disabled")


if __name__ == "__main__":
    asyncio.run(main())
