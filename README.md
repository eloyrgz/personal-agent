# Personal Agent

Personal Agent is an MCP-first integration for exposing the project's existing
capabilities as tools to connected assistants. The MCP bridge publishes direct
tools from Training Coach, plan management, and NTC workout modules; a tool call
executes the underlying function without passing through an LLM-backed router.

The OpenAI-compatible Personal Agent router, Training Coach API and bridge,
Home Assistant integration, and Telegram bot remain available as separate
interfaces and services. They are not required as an orchestration layer for
direct MCP tool calls.

## Local setup

Use Python 3.13 and Git access to the repositories referenced by the
submodules and requirements files. Without the nested `plan_generator`
submodule, plan-related tools cannot be fully developed or verified. Before
updating submodules in an existing checkout, inspect `git status --short` and
`git submodule status --recursive` and preserve any local changes.

```bash
git submodule update --init --recursive
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
python3.13 -m venv training-coach-agent/.venv313
training-coach-agent/.venv313/bin/python -m pip install \
  -r training-coach-agent/requirements-dev.txt \
  -r requirements-mcp.txt -r requirements-dev.txt
test -e .env || cp .env.example .env
```

The second environment supports the local services, which use
`training-coach-agent/.venv313`; the first supports Personal Agent development.
The full Training Coach dependency set includes PyTorch and needs substantial
disk and temporary space. If pip exhausts a small `/tmp`, set `TMPDIR` to an
existing directory with enough space before installing.

The copied `.env` contains placeholders, not usable credentials. Supply only
the values needed for your intended integrations locally; never commit them.
In particular, the example database URIs must be replaced or removed before
running code that opens a database connection. Training Coach documents its
own configuration in its README; it does not provide an `.env` template.
The following focused check does not need credentials or running services:

```bash
.venv/bin/python -m pytest -q tests/test_import_utils.py
```

Installing dependencies or running this check does not start the stack. The
service commands below should be run only when the stack is intentionally
needed. See the DietPi guide for the smaller MCP-only deployment environment.

## Run

```bash
source .venv/bin/activate
uvicorn app:app --host 0.0.0.0 --port 8101
```

The refactoring status, pending work, and deferred improvements are tracked in
[`docs/refactoring-review.md`](docs/refactoring-review.md).
The endpoint contracts are documented in
[`docs/API_CONTRACT.md`](docs/API_CONTRACT.md).
The DietPi/Raspberry Pi 3 deployment is documented in
[`docs/DIETPI_MCP.md`](docs/DIETPI_MCP.md).
The same guide also covers the optional Pi activity webhook, sync, and email worker.

For the local systemd-managed stack, register the two units tracked in this
repository once:

```bash
ln -s "$PWD/training-coach-agent/training-coach-api.service" "$HOME/.config/systemd/user/training-coach-api.service"
ln -s "$PWD/personal-agent-mcp-bridge.service" "$HOME/.config/systemd/user/personal-agent-mcp-bridge.service"
systemctl --user daemon-reload
systemctl --user enable training-coach-api.service
systemctl --user enable personal-agent-mcp-bridge.service
```

The remaining units used by `stack.sh` are installed separately on the host:
`personal-agent-router.service`, `training-coach-bridge.service`, and
`training-coach-telegram.service`. They are intentionally not duplicated in
this repository; verify that they exist with:

```bash
systemctl --user list-unit-files \
  personal-agent-router.service \
  training-coach-bridge.service \
  training-coach-telegram.service
```

Set `MCP_BRIDGE_TOKEN` in `.env` to a long random secret. Configure a separate
`MCP_OAUTH_PASSWORD` for owner login; if it is unset, the bridge token is used
as the password. The username is `MCP_OAUTH_USERNAME` (default `owner`).
`/health` is public. MCP requests require OAuth authorization or, for local
clients, `Authorization: Bearer <MCP_BRIDGE_TOKEN>`.

For ChatGPT or Claude, add a remote MCP connector using
`https://webui.err-hass.duckdns.org/mcp` and complete the OAuth consent flow
with the owner username and password. The public endpoint must use HTTPS, and
the Home Assistant NGINX proxy must forward `/mcp` and the OAuth routes listed
in [`deploy/openwebui.conf`](deploy/openwebui.conf) to port 8102. OAuth
discovery, authorization-code/PKCE login, and dynamic client registration are
handled by the bridge. The connected ChatGPT/Claude model decides when to call
the exposed tools; the local MCP bridge executes them. These calls do not pass
through the LLM-backed Personal Agent router.

