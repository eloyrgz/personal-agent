# Refactoring Review

Status: 2026-12-04

This document records the current refactoring state of `personal-agent` and
`training-coach-agent`, completed work, and deferred improvements.

## Current Architecture

- The MCP bridge is the primary external tool interface: it registers direct
  tools from Training Coach, plan management, and NTC workout modules.
- MCP tool calls execute those functions directly; they do not pass through the
  LLM-backed Personal Agent router.
- The OpenAI-compatible Personal Agent router remains a separate interface for
  general conversation, Home Assistant, and Training Coach requests.
- `training-coach-agent` owns training memory, tools, injury assessment,
  synchronization, Telegram, and the FastAPI API.
- `plan_generator` and `ntc_catalog` remain independent submodules.
- The shared Intervals.icu client is an external package. The Personal Agent
  router uses `pgvector-agent-memory`; Training Coach keeps its domain-specific
  PostgreSQL adapter and loads embeddings only when a semantic feature needs
  them.
- The Training Coach bridge and router retain their OpenAI-compatible
  interfaces; Telegram and other existing services remain separate consumers.

The previous architecture plan deliberately rejected a single `agent-toolkit`
monorepo. This review keeps that decision: extraction is justified only when a
capability is genuinely shared and has a stable interface.

## Completed Refactoring

- `personal-agent`, `plan_generator`, and `ntc_catalog` have clear repository
  boundaries.
- Intervals.icu access was extracted into `intervals-icu-client`.
- Generic Postgres/pgvector connection and semantic-search behavior was
  extracted into `pgvector-agent-memory`.
- Training-specific adapters remain in `training-coach-agent`.
- The plan generator has the strongest regression coverage and an end-to-end
  Makefile workflow.

## Completed Work

### Completed: Service ownership and ordering

`stack.sh` manages five user services, while this repository tracks only the
Training Coach API and MCP bridge unit files. The README documents the three
externally managed units, and `stack.sh check` now distinguishes missing unit
files from installed but inactive services. Startup readiness remains ordered
in `stack.sh`. The MCP unit is currently ordered after
`personal-agent-router.service`, but MCP tool calls do not forward through the
router; changing that service ordering is a separate operational cleanup.

### Completed: OAuth and direct MCP tools

Remote MCP connectors use OAuth authorization code with PKCE and dynamic client
registration. The bridge publishes Training Coach, plan-management, and NTC
functions directly, making MCP the external tool surface without introducing
another LLM orchestration layer. The LLM-backed Personal Agent is not exposed
as a user-facing MCP tool. OAuth access tokens expire, refresh tokens rotate,
and OAuth state is persisted in a local SQLite database with token values
stored as hashes. The static bearer token remains available for local clients,
and `/health` remains public. The public MCP and OAuth routes are served
through the HTTPS reverse proxy.

Acceptance:

- Remote ChatGPT- and Claude-compatible MCP clients can authorize and discover
  direct tools over HTTPS.
- Requests without valid authorization receive HTTP 401; `/health` remains
  public.
- `./stack.sh check` verifies authenticated access and the direct tool list.

### Completed: API resource cleanup

`training-coach-agent/api.py` closes `coach_tools.memory` during FastAPI
shutdown, but `injury_agent.py` owns a separate lazy memory singleton. The
lifespan must close both objects and remain safe when either was never
initialized.

Acceptance:

- Both cleanup functions are called once on normal shutdown.
- Cleanup remains exception-safe and idempotent.
- No database connection is created merely by importing the API.

The router, Training Coach API, injury agent, and temporary NTC suggestion
memory now have explicit cleanup coverage. No unified pool abstraction was
introduced because current evidence does not justify one.

### Completed: Characterization coverage

Offline tests now cover the highest-risk behavior with external services
mocked:

- Router route detection, fallback classification, utility filtering, and
  conversation IDs.
- Training Coach API authentication, chat history, reset, sync errors, and
  lifespan cleanup.
- Injury signal extraction and memory lifecycle.
- Bridge OpenAI-compatible model and completion responses.
- Sync pipeline cleanup and Telegram authorization, commands, and message
  orchestration.

Telegram handler coverage is now included in the focused suite. Isolated
database integration tests remain future work.

The existing `plan_generator/tests` suite remains a regression gate and should
not be rewritten as part of this work.

The repository now provides `requirements-dev.txt` files for installing pytest
without adding test tooling to production runtime requirements.

### Completed: Shared conversation utilities

`app.py` and `training-coach-bridge/bridge.py` now share the header names,
utility markers, filtering, and stable-ID resolution through
`personal_agent_common/conversation.py`. Existing prefixes and precedence are
covered by tests.

### Completed: Database ownership fixes

The coach tools use an import-time singleton, the injury agent uses a lazy
singleton, and plan/NTC tools create per-call database objects. Long-lived
objects close through application lifespans, and temporary NTC memory now
closes immediately. Per-operation plan-generator cleanup is retained.
No speculative pool abstraction was added.

### Completed: Centralized submodule imports

`plan_tools.py` and `ntc_tools.py` now use the shared `import_utils.py` helper
for the required submodule path setup.

### Completed: Transient OpenAI retries

The personal-agent route retries transport failures and transient HTTP statuses
with bounded exponential backoff, while client errors remain non-retryable.

## Nice-to-Have Backlog

- Metrics and alerts for latency, database usage, sync backlog, embedding
  failures, and fact-recall hit rate.
- Cross-agent fact consistency validation.
- Isolated database integration tests and full Open WebUI/Telegram smoke tests.
- Conversation-ID collision telemetry or longer IDs if operational evidence
  warrants it.
- A broader shared-memory abstraction only if the schemas begin to overlap.

## Validation Commands

```bash
python -m compileall app.py fact_extraction.py memory.py mcp_bridge.py training-coach-bridge
python -m compileall training-coach-agent
python -m unittest discover -s tests -v
cd training-coach-agent/plan_generator && python -m pytest -q
cd ../.. && bash -n stack.sh && ./stack.sh check
```

Focused tests should run with OpenAI, Supabase, Intervals.icu, Home Assistant,
and Telegram mocked. Live stack checks are environment-dependent and should be
reported separately from offline test results.

## Explicit Non-Goals

- No new `agent-toolkit` repository.
- No database schema migration.
- No broad router rewrite.
- No monitoring infrastructure in the core refactor.
- No removal of existing Telegram commands or public API fields.