"""gatelane tracing：預設不送內容、未設定時不送、失敗不影響呼叫者。"""

import asyncio
import json

import pytest

from src.services.llm import gatelane_tracer as gt

PRIVATE = "私人日記：今天心情低落 sk-SYNTHETIC-999"


def _kwargs(**over):
    base = dict(
        context="encouragement",
        user_id="42",
        backend_name="openai",
        model_name="gpt-4o",
        usage={"input_tokens": 120, "output_tokens": 30, "finish_reason": "stop"},
        cost=0.0012,
        start_ts=1_765_000_000.0,
        end_ts=1_765_000_001.5,
        status="success",
        error_type=None,
        prompt=PRIVATE,
        output=PRIVATE,
    )
    base.update(over)
    return base


def test_batch_has_usage_cost_and_timing_but_no_content_by_default():
    payload = gt.build_batch(
        environment="production", capture_content=False, **_kwargs()
    )
    text = json.dumps(payload, ensure_ascii=False)
    assert "私人日記" not in text and "sk-SYNTHETIC" not in text
    trace, gen = (e["body"] for e in payload["batch"])
    assert trace["name"] == "encouragement" and trace["userId"] == "42"
    assert trace["environment"] == "production"
    assert gen["traceId"] == trace["id"] and gen["model"] == "gpt-4o"
    assert gen["usage"] == {"input": 120, "output": 30, "unit": "TOKENS"}
    assert gen["costDetails"] == {"total": 0.0012}
    assert gen["startTime"].endswith("Z") and gen["endTime"] > gen["startTime"]
    assert gen["metadata"]["prompt_chars"] == len(PRIVATE)


def test_errors_send_only_the_exception_type():
    payload = gt.build_batch(
        environment="development",
        capture_content=False,
        **_kwargs(status="error", error_type="AuthenticationError", output=""),
    )
    gen = payload["batch"][1]["body"]
    assert gen["level"] == "ERROR" and gen["statusMessage"] == "AuthenticationError"


def test_content_is_opt_in_and_clipped():
    long_prompt = "x" * (gt.MAX_CONTENT_CHARS + 50)
    payload = gt.build_batch(
        environment="development", capture_content=True, **_kwargs(prompt=long_prompt)
    )
    gen = payload["batch"][1]["body"]
    assert len(gen["input"]) == gt.MAX_CONTENT_CHARS + 1 and gen["output"] == PRIVATE


@pytest.fixture
def sent(monkeypatch):
    calls = []

    async def fake_post(settings, payload):
        calls.append(payload)

    monkeypatch.setattr(gt, "_post", fake_post)
    return calls


def _settings(monkeypatch, **values):
    monkeypatch.setattr(
        gt, "get_gatelane_settings", lambda: gt.GatelaneSettings(**values)
    )


def test_disabled_without_credentials(monkeypatch, sent):
    _settings(monkeypatch, host="", public_key="", secret_key="")

    async def run():
        gt.trace_generation(**_kwargs())
        await gt.flush()

    asyncio.run(run())
    assert sent == []


def test_sends_in_background_when_configured(monkeypatch, sent):
    _settings(monkeypatch, host="https://gl.example", public_key="pk", secret_key="sk")

    async def run():
        gt.trace_generation(**_kwargs())
        await gt.flush()

    asyncio.run(run())
    assert len(sent) == 1 and sent[0]["batch"][1]["body"]["model"] == "gpt-4o"


def test_failures_never_reach_the_caller(monkeypatch):
    _settings(monkeypatch, host="https://gl.example", public_key="pk", secret_key="sk")

    def boom(**_):
        raise ValueError("bad usage")

    monkeypatch.setattr(gt, "build_batch", boom)

    async def run():
        gt.trace_generation(**_kwargs())

    asyncio.run(run())
    gt.trace_generation(**_kwargs())  # 沒有 event loop 也不丟錯


def test_post_swallows_network_errors(monkeypatch):
    class Boom:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            raise OSError("down")

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(gt.httpx, "AsyncClient", Boom)
    settings = gt.GatelaneSettings(
        host="https://gl.example", public_key="pk", secret_key="sk"
    )
    asyncio.run(gt._post(settings, {"batch": []}))


def test_unknown_cost_is_left_for_gatelane_to_infer():
    payload = gt.build_batch(
        environment="production", capture_content=False, **_kwargs(cost=0.0)
    )
    assert "costDetails" not in payload["batch"][1]["body"]
