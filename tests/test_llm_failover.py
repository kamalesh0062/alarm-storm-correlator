"""LLM failover: an overloaded primary model is skipped for a cooldown (no network calls)."""

from __future__ import annotations

import pytest
from langchain_core.runnables import RunnableLambda

import config
from common import llm


class _Fake:
    def __init__(self, name: str, calls: list, fail: Exception | None = None) -> None:
        self.name, self.calls, self.fail = name, calls, fail

    def with_structured_output(self, schema, method=None):
        def run(_inp):
            self.calls.append(self.name)
            if self.fail:
                raise self.fail
            return {"model": self.name}
        return RunnableLambda(run)


@pytest.fixture
def fakes(monkeypatch):
    llm.reset_failover()
    calls: list[str] = []
    state = {"primary_error": None}
    monkeypatch.setattr(config, "MODEL", "primary-m")
    monkeypatch.setattr(config, "LLM_FALLBACK_MODEL", "fallback-m")

    def fake_get_llm(model=None):
        name = model or config.MODEL
        return _Fake(name, calls, state["primary_error"] if name == "primary-m" else None)

    monkeypatch.setattr(llm, "get_llm", fake_get_llm)
    yield calls, state
    llm.reset_failover()


def test_primary_used_when_healthy(fakes):
    calls, _ = fakes
    assert llm.get_structured_llm(dict).invoke("x") == {"model": "primary-m"}
    assert calls == ["primary-m"]
    assert not llm.primary_cooling_down()


def test_overload_triggers_cooldown_and_skips_primary(fakes):
    calls, state = fakes
    state["primary_error"] = RuntimeError("503 UNAVAILABLE: model is experiencing high demand")
    assert llm.get_structured_llm(dict).invoke("x") == {"model": "fallback-m"}
    assert llm.primary_cooling_down()
    assert "fallback" in llm.describe()
    calls.clear()
    assert llm.get_structured_llm(dict).invoke("y") == {"model": "fallback-m"}
    assert calls == ["fallback-m"]  # primary not even tried during the cooldown


def test_other_error_falls_back_without_cooldown(fakes):
    calls, state = fakes
    state["primary_error"] = ValueError("bad schema")
    assert llm.get_structured_llm(dict).invoke("x") == {"model": "fallback-m"}
    assert not llm.primary_cooling_down()


def test_gateway_timeout_counts_as_overload(fakes):
    calls, state = fakes
    state["primary_error"] = RuntimeError("504 DEADLINE_EXCEEDED. Deadline expired before operation could complete.")
    assert llm.get_structured_llm(dict).invoke("x") == {"model": "fallback-m"}
    assert llm.primary_cooling_down()
