"""Tests for the model settings and the Gemini fallback."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from google.genai import errors

from src import gemini_client
from src.gemini_client import generate_json
from src.models import DEFAULTS, model_for


@pytest.fixture(autouse=True)
def no_settings(monkeypatch):
    for step in DEFAULTS:
        monkeypatch.delenv(f"MODEL_{step.upper()}", raising=False)


def test_each_step_has_its_own_setting(monkeypatch):
    monkeypatch.setenv("MODEL_COPY", "gemini-4-neon")
    monkeypatch.setenv("MODEL_PROMPTS", "")   # an unset GitHub variable arrives as ""
    assert model_for("copy") == "gemini-4-neon"
    assert model_for("prompts") == DEFAULTS["prompts"]


def test_unsupported_model_stops_before_spending(monkeypatch):
    monkeypatch.setenv("MODEL_COPY", "gpt-6.3-astra")
    with pytest.raises(SystemExit, match="not supported"):
        model_for("copy")


class FakeGemini:
    def __init__(self, replies):
        self.replies, self.asked = replies, []
        self.models = SimpleNamespace(generate_content=self._answer)

    def _answer(self, *, model, contents, config):
        self.asked.append((model, config))
        reply = self.replies[model]
        if isinstance(reply, int):
            raise errors.APIError(reply, {"error": {"code": reply, "status": "X", "message": "m"}})
        return SimpleNamespace(text=reply)


def test_chosen_model_answers():
    client = FakeGemini({"gemini-4-carbon": '{"a": 1}'})
    assert generate_json(client, "p", model="gemini-4-carbon", schema={"type": "OBJECT"}) == {"a": 1}
    (_, config), = client.asked
    assert config.thinking_config.thinking_level.value == "HIGH" and config.response_schema


@pytest.mark.parametrize("code", [402, 403, 404, 429])
def test_falls_back_with_a_warning(capsys, code):
    client = FakeGemini({"gemini-4-carbon": code, "gemini-3.8-flash": "[]"})
    assert generate_json(client, "p", model="gemini-4-carbon") == []
    assert "::warning::gemini-4-carbon was not available" in capsys.readouterr().out


def test_retries_an_overloaded_model_first(monkeypatch):
    monkeypatch.setattr(gemini_client.time, "sleep", lambda s: None)
    client = FakeGemini({"gemini-4-carbon": 503, "gemini-3.8-flash": "[]"})
    generate_json(client, "p", model="gemini-4-carbon")
    assert [m for m, _ in client.asked] == ["gemini-4-carbon"] * 3 + ["gemini-3.8-flash"]


def test_bad_request_is_not_hidden():
    with pytest.raises(errors.APIError):
        generate_json(FakeGemini({"gemini-4-carbon": 400}), "p", model="gemini-4-carbon")
