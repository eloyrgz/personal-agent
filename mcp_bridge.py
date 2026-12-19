"""MCP bridge for Personal Agent.

Exposes direct tools from Training Coach, plan management, and NTC modules
without routing tool calls through the LLM-backed Personal Agent router.
"""

import inspect
import html
import importlib.util
import logging
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, get_type_hints
from urllib.parse import urlsplit

from dotenv import load_dotenv
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.routes import build_metadata, cors_middleware
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route

load_dotenv()

TRAINING_COACH_DIR = Path(__file__).resolve().parent / "training-coach-agent"
sys.path.insert(0, str(TRAINING_COACH_DIR))

MCP_ENABLE_EMBEDDING_TOOLS = os.getenv(
    "MCP_ENABLE_EMBEDDING_TOOLS", "true"
).strip().lower()
if MCP_ENABLE_EMBEDDING_TOOLS not in {"true", "false"}:
    raise ValueError("MCP_ENABLE_EMBEDDING_TOOLS must be 'true' or 'false'")
if MCP_ENABLE_EMBEDDING_TOOLS == "true":
    missing_embedding_packages = [
        package
        for package in ("sentence_transformers", "torch")
        if importlib.util.find_spec(package) is None
    ]
    if missing_embedding_packages:
        raise RuntimeError(
            "MCP_ENABLE_EMBEDDING_TOOLS=true requires: "
            + ", ".join(missing_embedding_packages)
        )

from coach_tools import ALL_TOOLS as COACH_TOOLS
from coach_tools import add_training_note_without_embedding
from infrastructure_sync import make_sync_handler
from ntc_tools import NTC_TOOLS
from plan_tools import PLAN_TOOLS
from mcp_oauth import (
    OAUTH_SCOPE,
    PersonalAgentOAuthProvider,
)

MCP_BRIDGE_PORT = int(os.getenv("MCP_BRIDGE_PORT", "8102"))
MCP_BRIDGE_TOKEN = os.getenv("MCP_BRIDGE_TOKEN", "")
MCP_OAUTH_ISSUER_URL = os.getenv(
    "MCP_OAUTH_ISSUER_URL", "https://webui.err-hass.duckdns.org:8443"
).rstrip("/")
_public_url = urlsplit(MCP_OAUTH_ISSUER_URL)
if (
    _public_url.scheme != "https"
    or not _public_url.hostname
    or _public_url.username
    or _public_url.password
    or _public_url.path
    or _public_url.query
    or _public_url.fragment
):
    raise ValueError("MCP_OAUTH_ISSUER_URL must be a public HTTPS origin, including its external port")
MCP_ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv(
        "MCP_ALLOWED_HOSTS",
        "127.0.0.1,127.0.0.1:*,192.168.0.2,192.168.0.2:*,"
        f"{_public_url.hostname},{_public_url.netloc}",
    ).split(",")
    if host.strip()
]
MCP_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "MCP_ALLOWED_ORIGINS", MCP_OAUTH_ISSUER_URL
    ).split(",")
    if origin.strip()
]
MCP_OAUTH_RESOURCE_URL = f"{MCP_OAUTH_ISSUER_URL}/mcp"
MCP_OAUTH_USERNAME = os.getenv("MCP_OAUTH_USERNAME", "owner")
MCP_OAUTH_PASSWORD = os.getenv("MCP_OAUTH_PASSWORD") or MCP_BRIDGE_TOKEN
MCP_OAUTH_DB_PATH = os.getenv(
    "MCP_OAUTH_DB_PATH",
    str(Path.home() / ".local" / "state" / "personal-agent" / "mcp-oauth.sqlite3"),
)
logger = logging.getLogger("uvicorn.error.personal_agent_mcp_bridge")
EMBEDDING_TOOL_NAMES = {"search_training_logs"}


def _tools_for_embedding_setting(tools: list[Any], enabled: bool) -> list[Any]:
    if enabled:
        return tools
    return [
        add_training_note_without_embedding if tool.name == "add_training_note" else tool
        for tool in tools if tool.name not in EMBEDDING_TOOL_NAMES
    ]


DIRECT_TOOLS = _tools_for_embedding_setting(
    COACH_TOOLS + PLAN_TOOLS + NTC_TOOLS,
    enabled=MCP_ENABLE_EMBEDDING_TOOLS == "true",
)
oauth_provider = PersonalAgentOAuthProvider(
    issuer_url=MCP_OAUTH_ISSUER_URL,
    resource_url=MCP_OAUTH_RESOURCE_URL,
    database_path=MCP_OAUTH_DB_PATH,
    username=MCP_OAUTH_USERNAME,
    password=MCP_OAUTH_PASSWORD,
    static_token=MCP_BRIDGE_TOKEN,
)

oauth_settings = AuthSettings(
    issuer_url=MCP_OAUTH_ISSUER_URL,
    resource_server_url=MCP_OAUTH_RESOURCE_URL,
    validate_token_resource=True,
    required_scopes=[OAUTH_SCOPE],
    client_registration_options=ClientRegistrationOptions(
        enabled=True,
        valid_scopes=[OAUTH_SCOPE],
        default_scopes=[OAUTH_SCOPE],
    ),
)
mcp = FastMCP(
    "personal-agent-bridge",
    auth_server_provider=oauth_provider,
    auth=oauth_settings,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=MCP_ALLOWED_HOSTS,
        allowed_origins=MCP_ALLOWED_ORIGINS,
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
protected_resource_route = next(
    route
    for route in app.routes
    if isinstance(route, Route)
    and route.path == "/.well-known/oauth-protected-resource/mcp"
)
app.add_route(
    "/.well-known/oauth-protected-resource",
    protected_resource_route.endpoint,
    methods=["GET", "OPTIONS"],
)
authorization_metadata = build_metadata(
    oauth_settings.issuer_url,
    oauth_settings.service_documentation_url,
    oauth_settings.client_registration_options or ClientRegistrationOptions(),
    oauth_settings.revocation_options or RevocationOptions(),
)
# The SDK accepts PKCE public clients but omits "none" from its default metadata.
authorization_metadata.token_endpoint_auth_methods_supported = [
    "none", "client_secret_post", "client_secret_basic"
]
authorization_metadata_route = Route(
    "/.well-known/oauth-authorization-server",
    endpoint=cors_middleware(
        MetadataHandler(authorization_metadata).handle, ["GET", "OPTIONS"]
    ),
    methods=["GET", "OPTIONS"],
)
app.router.routes = [
    authorization_metadata_route
    if isinstance(route, Route) and route.path == authorization_metadata_route.path
    else route
    for route in app.routes
]
app.add_route("/health", health, methods=["GET"])
app.add_route(
    "/mcp/infrastructure/sync",
    make_sync_handler(oauth_provider, MCP_OAUTH_RESOURCE_URL, TRAINING_COACH_DIR),
    methods=["GET", "POST"],
)
app.add_route("/oauth/consent", oauth_consent, methods=["GET", "POST"])


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=MCP_BRIDGE_PORT)