Set `MCP_OAUTH_ISSUER_URL=https://webui.err-hass.duckdns.org` in the
bridge's active environment file. All advertised OAuth URLs and the MCP
resource identifier derive from this origin, not incoming proxy headers.
Host and Origin allowlists default to this configuration; explicit overrides
must match the public host and origin. See the
[public URL migration audit](docs/DIETPI_MCP.md#public-url-and-external-port-migration)
for deployment checks and effects on other services.

The MCP server exposes direct tools in three groups: Training Coach (including
`query_wellness`), plan management, and NTC workouts. See the [MCP section of
the API contract](docs/API_CONTRACT.md#mcp-bridge) for the full tool inventory
and authentication details. The OpenAI-compatible router remains available to
Open WebUI and other clients configured to call its API directly.

`query_wellness` reads Supabase's `daily_wellness` directly, without calling an
LLM. Pass inclusive `start_date` / `end_date` (`YYYY-MM-DD`), optional `metrics`
(`weight_kg`, `steps`, `resting_hr`, `sleep_seconds`, `sleep_score`, `avg_sleep_hr`;
all by default), and `group_by` (`day`, `week`, or `month`; default `day`).
It returns daily `records`, `units`, an overall `summary`, and `groups` with
per-metric `avg`, `min`, `max`, and `days_with_data`. Nulls are excluded from
statistics; zeros are real data. Metrics without values have null statistics
and zero days. Weeks start on Monday; months on day 1. Groups contain only
records in the requested interval, and periods without records are omitted.
Interpretation and comparison with training data remain the caller's job.
Invalid arguments produce an explicit error; database failures are surfaced,
not disguised as missing data.

Then run `./stack.sh start`, `./stack.sh restart`, `./stack.sh stop`, or
`./stack.sh status` from this directory. Run `./stack.sh check` to verify that
all five services are active, their HTTP endpoints answer, and the MCP bridge
initializes and advertises direct tools from each tool group. It reports a
missing MCP token clearly, distinguishes missing unit files from installed but
inactive services, and reports each failing service or endpoint separately.
This check does not send a prompt to the language model.
The script manages the Training Coach
API, Personal Agent router and MCP bridge, Training Coach bridge, and Telegram
bot; it checks API readiness before starting the dependent services. Open WebUI is a separate
container and is not restarted by this command. The local router, Training
Coach API, Telegram bot, and MCP bridge use
`training-coach-agent/.venv313`; the Training Coach bridge retains its own
environment.

## Open WebUI setup

Use an external connection with:

- URL: http://host.containers.internal:8101/v1
- model: personal-agent

## Remote access

Open WebUI is reachable over HTTPS from outside the LAN at
`https://webui.err-hass.duckdns.org/`, proxied by the Home Assistant
NGINX add-on on the Raspberry Pi. The router maps external TCP 443 to
internal TCP 443; keep NGINX's TLS listener on 443. Set the Open WebUI
container's `WEBUI_URL` to the new origin (setting it only in the Python
project's `.env` does not update that container). Its internal API connection
to `http://host.containers.internal:8101/v1` remains unchanged.

### Sincronización desde Sites

La acción utiliza el OAuth existente del puente y la API local de Training Coach.
Para habilitarla, configura `MCP_SYNC_DASHBOARD_CALLBACK` en el `.env` de
Personal Agent con la URL HTTPS exacta de retorno OAuth del panel, incluida
la ruta `/api/mcp/callback`. Reinicia el puente con
`systemctl --user restart personal-agent-mcp-bridge.service`. La configuración
requiere que Training Coach esté disponible por loopback. Su clave
`COACH_API_KEY` se usa desde Fedora si el servicio la requiere.

## Current behavior

The router is intentionally simple at this stage:

- training-related messages are sent to the Training Coach API
- home-related messages are forwarded to Home Assistant's Conversation API (`/api/conversation/process`), which resolves entities/areas and executes the intent
- all other messages are answered by OpenAI, with recent conversation history and semantically recalled long-term facts included as context

## Persistent memory (Supabase)

Personal Agent persists its own memory in the same Supabase Postgres project
already used by `training-coach-agent`, using the shared
[`pgvector-agent-memory`](https://github.com/eloyrgz/pgvector-agent-memory)
library (`memory.py`):

- **Conversation history** — every turn, across all routes, is logged to
  `conversation_messages`. The general (OpenAI) route uses this to give the
  model real multi-turn context instead of only the latest message.
- **Long-term semantic memory** — after each general-route reply, a small
  background LLM call (`fact_extraction.py`) pulls out durable facts worth
  remembering (preferences, personal details, ongoing plans), embeds them,
  and stores them in `agent_memories`. Future general-route messages recall
  relevant facts via cosine-similarity search and feed them back to OpenAI as
  context.

Run `sql/personal_agent_schema.sql` once against Supabase to create the
required tables/extension, and set `SUPABASE_DB_URI` and/or
`SUPABASE_POOLER_DB_URI` in `.env`. If neither is set, persistence is
disabled automatically (no-op fallback) and the router behaves as before.

## Notes

The router keeps its own memory tables in Supabase; training questions are
delegated to the separate Training Coach API.
