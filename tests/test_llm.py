from __future__ import annotations

import json

import pytest

from tests.fakes import FakeChat, triage_json
from veille.llm import LLM, LLMNotConfiguredError, OpenAICompatibleClient, build_llm
from veille.settings import Settings
from veille.triage import Triage


async def test_valid_json_is_parsed_in_one_call() -> None:
    llm = LLM(FakeChat(triage_json(4)))
    result = await llm.json("m", "sys", "user", Triage)
    assert result is not None and result.importance == 4
    assert llm.calls == 1


async def test_invalid_json_gets_one_retry_with_the_error() -> None:
    chat = FakeChat("pas du json", triage_json(2))
    llm = LLM(chat)
    result = await llm.json("m", "sys", "user", Triage)
    assert result is not None and result.importance == 2
    assert llm.calls == 2
    retry_messages = chat.requests[1][1]
    assert retry_messages[-2] == {"role": "assistant", "content": "pas du json"}
    assert "n'est pas valide" in retry_messages[-1]["content"]


async def test_still_invalid_after_retry_returns_none() -> None:
    out_of_range = triage_json(9)  # importance hors de 1..5 : refusée par pydantic
    llm = LLM(FakeChat("{}", out_of_range))
    assert await llm.json("m", "sys", "user", Triage) is None
    assert llm.calls == 2


def test_build_llm_requires_configuration() -> None:
    with pytest.raises(LLMNotConfiguredError):
        build_llm(Settings())


async def test_openai_compatible_client_sends_json_mode_request() -> None:
    """Le vrai client, contre un endpoint simulé (format OpenAI, comme Groq).

    Le SDK openai s'appuie sur httpx2 (et non httpx) : on lui passe un transport simulé.
    """
    import httpx2

    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200,
            json={
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": '{"ok": true}'},
                    }
                ],
            },
        )

    http_client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    client = OpenAICompatibleClient(
        "https://api.example.com/openai/v1", "gsk_test", max_retries=0, http_client=http_client
    )
    text = await client.chat("llama-test", [{"role": "user", "content": "JSON"}], json_mode=True)

    assert text == '{"ok": true}'
    (request,) = requests
    assert str(request.url) == "https://api.example.com/openai/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer gsk_test"
    body = json.loads(request.content)
    assert body["model"] == "llama-test"
    assert body["response_format"] == {"type": "json_object"}
    assert body["temperature"] == 0
    assert "tools" not in body  # le LLM n'a aucun outil
