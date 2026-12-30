# API Contract

This document describes the local contracts used by Open WebUI, the Personal
Agent router, the Training Coach API, and the MCP bridge. MCP is the direct
tool interface for connected assistants; it does not route tool calls through
the Personal Agent LLM router.

## Personal Agent OpenAI-Compatible API

Base URL: `http://127.0.0.1:8101/v1`

### `GET /models`

Returns the available model:

```json
{
  "object": "list",
  "data": [{
    "id": "personal-agent",
    "object": "model",
    "owned_by": "eloy"
  }]
}
```

### `POST /chat/completions`

Request:

```json
{
  "model": "personal-agent",
  "messages": [
    {"role": "user", "content": "What should I train today?"}
  ],
  "stream": false
}
```

The latest user message is routed to general conversation, Home Assistant, or
Training Coach. Open WebUI utility requests for titles, tags, follow-ups, and
emojis receive an empty successful completion.

The response uses the OpenAI chat-completion shape:

```json
{
  "id": "chatcmpl-...",
  "object": "chat.completion",
  "model": "personal-agent",
  "choices": [{
    "index": 0,
    "message": {"role": "assistant", "content": "..."},
    "finish_reason": "stop"
  }]
}
```

Conversation identity is resolved in this order:

1. JSON `conversation_id`
2. Supported conversation/session headers
3. A stable ID derived from the first user message

## Training Coach API

Base URL: `http://127.0.0.1:8000`

When `COACH_API_KEY` is configured, protected endpoints require:

```text
Authorization: Bearer <COACH_API_KEY>
```

### `GET /health`

Returns `{"status":"ok"}` and does not require authentication.

### `POST /chat`

Request:

```json
{
  "message": "How hard should I train today?",
  "conversation_id": "demo",
  "history": null,
  "context": null
}
```

`history`, when supplied, replaces the server-side in-memory history for the
request. The response is:

```json
{
  "reply": "...",
  "conversation_id": "demo"
}
```

### `POST /chat/reset?conversation_id=demo`

Clears the selected in-memory conversation and returns:

```json
{"status":"cleared","conversation_id":"demo"}
```

### `POST /sync`

Request:

```json
{"days": 7}
```

`days` must be between 1 and 3650. Successful responses contain `status`,
`days`, and a completion `message`.

## Training Coach OpenAI-Compatible Bridge

Base URL: `http://127.0.0.1:8100/v1`

The bridge exposes model ID `training-coach` and accepts the same
`/chat/completions` request shape. It forwards the latest user message to the
Training Coach API and derives an `openwebui-<hash>` conversation ID when the
caller does not provide one.

## MCP Bridge

Local base URL: `http://127.0.0.1:8102`

Remote MCP URL: `https://webui.err-hass.duckdns.org/mcp`

- `GET /health` is public and returns the service status.
- `/mcp` is the MCP Streamable HTTP endpoint. It exposes tools directly; it
  does not expose `ask_personal_agent` or forward tool calls through the
  LLM-backed Personal Agent router.
- Remote clients such as ChatGPT and Claude authenticate using OAuth
  authorization code with PKCE. The bridge supports dynamic client
  registration. The public endpoint must use HTTPS, with the MCP and OAuth
  routes forwarded to port 8102 by the reverse proxy.
- `MCP_OAUTH_ISSUER_URL` is the public HTTPS origin, including any nonstandard
  external port, and defaults to `https://webui.err-hass.duckdns.org`. Discovery,
  consent URLs, and the resource identifier derive from it. NGINX preserves
  the original `Host` (including its port); forwarded headers do not override
  the configured issuer. Default host/origin allowlists follow the issuer.
- OAuth discovery and authorization routes include
  `/.well-known/oauth-authorization-server`,
  `/.well-known/oauth-protected-resource/mcp` and its root discovery alias
  `/.well-known/oauth-protected-resource`, `/register`, `/authorize`,
  `/token`, and `/oauth/consent`.
- Both protected-resource discovery paths return the same JSON, not the
  Open WebUI HTML fallback. Authorization metadata advertises `none`,
  `client_secret_post` and `client_secret_basic`; public clients use PKCE.
