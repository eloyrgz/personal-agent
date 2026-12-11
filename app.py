import asyncio
from contextlib import asynccontextmanager
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values, load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from fact_extraction import extract_facts
from memory import build_memory
from personal_agent_common.conversation import (
    is_utility_request,
    resolve_conversation_id,
)

load_dotenv()

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
TRAINING_COACH_URL = os.getenv("TRAINING_COACH_URL", "http://127.0.0.1:8000/chat")
COACH_API_KEY = os.getenv("COACH_API_KEY") or dotenv_values(
    Path(__file__).resolve().parent / "training-coach-agent" / ".env"
).get("COACH_API_KEY", "")
HOME_ASSISTANT_URL = os.getenv("HOME_ASSISTANT_URL", "http://homeassistant.local:8123")
HOME_ASSISTANT_TOKEN = os.getenv("HOME_ASSISTANT_TOKEN")
HOME_ASSISTANT_LANGUAGE = os.getenv("HOME_ASSISTANT_LANGUAGE", "es")
MEMORY_HISTORY_LIMIT = int(os.getenv("MEMORY_HISTORY_LIMIT", "10"))

# Persistent memory (Supabase-backed if configured, no-op otherwise). Built
# once at import time so the DB connection/embedding model is reused across
# requests.
memory = build_memory()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    close = getattr(memory, "close", None)
    if close is not None:
        close()


app = FastAPI(title="Personal Agent Router", lifespan=lifespan)
logger = logging.getLogger("uvicorn.error.personal_agent_router")


def log_stage_latency(request_id: str, stage: str, started_at: float) -> None:
    logger.info(
        "chat_stage_latency request_id=%r stage=%s latency_ms=%.3f",
        request_id,
        stage,
        (time.perf_counter() - started_at) * 1000,
    )


@app.middleware("http")
async def log_chat_latency(request: Request, call_next):
    if request.method != "POST" or request.url.path != "/v1/chat/completions":
        return await call_next(request)

    started_at = time.perf_counter()
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    request.state.request_id = request_id
    try:
        return await call_next(request)
    finally:
        logger.info(
            "chat_completions request_id=%r latency_ms=%.3f",
            request_id,
            (time.perf_counter() - started_at) * 1000,
        )


def detect_route(message: str) -> str:
    text = message.lower()

    training_keywords = [
        "entrenamiento",
        "entreno",
        "carrera",
        "rutina",
        "sesion",
        "sesión",
        "plan",
        "ritmo",
        "volumen",
        "recuperacion",
        "recuperación",
        "riesgo",
        "lesion",
        "lesión",
        "bici",
        "ciclismo",
        "natacion",
        "swim",
        "run",
        "bike",
        "training",
        "workout",
        "athlete",
        "actividad",
        "actividades",
        "activity",
        "distancia",
        "kilometro",
        "kilómetro",
        "kilometros",
        "kilómetros",
        "km",
        "pace",
        "fatiga",
        "descanso",
        "rpe",
        "dolor",
        "molestia",
        "sincroniza",
        "sincronizar",
        "desnivel",
        "elevacion",
        "elevación",
        "trail",
        "maraton",
        "maratón",
        "ctl",
        "atl",
        "tsb",
        "intervalos",
        "series",
        "fondo",
        "zona",
        "zonas",
        "umbral",
        "frecuencia cardiaca",
        "frecuencia cardíaca",
        "pulsaciones",
    ]

    home_keywords = [
        "casa",
        "luz",
        "temperatura",
        "calefaccion",
        "calefacción",
        "ventilador",
        "persiana",
        "cortina",
        "encender",
        "apagar",
        "home assistant",
        "lights",
        "temperature",
        "living room",
        "garage",
    ]

    # Match at word start (digits allowed, e.g. "10km") so "plan" doesn't fire on "explanation".
    def matches(keywords: list[str]) -> bool:
        return any(re.search(rf"(?<![^\W\d_]){re.escape(keyword)}", text) for keyword in keywords)

    if matches(training_keywords):
        return "training"
    if matches(home_keywords):
        return "home"
    return "general"


ROUTE_LABELS = ("training", "home", "general")


