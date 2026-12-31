"""Terra uses stateless Responses with compatible reasoning and tool messages."""

import json
from unittest.mock import patch

import httpx
import pytest
from langchain_core.messages import HumanMessage, ToolMessage
from langchain_openai import ChatOpenAI

from artemis.llm.router import ModelEndpoint, ModelFactory, ModelProvider

PRIMARY = "openai/gpt-6.1-terra--fast"
BACKUP = "google/gemini-4-helium"


@pytest.mark.parametrize(
    "model",
    ["gpt-6.1-terra", "openai-apikey/gpt-6.1-terra", PRIMARY, "openai-apikey/gpt-6.1-terra--fast"],
)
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
    assert client.max_retries == 0
    assert client.temperature == (0.0 if effort == "none" else None)


def test_gemini_proxy_fallback_keeps_chat_completions():
    client = ModelFactory.create_model(
        ModelEndpoint(
            provider=ModelProvider.OPENAI,
            model_name="google/gemini-4-helium",
            api_key="unit-test-only",
        )
    )
    assert client.use_responses_api is None
    assert client.temperature == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [PRIMARY, "openai-apikey/gpt-6.1-terra--fast"])
async def test_terra_tool_round_trip_uses_responses_wire_protocol(route):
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
                        model_name=route,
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
        assert body["model"] == route
        assert body["reasoning"]["effort"] == "medium"
        assert body["store"] is False
        assert "temperature" not in body
    assert any(item.get("type") == "function_call_output" for item in requests[1][1]["input"])


def test_effective_configuration_pairs_terra_routes():
    from artemis.config.llm import get_default_llm_config

    config = get_default_llm_config()
    roles = config.model_dump()
    roles.update(roles.pop("utils"))
    for name, role in roles.items():
        if role is None:
            continue
        assert role["model"] == PRIMARY
        assert role["fallback"]["model"] == BACKUP
        assert role["provider"] == role["fallback"]["provider"] == "openai"
        effort = "low" if name == "hopper" else "max"
        assert role["reasoning_effort"] == effort
        assert role["fallback"]["reasoning_effort"] == ("medium" if name == "hopper" else "high")


def test_disabled_fallback_does_not_construct_a_model():
    from types import SimpleNamespace

    from artemis.config.llm import (
        LLMConfig,
        _expand_default_into_nodes,
        get_config_path,
        load_jsonc,
    )
    from artemis.services.llm import get_llm

    with get_config_path("artemis.jsonc").open(encoding="utf-8") as source:
        raw = load_jsonc(source)
    del raw["default"]["fallback"]
    ctx = SimpleNamespace(llm_config=LLMConfig(**_expand_default_into_nodes(raw)))
    with patch("artemis.services.llm.ModelFactory.get_model") as factory:
        assert get_llm(ctx, name="operator", use_fallback=True) is None
        assert get_llm(ctx, name="planner", use_fallback=True) is None
        assert get_llm(ctx, name="hopper", is_utils=True, use_fallback=True) is None
    factory.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["medium", "max"])
@pytest.mark.parametrize("failure", ["authentication", "quota_exhausted"])
async def test_terra_failover_uses_same_tools_and_skips_rejected_route_for_task(effort, failure):
    from langchain_core.messages import AIMessageChunk
    from openai import APIError, AuthenticationError

    from artemis.config.llm import get_default_llm_config
    from artemis.context import ArtemisContext
    from artemis.services.llm import acomplete_operator, get_llm

    request = httpx.Request("POST", "http://test/v1/responses")
    if failure == "authentication":
        error = AuthenticationError(
            "expired",
            response=httpx.Response(401, request=request),
            body={"code": "expired_secret_key"},
        )
    else:
        error = APIError("empty balance", request, body={"code": "credit_balance_exhausted"})
    calls = []
    messages = [HumanMessage(content="Read orientation")]
    tools = [{"name": "report_task_status"}]

    class Fake:
        def __init__(self, endpoint):
            self.endpoint = endpoint

        def with_config(self, **kwargs):
            return self

        def bind_tools(self, selected):
            assert selected == tools
            return self

        async def astream(self, transcript):
            assert transcript is messages
            calls.append((self.endpoint.model_name, self.endpoint.reasoning_effort))
            if self.endpoint.model_name == PRIMARY:
                raise error
            yield AIMessageChunk(content="portrait")

    with (
        patch.object(ModelFactory, "get_model", side_effect=Fake),
        patch("artemis.services.llm._record_llm_event") as record_event,
    ):
        for _ in range(2):
            ctx = ArtemisContext.model_construct(llm_config=get_default_llm_config())
            model = get_llm(ctx, "operator", reasoning_effort=effort)
            for _ in range(2):
                result = await acomplete_operator(ctx, model, tools, messages)
                assert result.content == "portrait"
            assert ctx._unavailable_llm_routes[PRIMARY].category == failure
    backup_effort = "high" if effort == "max" else "medium"
    assert calls == [(PRIMARY, effort), (BACKUP, backup_effort), (BACKUP, backup_effort)] * 2
    assert [c.args[0] for c in record_event.call_args_list].count("llm_fallback") == 2


@pytest.mark.asyncio
async def test_checker_and_raw_summaries_share_rejection_without_changing_effort():
    from openai import RateLimitError

    from artemis.agents.flash.summarizer import VisualStepSummarizer
    from artemis.config.llm import get_default_llm_config
    from artemis.context import ArtemisContext
    from artemis.memory.chunking import StepCapsuleLens
    from artemis.services.llm import get_llm

    ctx = ArtemisContext.model_construct(llm_config=get_default_llm_config())
    calls = []
    schema = {"type": "object", "properties": {}}

    class Fake:
        def __init__(self, endpoint):
            self.endpoint = endpoint
            self.schema = None

        def with_config(self, **kwargs):
            return self

        def with_structured_output(self, output_schema):
            self.schema = output_schema
            return self

        async def ainvoke(self, messages):
            calls.append((self.endpoint.model_name, self.endpoint.reasoning_effort, self.schema))
            if self.endpoint.model_name == PRIMARY:
                raise RateLimitError(
                    "quota",
                    response=httpx.Response(429, request=httpx.Request("POST", "http://test")),
                    body={"error": {"code": "insufficient_quota"}},
                )
            return HumanMessage(content="portrait")

    with patch.object(ModelFactory, "get_model", side_effect=Fake):
        checker = get_llm(ctx, "checker").with_structured_output(schema)
        assert (await checker.ainvoke([])).content == "portrait"
        visual = VisualStepSummarizer(ctx, model_name=PRIMARY, reasoning_effort="medium")
        response, route = await visual._request_summary([])
        assert route == BACKUP and response.content == "portrait"
        capsule = StepCapsuleLens(
            PRIMARY, ctx=ctx, fallback_model_name=BACKUP, reasoning_effort="medium"
        )
        with patch.object(capsule, "build_messages", return_value=[]):
            await capsule.render(1, {})
    assert calls == [
        (PRIMARY, "max", schema),
        (BACKUP, "high", schema),
        (BACKUP, "medium", None),
        (BACKUP, "medium", None),
    ]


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
    from artemis.llm.reliability import LLMExhaustedError
    from artemis.services import llm as service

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
    ctx = SimpleNamespace(llm_config=get_default_llm_config().model_copy(deep=True))
    ctx.llm_config.operator.fallback = None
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
