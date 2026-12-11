import asyncio
import unittest
from unittest.mock import patch

import app


class FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = "error"):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


class FakeAsyncClient:
    responses: list[FakeResponse] = []
    calls = 0
    last_kwargs: dict = {}

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def post(self, *args, **kwargs):
        type(self).calls += 1
        type(self).last_kwargs = kwargs
        return type(self).responses.pop(0)


class RouterTests(unittest.TestCase):
    def test_route_detection_prefers_training_before_home(self):
        self.assertEqual(app.detect_route("Apaga la luz después del entrenamiento"), "training")
        self.assertEqual(app.detect_route("enciende la luz del salón"), "home")
        self.assertEqual(app.detect_route("cuéntame un dato curioso"), "general")

    def test_call_openai_retries_transient_status(self):
        FakeAsyncClient.responses = [
            FakeResponse(429),
            FakeResponse(200, {"choices": [{"message": {"content": "ok"}}]}),
        ]
        FakeAsyncClient.calls = 0

        with (
            patch.object(app, "OPENAI_API_KEY", "test-key"),
            patch.object(app.httpx, "AsyncClient", FakeAsyncClient),
            patch.object(app.asyncio, "sleep", new=_no_sleep),
        ):
            result = asyncio.run(app.call_openai([{"role": "user", "content": "hello"}]))

        self.assertEqual(result, "ok")
        self.assertEqual(FakeAsyncClient.calls, 2)

    def test_call_openai_does_not_retry_client_errors(self):
        FakeAsyncClient.responses = [FakeResponse(400, text="bad request")]
        FakeAsyncClient.calls = 0

        with (
            patch.object(app, "OPENAI_API_KEY", "test-key"),
            patch.object(app.httpx, "AsyncClient", FakeAsyncClient),
            patch.object(app.asyncio, "sleep", new=_no_sleep),
        ):
            with self.assertRaises(app.HTTPException) as error:
                asyncio.run(app.call_openai([{"role": "user", "content": "hello"}]))

        self.assertEqual(error.exception.status_code, 400)
        self.assertEqual(FakeAsyncClient.calls, 1)

    def test_call_training_coach_forwards_configured_api_key(self):
        FakeAsyncClient.responses = [FakeResponse(200, {"reply": "ok"})]
        FakeAsyncClient.calls = 0
        FakeAsyncClient.last_kwargs = {}

        with (
            patch.object(app, "COACH_API_KEY", "coach-secret"),
            patch.object(app.httpx, "AsyncClient", FakeAsyncClient),
        ):
            result = asyncio.run(
                app.call_training_coach("training question", "conversation-1", [], [])
            )

        self.assertEqual(result, "ok")
        self.assertEqual(
            FakeAsyncClient.last_kwargs["headers"],
            {"Authorization": "Bearer coach-secret"},
        )

    def test_training_route_returns_and_logs_fallback_when_coach_fails(self):
        failures = [
            app.httpx.ConnectError("coach unavailable"),
            app.HTTPException(status_code=503, detail="coach returned an error"),
        ]

        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                request = app.Request(
                    {
                        "type": "http",
                        "headers": [],
                        "method": "POST",
                        "path": "/v1/chat/completions",
                        "query_string": b"",
                        "server": ("testserver", 80),
                        "client": ("testclient", 123),
                        "scheme": "http",
                        "state": {},
                    }
                )

                async def fail_call(*args, **kwargs):
                    raise failure

                with (
                    patch.object(app.memory, "get_recent_messages", return_value=[]),
                    patch.object(app.memory, "search_facts", return_value=[]),
                    patch.object(app.memory, "log_message") as log_message,
                    patch.object(app, "call_training_coach", new=fail_call),
                    patch.object(app.asyncio, "create_task", side_effect=lambda coro: coro.close()),
                ):
                    result = asyncio.run(
                        app.chat_completions(
                            {"messages": [{"role": "user", "content": "Ayuda con mi entrenamiento"}]},
                            request,
                        )
                    )

                reply = result["choices"][0]["message"]["content"]
                self.assertIn("no pude procesar tu mensaje", reply)
                self.assertEqual(
                    [call.args[1] for call in log_message.call_args_list],
                    ["user", "assistant"],
                )
                self.assertEqual(log_message.call_args_list[1].args[2], reply)


async def _no_sleep(_seconds):
    return None


if __name__ == "__main__":
    unittest.main()