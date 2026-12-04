"""MCP bridge for Personal Agent.

Exposes a single MCP tool, `ask_personal_agent`, that forwards messages to the
existing OpenAI-compatible router (app.py) running on this same machine and
returns its reply.

The bridge requires a bearer token and can also sit behind a reverse proxy.
"""

import inspect
import html
import logging
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, get_type_hints

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

TRAINING_COACH_DIR = Path(__file__).resolve().parent / "training-coach-agent"
sys.path.insert(0, str(TRAINING_COACH_DIR))

from coach_tools import ALL_TOOLS as COACH_TOOLS
from ntc_tools import NTC_TOOLS
from plan_tools import PLAN_TOOLS
from mcp_oauth import (
    OAUTH_SCOPE,
    PersonalAgentOAuthProvider,
)

MCP_BRIDGE_PORT = int(os.getenv("MCP_BRIDGE_PORT", "8102"))
MCP_BRIDGE_TOKEN = os.getenv("MCP_BRIDGE_TOKEN", "")
MCP_OAUTH_ISSUER_URL = os.getenv(
    "MCP_OAUTH_ISSUER_URL", "https://webui.err-hass.duckdns.org"
).rstrip("/")
MCP_OAUTH_RESOURCE_URL = f"{MCP_OAUTH_ISSUER_URL}/mcp"
MCP_OAUTH_USERNAME = os.getenv("MCP_OAUTH_USERNAME", "owner")
MCP_OAUTH_PASSWORD = os.getenv("MCP_OAUTH_PASSWORD") or MCP_BRIDGE_TOKEN
MCP_OAUTH_DB_PATH = os.getenv(
    "MCP_OAUTH_DB_PATH",
    str(Path.home() / ".local" / "state" / "personal-agent" / "mcp-oauth.sqlite3"),
)
logger = logging.getLogger("uvicorn.error.personal_agent_mcp_bridge")
DIRECT_TOOLS = COACH_TOOLS + PLAN_TOOLS + NTC_TOOLS
oauth_provider = PersonalAgentOAuthProvider(
    issuer_url=MCP_OAUTH_ISSUER_URL,
    resource_url=MCP_OAUTH_RESOURCE_URL,
    database_path=MCP_OAUTH_DB_PATH,
    username=MCP_OAUTH_USERNAME,
    password=MCP_OAUTH_PASSWORD,
    static_token=MCP_BRIDGE_TOKEN,
)

mcp = FastMCP(
    "personal-agent-bridge",
    auth_server_provider=oauth_provider,
    auth=AuthSettings(
        issuer_url=MCP_OAUTH_ISSUER_URL,
        resource_server_url=MCP_OAUTH_RESOURCE_URL,
        validate_token_resource=True,
        required_scopes=[OAUTH_SCOPE],
        client_registration_options=ClientRegistrationOptions(
            enabled=True,
            valid_scopes=[OAUTH_SCOPE],
            default_scopes=[OAUTH_SCOPE],
        ),
    ),
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[
            "127.0.0.1",
            "127.0.0.1:*",
            "192.168.0.2",
            "192.168.0.2:*",
            "webui.err-hass.duckdns.org",
            "webui.err-hass.duckdns.org:*",
        ],
        allowed_origins=[
            "https://webui.err-hass.duckdns.org",
        ],
    ),
)


def _make_direct_tool_handler(tool):
    fields = tool.args_schema.model_fields if tool.args_schema else {}
    parameters = []
    annotations = {}
    for field_name, field in fields.items():
        parameters.append(
            inspect.Parameter(
                field_name,
                kind=inspect.Parameter.KEYWORD_ONLY,
                default=inspect.Parameter.empty if field.is_required() else field.default,
                annotation=field.annotation,
            )
        )
        annotations[field_name] = field.annotation

    return_annotation = dict[str, Any] | list[Any] | str | int | float | bool | None

    def invoke_tool(**arguments):
        request_id = str(uuid.uuid4())
        started_at = time.perf_counter()
        try:
            return tool.invoke(arguments)
        finally:
            logger.info(
                "direct_tool_latency request_id=%r tool=%s latency_ms=%.3f",
                request_id,
                tool.name,
                (time.perf_counter() - started_at) * 1000,
            )

    invoke_tool.__name__ = tool.name
    invoke_tool.__doc__ = tool.description
    invoke_tool.__signature__ = inspect.Signature(
        parameters,
        return_annotation=return_annotation,
    )
    annotations["return"] = return_annotation
    invoke_tool.__annotations__ = annotations
    return invoke_tool


if len({tool.name for tool in DIRECT_TOOLS}) != len(DIRECT_TOOLS):
    raise RuntimeError("Direct MCP tool names must be unique")

for direct_tool in DIRECT_TOOLS:
    mcp.add_tool(
        _make_direct_tool_handler(direct_tool),
        name=direct_tool.name,
        description=direct_tool.description,
        structured_output=True,
    )


async def health(request):
    return JSONResponse(
        {"status": "ok", "service": "personal-agent-mcp-bridge"}
    )


def _consent_page(transaction_id: str, error: str | None = None) -> HTMLResponse:
    if not MCP_OAUTH_PASSWORD:
        return HTMLResponse(
            "OAuth login is not configured. Set MCP_OAUTH_PASSWORD in .env.",
            status_code=503,
        )
    escaped_transaction = html.escape(transaction_id, quote=True)
    error_html = (
        f'<p role="alert">{html.escape(error)}</p>' if error else ""
    )
    return HTMLResponse(
        "<!doctype html><html lang=\"en\"><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>Authorize Personal Agent</title>"
        "<main><h1>Authorize Personal Agent tools</h1>"
        "<p>This grants the connected app access to your training, plans, and workout tools.</p>"
        f"{error_html}<form method=\"post\" action=\"/oauth/consent\">"
        f"<input type=\"hidden\" name=\"tx\" value=\"{escaped_transaction}\">"
        f"<label>Username <input name=\"username\" value=\"{html.escape(MCP_OAUTH_USERNAME, quote=True)}\" required autocomplete=\"username\"></label>"
        "<label>Owner password <input type=\"password\" name=\"password\" required autocomplete=\"current-password\"></label>"
        "<button type=\"submit\">Authorize</button></form></main>"
        "<style>body{font:16px system-ui;max-width:34rem;margin:10vh auto;padding:0 1rem;color:#171717}"
        "label{display:block;margin:1rem 0}input{display:block;width:100%;box-sizing:border-box;padding:.65rem;margin-top:.35rem}"
        "button{padding:.7rem 1rem}</style></html>"
    )


async def oauth_consent(request: Request):
    form = await request.form() if request.method == "POST" else None
    transaction_id = (
        str(form.get("tx", "")) if form is not None else request.query_params.get("tx", "")
    )
    if not transaction_id or not oauth_provider.pending_authorization_exists(transaction_id):
        return JSONResponse({"detail": "Authorization request expired"}, status_code=400)
    if request.method == "GET":
        return _consent_page(transaction_id)

    redirect_url = oauth_provider.complete_authorization(
        transaction_id,
        str(form.get("username", "")),
        str(form.get("password", "")),
    )
    if not redirect_url:
        return _consent_page(transaction_id, "Invalid credentials or authorization expired.")
    return RedirectResponse(redirect_url, status_code=303)


app = mcp.streamable_http_app()
app.add_route("/health", health, methods=["GET"])
app.add_route("/oauth/consent", oauth_consent, methods=["GET", "POST"])


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=MCP_BRIDGE_PORT)