async def classify_route_via_llm(latest_message: str, recent_context: str) -> str:
    """Fallback classifier for messages the keyword router can't confidently place.

    Only called when no keyword matched, so it doesn't add cost/latency to the
    common case. Any failure (no API key, timeout, bad response) falls back to
    "general", matching prior (pre-fallback) behavior.
    """
    if not OPENAI_API_KEY:
        return "general"

    prompt = (
        "Classify the LATEST user message into exactly one category: training, home, or general.\n"
        "- training: endurance/sports training, activities, workouts, recovery, injury risk, "
        "fitness metrics (CTL/ATL/TSB, pace, distance, heart rate, etc.)\n"
        "- home: smart home control (lights, temperature, blinds, Home Assistant)\n"
        "- general: anything else\n"
        "Use the previous conversation only to resolve short follow-ups that have no topic "
        "of their own (e.g. 'and yesterday?'). If the latest message is about a different "
        "topic than before, classify it by its own content.\n"
        "Respond with only the single category word, nothing else.\n\n"
        f"Previous conversation:\n{recent_context[-1500:] or '(none)'}\n\n"
        f"Latest message: {latest_message[-1000:]}"
    )

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{OPENAI_BASE_URL}/chat/completions",
                headers={
                    "Authorization": f"Bearer {OPENAI_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": OPENAI_MODEL,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0,
                    "max_tokens": 5,
                },
            )
        if response.status_code == 200:
            choices = response.json().get("choices", [])
            if choices:
                label = choices[0]["message"]["content"].strip().lower()
                if label in ROUTE_LABELS:
                    return label
    except (httpx.HTTPError, KeyError, ValueError):
        pass

    return "general"


def format_facts(facts: list[dict]) -> str:
    return "\n".join(f"- {fact['content']}" for fact in facts)


def build_general_messages(user_message: str, history: list[dict], facts: list[dict]) -> list[dict]:
    """Assemble the OpenAI messages array: recalled facts + prior history + current turn."""
    openai_messages = []
    if facts:
        openai_messages.append(
            {
                "role": "system",
                "content": f"Known facts about the user, recalled from memory:\n{format_facts(facts)}",
            }
        )

    openai_messages.extend(history)
    openai_messages.append({"role": "user", "content": user_message})
    return openai_messages


async def call_openai(messages: list[dict]) -> str:
    if not OPENAI_API_KEY:
        raise HTTPException(status_code=500, detail="OPENAI_API_KEY is not configured")

    retryable_statuses = {408, 429, 500, 502, 503, 504}
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                response = await client.post(
                    f"{OPENAI_BASE_URL}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {OPENAI_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": OPENAI_MODEL,
                        "messages": messages,
                    },
                )
        except httpx.RequestError as exc:
            if attempt == 2:
                raise HTTPException(status_code=502, detail=f"OpenAI request failed: {exc}") from exc
            await asyncio.sleep(2**attempt)
            continue

        if response.status_code not in retryable_statuses or attempt == 2:
            break
        await asyncio.sleep(2**attempt)

    if response.status_code != 200:
        raise HTTPException(
            status_code=response.status_code,
            detail=f"OpenAI request failed: {response.text}",
        )

    data = response.json()
    choices = data.get("choices", [])
    if not choices:
        raise HTTPException(status_code=500, detail="OpenAI returned no response choices")
    return choices[0]["message"]["content"]


async def call_training_coach(
    message: str,
    conversation_id: str,
    history: list[dict],
    facts: list[dict],
    request_id: str | None = None,
) -> str:
    # Send the shared cross-route history + recalled facts so the coach sees
    # the same memory as the general route instead of only its own turns.
    payload: dict[str, Any] = {
        "message": message,
        "conversation_id": conversation_id,
        "history": history,
    }
    if facts:
        payload["context"] = f"Known facts about the user, recalled from memory:\n{format_facts(facts)}"

    headers = {"Authorization": f"Bearer {COACH_API_KEY}"} if COACH_API_KEY else {}
    if request_id:
        headers["X-Request-ID"] = request_id
    async with httpx.AsyncClient(timeout=120.0) as client:
        response = await client.post(TRAINING_COACH_URL, headers=headers, json=payload)

    if response.status_code != 200:
        raise HTTPException(
            status_code=response.status_code,
            detail=f"Training Coach request failed: {response.text}",
        )

    result = response.json()
    return result.get("reply", "No reply returned by Training Coach.")


