"""Terra uses stateless Responses with compatible reasoning and tool messages."""

import json
from unittest.mock import patch

import httpx
import pytest
from langchain_core.messages import HumanMessage, ToolMessage
from langchain_openai import ChatOpenAI

from artemis.llm.router import ModelEndpoint, ModelFactory, ModelProvider


@pytest.mark.parametrize("model", ["gpt-6.1-terra", "openai-apikey/gpt-6.1-terra"])
@pytest.mark.parametrize("effort", [None, "none", "medium", "max"])
def test_terra_client_uses_responses_and_compatible_sampling(model, effort):
    client = ModelFactory.create_model(
        ModelEndpoint(
            provider=ModelProvider.OPENAI,
            model_name=model,
            api_key="unit-test-only",
            reasoning_effort=effort,
        )
    )
    assert client.use_responses_api is True
    assert client.store is False
    assert client.temperature == (0.0 if effort == "none" else None)


def test_gemini_proxy_fallback_keeps_chat_completions():
    client = ModelFactory.create_model(
        ModelEndpoint(
            provider=ModelProvider.OPENAI,
            model_name="google-antigravity/gemini-3.8-flash",
            api_key="unit-test-only",
        )
    )
    assert client.use_responses_api is None
    assert client.temperature == 0.0


@pytest.mark.asyncio
async def test_terra_tool_round_trip_uses_responses_wire_protocol():
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append((request.url.path, body))
        output = (
            [
                {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "read_phone_info",
                    "arguments": "{}",
                    "status": "completed",
                }
            ]
            if len(requests) == 1
            else [
                {
                    "type": "message",
                    "id": "msg_1",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "Verified", "annotations": []}],
                }
            ]
        )
        return httpx.Response(
            200,
            json={
                "id": "resp_" + str(len(requests)),
                "object": "response",
                "created_at": 1,
                "model": "gpt-6.1-terra",
                "status": "completed",
                "output": output,
                "usage": {"input_tokens": 2, "output_tokens": 2, "total_tokens": 4},
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as async_http:
        with httpx.Client(transport=transport) as sync_http:

            def construct(**kwargs):
                return ChatOpenAI(**kwargs, http_async_client=async_http, http_client=sync_http)

            with patch("langchain_openai.ChatOpenAI", side_effect=construct):
                client = ModelFactory.create_model(
                    ModelEndpoint(
                        provider=ModelProvider.OPENAI,
                        model_name="openai-apikey/gpt-6.1-terra",
                        api_key="unit-test-only",
                        api_base="http://test/v1",
                        reasoning_effort="medium",
                    )
                )
            tools = [
                {
                    "type": "function",
                    "function": {
                        "name": "read_phone_info",
                        "description": "Read phone model",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ]
            bound = client.bind_tools(tools)
            messages = [HumanMessage(content="Read the phone model")]
            response = await bound.ainvoke(messages)
            assert response.tool_calls[0]["name"] == "read_phone_info"
            final = await bound.ainvoke(
                [*messages, response, ToolMessage(content="TECNO CO7", tool_call_id="call_1")]
            )
            assert "Verified" in str(final.content)
    assert len(requests) == 2
    for path, body in requests:
        assert path == "/v1/responses"
        assert body["model"] == "openai-apikey/gpt-6.1-terra"
        assert body["reasoning"]["effort"] == "medium"
        assert body["store"] is False
        assert "temperature" not in body
    assert any(item.get("type") == "function_call_output" for item in requests[1][1]["input"])


def test_effective_configuration_has_no_fallback_models():
    from artemis.config.llm import get_default_llm_config

    config = get_default_llm_config()
    for name, value in config.model_dump().items():
        if name == "utils":
            for role in value.values():
                if role is not None:
                    assert role["fallback"] is None
        elif isinstance(value, dict):
            assert value["fallback"] is None
    for name in (
        "operator",
        "planner",
        "summarizer",
        "checker",
        "planner_validation",
        "validator_pixel_safety_net",
    ):
        assert config.get_agent(name).model == "openai-apikey/gpt-6.1-terra"


def test_disabled_fallback_does_not_construct_a_model():
    from types import SimpleNamespace
    from artemis.config.llm import get_default_llm_config
    from artemis.services.llm import get_llm

    ctx = SimpleNamespace(llm_config=get_default_llm_config())
    with patch("artemis.services.llm.ModelFactory.get_model") as factory:
        assert get_llm(ctx, name="operator", use_fallback=True) is None
        assert get_llm(ctx, name="planner", use_fallback=True) is None
        assert get_llm(ctx, name="hopper", is_utils=True, use_fallback=True) is None
    factory.assert_not_called()


def test_flash_initialization_error_cannot_switch_to_google():
    from artemis.agents.flash.runner import FlashRunner

    runner = FlashRunner.__new__(FlashRunner)
    runner.ctx = object()
    with (
        patch(
            "artemis.agents.flash.runner.get_llm", side_effect=RuntimeError("bad primary config")
        ),
        patch("artemis.services.llm.get_google_llm") as google,
    ):
        with pytest.raises(RuntimeError, match="bad primary config"):
            runner._init_llm()
    google.assert_not_called()


@pytest.mark.asyncio
async def test_single_model_503_fails_without_fallback_or_global_pause(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from openai import InternalServerError
    from artemis.config.llm import get_default_llm_config
    from artemis.services import llm as service
    from artemis.llm.reliability import LLMExhaustedError

    service._ENDPOINT_BREAKER._states.clear()
    pause = tmp_path / "pause"
    monkeypatch.setattr(service, "PAUSE_FILE", pause)
    monkeypatch.setattr(
        service,
        "retry_policy_for",
        lambda category: SimpleNamespace(max_attempts=2, delay_for=lambda attempt: 0),
    )
    attempts = []

    class Broken:
        def bind_tools(self, *args, **kwargs):
            return self

        async def astream(self, messages):
            attempts.append("terra")
            raise InternalServerError(
                "503 unavailable",
                response=httpx.Response(
                    503, request=httpx.Request("POST", "http://test/v1/responses")
                ),
                body=None,
            )
            yield

    primary = service.RobustChatModelWrapper(
        Broken(),
        endpoint=ModelEndpoint(
            provider=ModelProvider.OPENAI, model_name="openai-apikey/gpt-6.1-terra"
        ),
    )
    ctx = SimpleNamespace(llm_config=get_default_llm_config())
    with patch("artemis.services.llm.ModelFactory.get_model") as factory:
        with pytest.raises(LLMExhaustedError):
            await service.acomplete_operator(
                ctx, primary, [], [HumanMessage(content="Navigate settings")]
            )
    assert attempts == ["terra", "terra"]
    factory.assert_not_called()
    assert not pause.exists()
    service._ENDPOINT_BREAKER._states.clear()


@pytest.mark.asyncio
async def test_hopper_works_with_an_omitted_fallback():
    from importlib import import_module
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    module = import_module("third_party.mobile_use.agents.hopper.hopper")
    answer = module.HopperOutput(
        found=True, output="com.android.settings", reason="matched settings"
    )
    structured = SimpleNamespace(ainvoke=AsyncMock(return_value=answer))
    primary = Mock()
    primary.with_structured_output.return_value = structured
    with patch.object(module, "get_llm", side_effect=[primary, None]):
        function = getattr(module.hopper, "__wrapped__", module.hopper)
        result = await function(
            SimpleNamespace(data_engine=None), "Find settings", "com.android.settings"
        )
    assert result.found and result.output == "com.android.settings"
    structured.ainvoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_outputter_works_with_an_omitted_fallback():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from langchain_core.messages import AIMessage
    from artemis.agents.outputter.outputter import _run_react_loop

    primary = SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content="Verified")))
    result = await _run_react_loop(None, [HumanMessage(content="Summarize")], primary, None)
    assert result == "Verified"
    primary.ainvoke.assert_awaited_once()
