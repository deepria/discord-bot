import asyncio
import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest

from rio_bot.ai.providers import (
    Gemini503FallbackClient,
    GeminiClient,
    ProviderAPIError,
    ProviderTimeoutError,
    _gemini_input,
    _gemini_rate_limit_delay,
    _GeminiResponses,
    _OpenRouterResponses,
    normalize_provider,
)


def test_gemini_rate_limit_accepts_http_date_and_skips_long_retry_info():
    retry_at = datetime.now(UTC) + timedelta(seconds=5)
    response = httpx.Response(429, headers={"Retry-After": format_datetime(retry_at)},
                              json={"error": {"code": "too_many_requests"}})
    delay = _gemini_rate_limit_delay(response)
    assert delay is not None and 3 <= delay <= 5
    response = httpx.Response(429, json={"error": {"details": [{
        "@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "60s",
    }]}})
    assert _gemini_rate_limit_delay(response) is None


@pytest.mark.asyncio
async def test_gemini_retry_wait_can_be_cancelled(monkeypatch):
    sleep = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr("rio_bot.ai.providers.asyncio.sleep", sleep)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, json={"error": {"code": "too_many_requests"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(asyncio.CancelledError):
            await _GeminiResponses(http).create(model="test", input="safe")
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("headers,details,delay", [
    ({}, [], 1.0),
    ({"Retry-After": "3"}, [], 3.0),
    ({}, [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "2.5s"}], 2.5),
    ({"Retry-After": "2"}, [{"@type": "type.googleapis.com/google.rpc.RetryInfo",
                              "retryDelay": "4s"}], 4.0),
    ({"Retry-After": "invalid"}, [{"retryDelay": "invalid"}], 1.0),
])
async def test_gemini_429_retries_same_request_once_after_delay(monkeypatch, headers, details, delay):
    requests = []
    sleep = AsyncMock()
    monkeypatch.setattr("rio_bot.ai.providers.asyncio.sleep", sleep)

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(429, headers=headers, json={"error": {
                "code": "too_many_requests", "message": "temporary", "details": details,
            }})
        return httpx.Response(200, json={"status": "completed", "steps": [
            {"type": "model_output", "content": [{"type": "text", "text": "success"}]},
        ]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await _GeminiResponses(http).create(model="test", input="safe", store=False)
    assert result.output_text == "success"
    assert len(requests) == 2 and requests[0] == requests[1]
    sleep.assert_awaited_once_with(delay)


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code,headers,expected_calls", [
    (429, "too_many_requests", {}, 2),
    (429, "quota_exceeded", {}, 1),
    (429, "too_many_requests", {"Retry-After": "60"}, 1),
    (400, "invalid_request", {}, 1),
    (401, "authentication", {}, 1),
    (403, "permission_denied", {}, 1),
    (503, "service_unavailable", {}, 1),
])
async def test_gemini_429_is_bounded_and_does_not_retry_terminal_errors(
    monkeypatch, status, code, headers, expected_calls,
):
    sleep = AsyncMock()
    monkeypatch.setattr("rio_bot.ai.providers.asyncio.sleep", sleep)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, headers=headers, json={"error": {"code": code}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(ProviderAPIError) as caught:
            await _GeminiResponses(http).create(model="test", input="safe")
    assert caught.value.status_code == status
    assert len(calls) == expected_calls
    assert sleep.await_count == expected_calls - 1


def test_gemini_client_defaults_to_an_8_second_timeout():
    client = GeminiClient("key")
    try:
        assert client._http.timeout.read == 8
    finally:
        asyncio.run(client.close())


@pytest.mark.asyncio
async def test_gemini_503_uses_tier1_once_with_fallback_model():
    primary = NS(responses=NS(create=AsyncMock(side_effect=ProviderAPIError("gemini", 503))),
                 close=AsyncMock())
    response = NS(status="completed")
    fallback = NS(responses=NS(create=AsyncMock(return_value=response)), close=AsyncMock())
    client = Gemini503FallbackClient(primary, fallback, "gemini-tier1")

    actual = await client.responses.create(model="gemini-free", input="safe")

    assert actual is response
    assert fallback.responses.create.await_args.kwargs["model"] == "gemini-tier1"
    assert actual._rio_fallback == {"provider": "gemini", "model": "gemini-tier1", "reason": "http_503"}


@pytest.mark.asyncio
async def test_gemini_timeout_uses_tier1_once_with_fallback_model():
    primary = NS(
        responses=NS(create=AsyncMock(side_effect=ProviderTimeoutError(
            "gemini", httpx.ReadTimeout("timed out")
        ))),
        close=AsyncMock(),
    )
    response = NS(status="completed")
    fallback = NS(responses=NS(create=AsyncMock(return_value=response)), close=AsyncMock())
    client = Gemini503FallbackClient(primary, fallback, "gemini-tier1")

    actual = await client.responses.create(model="gemini-free", input="safe")

    assert actual is response
    assert fallback.responses.create.await_args.kwargs["model"] == "gemini-tier1"
    assert actual._rio_fallback == {
        "provider": "gemini", "model": "gemini-tier1", "reason": "read_timeout"
    }


@pytest.mark.asyncio
async def test_gemini_read_timeout_keeps_safe_phase():
    async def handler(_request: httpx.Request):
        raise httpx.ReadTimeout("timed out")

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ProviderTimeoutError) as caught:
            await _GeminiResponses(http).create(model="gemini-test", instructions="x", input="x")
    finally:
        await http.aclose()

    assert caught.value.provider == "gemini"
    assert caught.value.timeout_phase == "read"


def test_normalize_provider():
    assert normalize_provider(" Gemini ") == "gemini"
    assert normalize_provider("OPENAI") == "openai"
    assert normalize_provider("openrouter") == "openrouter"
    with pytest.raises(ValueError, match="ollama"):
        normalize_provider("ollama")


def test_gemini_input_preserves_conversation_roles():
    value = _gemini_input([
        {"role": "user", "content": "첫 질문"},
        {"role": "assistant", "content": "첫 답변"},
        {"role": "user", "content": "다음 질문"},
    ])
    assert [step["type"] for step in value] == ["user_input", "model_output", "user_input"]
    assert value[1]["content"][0]["text"] == "첫 답변"


@pytest.mark.asyncio
async def test_gemini_translates_search_and_normalizes_response():
    seen = {}

    async def handler(request: httpx.Request):
        seen["json"] = __import__("json").loads(request.content)
        return httpx.Response(200, json={
            "status": "completed",
            "steps": [
                {"type": "google_search_call", "arguments": {"queries": ["test"]}},
                {"type": "model_output", "content": [{
                    "type": "text",
                    "text": "검색 결과야.",
                    "annotations": [{
                        "type": "url_citation",
                        "url": "https://example.com/source",
                        "title": "Example",
                    }],
                }]},
            ],
            "usage": {
                "total_input_tokens": 10,
                "total_output_tokens": 5,
                "total_thought_tokens": 2,
                "total_cached_tokens": 1,
                "total_tokens": 17,
            },
        })

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        response = await _GeminiResponses(http).create(
            model="gemini-test",
            instructions="system",
            input=[{"role": "user", "content": "질문"}],
            max_output_tokens=200,
            store=False,
            tools=[{"type": "web_search", "search_context_size": "low"}],
            tool_choice="required",
        )
    finally:
        await http.aclose()

    payload = seen["json"]
    assert payload["system_instruction"].startswith("system")
    assert "외부 확인이 필수" in payload["system_instruction"]
    assert payload["tools"] == [{"type": "google_search", "search_types": ["web_search"]}]
    assert payload["generation_config"]["tool_choice"] == "auto"
    assert payload["generation_config"]["thinking_level"] == "low"
    assert payload["generation_config"]["max_output_tokens"] == 4096
    assert response.status == "completed"
    assert "example.com/source" in response.output_text
    assert response.usage.total_tokens == 17
    assert [item.type for item in response.output].count("web_search_call") == 1


@pytest.mark.asyncio
async def test_gemini_translates_json_schema_text_format():
    seen = {}

    async def handler(request: httpx.Request):
        seen["json"] = __import__("json").loads(request.content)
        return httpx.Response(200, json={
            "status": "completed",
            "steps": [{"type": "model_output", "content": [{"type": "text", "text": "{\"items\":[]}"}]}],
            "usage": {},
        })

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await _GeminiResponses(http).create(
            model="gemini-test", input="input", store=False,
            text={"format": {"type": "json_schema", "name": "test", "strict": True,
                             "schema": {"type": "object", "properties": {}}}},
        )
    finally:
        await http.aclose()

    assert seen["json"]["response_format"] == {
        "type": "text", "mime_type": "application/json",
        "schema": {"type": "object", "properties": {}},
    }


@pytest.mark.asyncio
async def test_gemini_retries_tool_call_overflow_once():
    payloads = []

    async def handler(request: httpx.Request):
        payloads.append(__import__("json").loads(request.content))
        if len(payloads) == 1:
            return httpx.Response(400, json={
                "error": {
                    "code": "Model generated function call(s).",
                    "message": (
                        "Model generated too many tool calls. Please retry the request. "
                        "If the issue persists, include this error message in the retry prompt."
                    ),
                }
            })
        return httpx.Response(200, json={
            "status": "completed",
            "steps": [{
                "type": "model_output",
                "content": [{"type": "text", "text": "재시도 성공"}],
            }],
            "usage": {},
        })

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        response = await _GeminiResponses(http).create(
            model="gemini-test",
            instructions="system",
            input="질문",
            tools=[{"type": "web_search", "search_context_size": "low"}],
            tool_choice="required",
        )
    finally:
        await http.aclose()

    assert len(payloads) == 2
    assert payloads[0]["generation_config"]["tool_choice"] == "auto"
    assert payloads[1]["generation_config"]["tool_choice"] == "auto"
    assert "too many tool calls" in payloads[1]["system_instruction"]
    assert "최대 1회" in payloads[1]["system_instruction"]
    assert response.output_text == "재시도 성공"


@pytest.mark.asyncio
async def test_gemini_custom_reasoning_budget_is_forwarded():
    seen = {}

    async def handler(request: httpx.Request):
        seen["json"] = __import__("json").loads(request.content)
        return httpx.Response(200, json={
            "status": "incomplete",
            "steps": [],
            "errors": [{"code": "budget_exceeded", "message": "limit"}],
            "usage": {"total_thought_tokens": 2048, "total_tokens": 2048},
        })

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        response = await _GeminiResponses(
            http, thinking_level="minimal", total_output_tokens=2048,
        ).create(model="gemini-test", input="hello", max_output_tokens=200, store=False)
    finally:
        await http.aclose()

    config = seen["json"]["generation_config"]
    assert config["thinking_level"] == "minimal"
    assert config["max_output_tokens"] == 2048
    assert response.status == "incomplete"
    assert response.usage.output_tokens is None
    assert response.usage.output_tokens_details.reasoning_tokens == 2048
    assert response._rio_error_codes == ["budget_exceeded"]


@pytest.mark.asyncio
async def test_gemini_http_error_exposes_safe_diagnostics():
    async def handler(request: httpx.Request):
        return httpx.Response(400, json={
            "error": {
                "code": 400,
                "status": "INVALID_ARGUMENT",
                "message": "generation_config.foo is not supported",
            }
        })

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ProviderAPIError) as caught:
            await _GeminiResponses(http).create(
                model="gemini-test", input="secret prompt", max_output_tokens=200, store=False,
            )
    finally:
        await http.aclose()

    error = caught.value
    assert error.provider == "gemini"
    assert error.status_code == 400
    assert error.error_code == "INVALID_ARGUMENT"
    assert error.error_message == "generation_config.foo is not supported"
    assert "secret prompt" not in error.safe_diagnostic


@pytest.mark.asyncio
async def test_openrouter_translates_search_to_web_plugin():
    response = NS(status="completed", output_text="ok", output=[], usage=None)
    create = AsyncMock(return_value=response)
    proxy = _OpenRouterResponses(NS(create=create))

    result = await proxy.create(
        model="anthropic/test",
        input="hello",
        tools=[{"type": "web_search", "search_context_size": "low"}],
        tool_choice="required",
    )

    assert result is response
    kwargs = create.await_args.kwargs
    assert "tools" not in kwargs
    assert "tool_choice" not in kwargs
    assert kwargs["extra_body"]["plugins"] == [{"id": "web", "max_results": 3}]
