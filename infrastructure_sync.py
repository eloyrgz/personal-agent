import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
from dotenv import dotenv_values
from starlette.requests import Request
from starlette.responses import JSONResponse

from mcp_oauth import OAUTH_SCOPE


def _reply(status: str, http_status: int = 200, **details) -> JSONResponse:
    return JSONResponse(
        {"status": status, **details},
        status_code=http_status,
        headers={"Cache-Control": "private, no-store"},
    )


def _local_sync_url() -> str | None:
    coach = urlsplit(os.getenv("TRAINING_COACH_URL", "http://127.0.0.1:8000/chat"))
    if (
        coach.scheme not in {"http", "https"}
        or coach.hostname not in {"127.0.0.1", "localhost", "::1"}
        or coach.username
        or coach.password
    ):
        return None
    return urlunsplit((coach.scheme, coach.netloc, "/sync", "", ""))


def make_sync_handler(oauth_provider, resource_url: str, coach_directory: Path):
    callback = os.getenv("MCP_SYNC_DASHBOARD_CALLBACK", "").strip()
    sync_url = _local_sync_url()
    running = asyncio.Lock()

    async def infrastructure_sync(request: Request) -> JSONResponse:
        if not callback or not sync_url:
            return _reply("disabled", 404)

        scheme, _, credential = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not credential:
            return _reply("unauthorized", 401)
        token = await oauth_provider.load_access_token(credential)
        if not token:
            return _reply("unauthorized", 401)
        if token.resource != resource_url or OAUTH_SCOPE not in token.scopes:
            return _reply("forbidden", 403)
        client = await oauth_provider.get_client(token.client_id)
        if not client or [str(uri) for uri in client.redirect_uris or []] != [callback]:
            return _reply("forbidden", 403)

        if request.method == "GET":
            return _reply("ready", busy=running.locked())
        if request.method != "POST":
            return _reply("method_not_allowed", 405)
        if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/json":
            return _reply("invalid_input", 400)
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > 256:
                return _reply("invalid_input", 400)
            body.extend(part)
        try:
            data = json.loads(body)
        except (ValueError, UnicodeError):
            return _reply("invalid_input", 400)
        days = data.get("days") if isinstance(data, dict) else None
        if type(days) is not int or days not in {1, 3, 7}:
            return _reply("invalid_period", 400)

        if running.locked():
            return _reply("busy", 409)
        async with running:
            coach_key = os.getenv("COACH_API_KEY") or dotenv_values(coach_directory / ".env").get("COACH_API_KEY")
            headers = {"Authorization": f"Bearer {coach_key}"} if coach_key else {}
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(110, connect=5),
                    follow_redirects=False,
                    trust_env=False,
                ) as coach:
                    response = await coach.post(sync_url, json={"days": days}, headers=headers)
            except httpx.TimeoutException:
                return _reply("unconfirmed", 504)
            except httpx.RequestError:
                return _reply("unconfirmed", 504)
            if response.status_code != 200:
                return _reply("coach_error", 502)
            try:
                result = response.json()
            except ValueError:
                return _reply("unconfirmed", 504)
            if not isinstance(result, dict) or result.get("status") != "ok" or result.get("days") != days:
                return _reply("unconfirmed", 504)
            return _reply("ok", days=days)

    return infrastructure_sync
