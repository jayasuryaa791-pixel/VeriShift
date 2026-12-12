
import json

import pytest

from app.services import translator
from app.services.translator import TranslationError, translate_source


VALID_RESPONSE = {
    "schema_version": "1.0",
    "python_source": "print('Hello')",
    "rules": [],
    "mappings": [],
    "variables": [],
    "assumptions": [],
    "unsupported": [],
    "uncertain": [],
}


class FakeModels:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error

    def generate_content(self, **kwargs):
        if self.error:
            raise self.error
        return self.response


class FakeClient:
    def __init__(self, api_key, response=None, error=None):
        self.api_key = api_key
        self.models = FakeModels(response, error)


def test_translate_source_success(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL", "test-model")

    response = type(
        "FakeResponse",
        (),
        {"text": json.dumps(VALID_RESPONSE)},
    )()

    monkeypatch.setattr(
        translator.genai,
        "Client",
        lambda api_key, **kw: FakeClient(api_key, response=response),
    )

    result = translate_source("DISPLAY 'Hello'.")

    assert result.python_source == "print('Hello')"
    assert result.schema_version == "1.0"


def test_translate_source_missing_api_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_MODEL", "test-model")

    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        translate_source("DISPLAY 'Hello'.")


def test_translate_source_missing_model(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)

    with pytest.raises(ValueError, match="GEMINI_MODEL"):
        translate_source("DISPLAY 'Hello'.")


def test_translate_source_invalid_json(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL", "test-model")

    response = type("FakeResponse", (), {"text": "not valid json"})()

    monkeypatch.setattr(
        translator.genai,
        "Client",
        lambda api_key, **kw: FakeClient(api_key, response=response),
    )

    with pytest.raises(TranslationError):
        translate_source("DISPLAY 'Hello'.")


def test_translate_source_api_error(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL", "test-model")

    monkeypatch.setattr(
        translator.genai,
        "Client",
        lambda api_key, **kw: FakeClient(
            api_key,
            error=RuntimeError("Simulated API failure"),
        ),
    )

    with pytest.raises(TranslationError, match="request failed"):
        translate_source("DISPLAY 'Hello'.")


def test_translate_source_empty_input():
    with pytest.raises(ValueError, match="cannot be empty"):
        translate_source("")
def test_translate_source_empty_response(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL", "test-model")

    response = type("FakeResponse", (), {"text": None})()

    monkeypatch.setattr(
        translator.genai,
        "Client",
        lambda api_key, **kw: FakeClient(api_key, response=response),
    )

    with pytest.raises(TranslationError, match="empty response"):
        translate_source("DISPLAY 'Hello'.")


def test_translate_source_invalid_schema(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL", "test-model")

    invalid_response = {
        "schema_version": "1.0",
        "rules": [],
        "mappings": [],
    }

    response = type(
        "FakeResponse",
        (),
        {"text": json.dumps(invalid_response)},
    )()

    monkeypatch.setattr(
        translator.genai,
        "Client",
        lambda api_key, **kw: FakeClient(api_key, response=response),
    )

    with pytest.raises(TranslationError):
        translate_source("DISPLAY 'Hello'.")


def test_translate_source_client_initialization_error(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL", "test-model")

    def failing_client(api_key):
        raise RuntimeError("Client initialization failed")

    monkeypatch.setattr(
        translator.genai,
        "Client",
        failing_client,
    )

    with pytest.raises(TranslationError, match="request failed"):
        translate_source("DISPLAY 'Hello'.")