- The owner login uses `MCP_OAUTH_USERNAME` (default `owner`) and
  `MCP_OAUTH_PASSWORD`. If the password is unset, `MCP_BRIDGE_TOKEN` is used
  instead. OAuth access tokens expire after one hour; refresh tokens expire
  after 30 days and rotate when used. OAuth client and token state is stored in
  the local SQLite database configured by `MCP_OAUTH_DB_PATH` (default
  `~/.local/state/personal-agent/mcp-oauth.sqlite3`); token values are stored
  as hashes.
- Authorization requests specifying a different resource are rejected.
  Changing the public origin invalidates old-resource access tokens, refresh
  tokens, pending consent transactions, and authorization codes; they are
  never rewritten to the new audience. Client registrations remain stored
  and may authorize again if their callbacks are unchanged. Recreate remote
  connectors to clear cached discovery and obtain new tokens.
- Local clients may authenticate with
  `Authorization: Bearer <MCP_BRIDGE_TOKEN>` when that token is configured.
  `/health` remains public.

### Direct MCP tools

The bridge publishes the following tools from the Training Coach, plan, and
NTC tool modules:

- **Training Coach:** `get_latest_metrics`, `query_activities`,
  `query_wellness`, `search_training_logs`, `get_personal_bests`,
  `get_volume_summary`, `get_ctl_trend`, `get_sport_breakdown`,
  `get_rest_days`, `compare_periods`, `get_streak`, `add_training_note`,
  `get_scheduled_workouts`, `delete_scheduled_workout`,
  `compare_planned_vs_actual`, `analyze_activity`, `log_rpe`,
  `get_medical_background`.
- **Plan management:** `search_running_workouts`,
  `get_running_workout_details`, `schedule_running_workout`, `list_blueprints`, `generate_training_plan`,
  `list_plans`, `get_plan_summary`, `push_plan_to_intervals`, `delete_plan`.
- **NTC workouts:** `search_ntc_workouts`, `schedule_ntc_workout`,
  `suggest_ntc_workout`.

`get_running_workout_details` takes the `intervals_workout_id` from
`search_running_workouts` and retrieves the running workout's structured
Intervals.icu steps. Durations are in seconds; missing targets are marked,
fixed-step duration is unknown for open-ended or distance-based steps, and
disagreements between available duration values are reported.

`query_wellness` reads Supabase wellness data directly without an LLM call. It
requires inclusive `start_date` and `end_date` values in `YYYY-MM-DD` format;
`metrics` is optional and accepts `weight_kg`, `steps`, `resting_hr`,
`sleep_seconds`, `sleep_score`, and `avg_sleep_hr` (all metrics by default).
`group_by` accepts `day`, `week`, or `month` and defaults to `day`. The tool
returns daily records, units, an overall summary, and grouped per-metric
averages, minima, maxima, and days with data. Null values are excluded from
statistics, while zero is treated as data. Weeks start on Monday; groups
contain only records in the requested interval, and periods without records
are omitted. Invalid arguments and database failures are reported as errors
rather than empty results.

The `./stack.sh check` command verifies authenticated MCP initialization and
checks for the required direct tools without sending a prompt to an LLM.

### Sites infrastructure sync helper

`GET` and `POST /mcp/infrastructure/sync` are an OAuth-protected dashboard
callback helper, not MCP tools. The helper is disabled unless
`MCP_SYNC_DASHBOARD_CALLBACK` is set and `TRAINING_COACH_URL` points to a local
host. Requests must use an access token for the configured MCP resource and
scope, issued to an OAuth client whose redirect URI exactly matches the
configured callback.

- `GET` is read-only and returns `{"status":"ready","busy":false}` (or
  `busy:true` while a sync is running).
- `POST` requires `application/json` with a `days` value of `1`, `3`, or `7`.
  It forwards the request to the local Training Coach `/sync` endpoint and
  returns `{"status":"ok","days":N}` when the result is confirmed.
- Missing/invalid authorization returns `401`; an unauthorized client returns
  `403`; invalid input returns `400`; a concurrent sync returns `409`. An
  unconfirmed upstream result returns `504` and is not automatically replayed.

## Error Handling

- Malformed or missing request data returns HTTP 400 or 422.
- Missing or invalid configured bearer credentials return HTTP 401.
- Downstream agent failures preserve the downstream status where possible and
  otherwise return HTTP 500 or 502.
- The Personal Agent retries transient OpenAI transport and server failures up
  to three attempts; client errors are not retried.