# Our conversation id -> HA Assist conversation id (only useful with LLM-based HA agents).
_ha_conversation_ids: dict[str, str] = {}


async def rewrite_home_command(message: str, history: list[dict]) -> str:
    """Turn a follow-up like "vuelve a apagarla" into a standalone HA command.

    HA's built-in Assist agent matches fixed sentence patterns and can't resolve
    pronouns, so the device must be spelled out. Falls back to the original text.
    """
    if not OPENAI_API_KEY or not history:
        return message

    recent_context = "\n".join(f"{turn['role']}: {turn['content']}" for turn in history[-6:])
    prompt = (
        "Rewrite the latest user message as a single, self-contained smart home command "
        "for Home Assistant Assist, in the same language as the message. Replace pronouns "
        "and references (e.g. 'apágala', 'otra vez', 'la misma') with the explicit device "
        "and area from the conversation. Use simple imperative phrasing, e.g. "
        "'apaga la luz de la vitrina'. If it is already self-contained, return it unchanged. "
        "Respond with only the command.\n\n"
        f"Conversation:\n{recent_context[-1500:]}\n\n"
        f"Latest message: {message}"
    )

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{OPENAI_BASE_URL}/chat/completions",
                headers={
                    "Authorization": f"Bearer {OPENAI_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": OPENAI_MODEL,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0,
                    "max_tokens": 60,
                },
            )
        if response.status_code == 200:
            choices = response.json().get("choices", [])
            if choices:
                rewritten = choices[0]["message"]["content"].strip().strip('"')
                if rewritten:
                    return rewritten
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        print(f"personal-agent: home command rewrite failed: {exc}")

    return message


async def call_home_assistant(message: str, conversation_id: str) -> str:
    if not HOME_ASSISTANT_URL or not HOME_ASSISTANT_TOKEN:
        return "Home Assistant is not configured yet."

    payload = {"text": message, "language": HOME_ASSISTANT_LANGUAGE}
    if conversation_id in _ha_conversation_ids:
        payload["conversation_id"] = _ha_conversation_ids[conversation_id]

    # Delegate entity/intent resolution to HA's own Assist conversation agent
    # instead of reimplementing device/area matching here.
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"{HOME_ASSISTANT_URL}/api/conversation/process",
                headers={
                    "Authorization": f"Bearer {HOME_ASSISTANT_TOKEN}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
    except httpx.HTTPError as exc:
        print(f"personal-agent: Home Assistant request failed: {exc}")
        return "No pude conectar con Home Assistant en este momento."

    if response.status_code != 200:
        print(f"personal-agent: Home Assistant returned {response.status_code}: {response.text}")
        return "Home Assistant devolvió un error al procesar la solicitud."

    data = response.json()
    if data.get("conversation_id"):
        _ha_conversation_ids[conversation_id] = data["conversation_id"]
    speech = (
        data.get("response", {})
        .get("speech", {})
        .get("plain", {})
        .get("speech")
    )
    return speech or "Home Assistant no devolvió una respuesta."


async def remember_facts(
    conversation_id: str,
    user_message: str,
    assistant_reply: str,
    request_id: str | None = None,
) -> None:
    """Extract and persist durable facts from a conversation turn (any route).

    Runs as a background task so it never adds latency to the user-facing
    response; failures are logged and otherwise swallowed.
    """
    try:
        started_at = time.perf_counter()
        try:
            facts = await extract_facts(user_message, assistant_reply)
        finally:
            if request_id:
                log_stage_latency(request_id, "background_fact_extraction", started_at)

        started_at = time.perf_counter()
        for fact in facts:
            memory.save_fact(fact, conversation_id=conversation_id)
        if request_id:
            log_stage_latency(request_id, "background_fact_storage", started_at)
    except Exception as exc:
        print(f"personal-agent: fact extraction/storage failed: {exc}")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "personal-agent"}


@app.get("/v1/models")
async def models() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [
            {
                "id": "personal-agent",
                "object": "model",
                "created": int(time.time()),
                "owned_by": "eloy",
            }
        ],
    }


@app.post("/v1/chat/completions")
async def chat_completions(request: dict, http_request: Request) -> dict[str, Any]:
    messages = request.get("messages", [])
    if not messages:
        return JSONResponse(
            status_code=400,
            content={"error": "No messages provided"},
        )

    if is_utility_request(messages):
        return {
            "id": f"chatcmpl-{uuid.uuid4()}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": "personal-agent",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": ""},
                    "finish_reason": "stop",
                }
            ],
        }

    user_message = None
    for message in reversed(messages):
        if message.get("role") == "user":
            user_message = message.get("content")
            break

    if not user_message:
        return JSONResponse(
            status_code=400,
            content={"error": "No user message found"},
        )

    user_message = str(user_message)
    conversation_id = resolve_conversation_id(request, http_request.headers, messages, "personal-agent")
    request_id = getattr(http_request.state, "request_id", None)
    if not request_id:
        request_id = http_request.headers.get("X-Request-ID") or str(uuid.uuid4())

    # Prior turns (all routes) from persistent memory; fall back to the
    # history Open WebUI resends if persistence is disabled.
    started_at = time.perf_counter()
    try:
        history = memory.get_recent_messages(conversation_id, limit=MEMORY_HISTORY_LIMIT)
    finally:
        log_stage_latency(request_id, "history_retrieval", started_at)
    if not history:
        history = [
            {"role": m["role"], "content": str(m.get("content", ""))}
            for m in messages[:-1]
            if m.get("role") in ("user", "assistant")
        ][-MEMORY_HISTORY_LIMIT:]

    # Route on the latest message only, so the conversation can switch between
    # agents; the LLM fallback uses recent context to keep topic-less follow-ups
    # (e.g. "y el desnivel?") on the previous agent.
    started_at = time.perf_counter()
    try:
        route = detect_route(user_message)
        if route == "general":
            recent_context = "\n".join(f"{turn['role']}: {turn['content']}" for turn in history[-6:])
            route = await classify_route_via_llm(user_message, recent_context)
    finally:
        log_stage_latency(request_id, "classification", started_at)

    started_at = time.perf_counter()
    try:
        facts = memory.search_facts(user_message)
    finally:
        log_stage_latency(request_id, "semantic_search_and_embedding", started_at)

    started_at = time.perf_counter()
    try:
        memory.log_message(conversation_id, "user", user_message, route=route)
    finally:
        log_stage_latency(request_id, "memory_store_user", started_at)

    if route == "training":
        started_at = time.perf_counter()
        try:
            try:
                response_text = await call_training_coach(
                    user_message, conversation_id, history, facts, request_id=request_id
                )
            except (httpx.HTTPError, HTTPException) as exc:
                detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
                print(f"personal-agent: training route failed: {detail}")
                response_text = (
                    "Lo siento, no pude procesar tu mensaje en este momento. "
                    "Intenta de nuevo en un momento."
                )
        finally:
            log_stage_latency(request_id, "training_coach", started_at)
    elif route == "home":
        started_at = time.perf_counter()
        try:
            home_command = await rewrite_home_command(user_message, history)
        finally:
            log_stage_latency(request_id, "home_command_rewrite", started_at)

        started_at = time.perf_counter()
        try:
            response_text = await call_home_assistant(home_command, conversation_id)
        finally:
            log_stage_latency(request_id, "home_assistant", started_at)
    else:
        try:
            openai_messages = build_general_messages(user_message, history, facts)
            started_at = time.perf_counter()
            try:
                response_text = await call_openai(openai_messages)
            finally:
                log_stage_latency(request_id, "openai_response", started_at)
        except HTTPException as exc:
            print(f"personal-agent: general route failed: {exc.detail}")
            response_text = (
                "Lo siento, no pude procesar tu mensaje en este momento. "
                "Intenta de nuevo en un momento."
            )

    started_at = time.perf_counter()
    try:
        memory.log_message(conversation_id, "assistant", response_text, route=route)
    finally:
        log_stage_latency(request_id, "memory_store_assistant", started_at)

    # Fire-and-forget: never block the response on fact extraction.
    asyncio.create_task(
        remember_facts(conversation_id, user_message, response_text, request_id)
    )

    return {
        "id": f"chatcmpl-{uuid.uuid4()}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": "personal-agent",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": response_text},
                "finish_reason": "stop",
            }
        ],
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="0.0.0.0", port=int(os.getenv("PERSONAL_AGENT_PORT", "8101")))
