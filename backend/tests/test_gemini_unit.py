"""Gemini integration at UNIT level: the real translator code with a FAKE genai client. No network, no real key.

Covers: the runner contract in the prompt, the request timeout, GeminiCall persistence, and that an API key can
never leak into the database, artifacts, API responses, reports, logs or console output. Live calls are a separate,
explicitly approved step (they are not made here).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import db as app_db
from app.config import settings
from app.main import app
from app.models import Base, GeminiCall, Run
from app.services import runner_adapter, translator
from app.services.translator import PROMPT_VERSION, RUNNER_CONTRACT, TranslationError, translate_source

from fakes import FakeEngine

SAMPLE = Path(__file__).resolve().parents[2] / "samples" / "shipping_calculator.cob"
CANDIDATE = (Path(__file__).resolve().parent / "data" / "shipping_calculator_candidate.py").read_text(encoding="utf-8")
SENTINEL_KEY = "AIzaSENTINEL-not-a-real-key-0123456789abcdef"
MODEL = "fake-gemini-model"


class FakeUsage:
    prompt_token_count = 1234
    candidates_token_count = 567


class FakeResponse:
    def __init__(self, text: str):
        self.text = text
        self.usage_metadata = FakeUsage()


class FakeAPIError(Exception):
    """Shaped like google.genai.errors.APIError (has .code); its message deliberately contains the key."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class FakeClient:
    """Records how it was built and what it was asked; returns `response` or raises `error`."""
    instances: list["FakeClient"] = []

    def __init__(self, response=None, error=None):
        self._response, self._error = response, error
        self.api_key = None
        self.http_options = None
        self.requests: list[dict] = []
        self.models = self

    def build(self, api_key=None, http_options=None, **kw):
        self.api_key, self.http_options = api_key, http_options
        FakeClient.instances.append(self)
        return self

    def generate_content(self, **kw):
        self.requests.append(kw)
        if self._error is not None:
            raise self._error
        return self._response


def good_response() -> FakeResponse:
    return FakeResponse(json.dumps({"schema_version": "1.0", "python_source": CANDIDATE}))


@pytest.fixture()
def gemini_env(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", SENTINEL_KEY)
    monkeypatch.setenv("GEMINI_MODEL", MODEL)
    monkeypatch.delenv("GEMINI_TIMEOUT_SECONDS", raising=False)

    def use(client: FakeClient) -> FakeClient:
        monkeypatch.setattr(translator.genai, "Client", client.build)
        return client
    return use


# ---------------------------------------------------------------- prompt and timeout

def test_prompt_carries_the_runner_contract_and_the_json_encoded_source(gemini_env):
    client = gemini_env(FakeClient(response=good_response()))
    translate_source(SAMPLE.read_text(encoding="utf-8"))
    (req,) = client.requests
    prompt = req["contents"]
    assert RUNNER_CONTRACT in prompt
    for rule in ("standalone script", "sys.stdin", "PIC X(n)", "leading zeros", "decimal.Decimal",
                 "Write nothing else to standard output"):
        assert rule in prompt
    assert json.dumps(SAMPLE.read_text(encoding="utf-8")) in prompt
    assert SENTINEL_KEY not in prompt
    assert req["model"] == MODEL


@pytest.mark.parametrize("env_value, expected_ms", [(None, 60_000), ("5", 5_000), ("2.5", 2_500),
                                                     ("nonsense", 60_000), ("0", 60_000), ("-3", 60_000)])
def test_request_timeout_is_always_set(gemini_env, monkeypatch, env_value, expected_ms):
    if env_value is not None:
        monkeypatch.setenv("GEMINI_TIMEOUT_SECONDS", env_value)
    client = gemini_env(FakeClient(response=good_response()))
    translate_source("DISPLAY 'X'.")
    assert client.http_options.timeout == expected_ms


@pytest.mark.parametrize("error", [TimeoutError("read timed out"), type("ReadTimeout", (Exception,), {})("slow")])
def test_timeout_becomes_a_translation_error(gemini_env, monkeypatch, error):
    monkeypatch.setenv("GEMINI_TIMEOUT_SECONDS", "5")
    gemini_env(FakeClient(error=error))
    record: dict = {}
    with pytest.raises(TranslationError, match=r"timed out after 5s"):
        translate_source("DISPLAY 'X'.", record=record)
    assert record["error_class"] == type(error).__name__ and record["http_status"] is None


# ---------------------------------------------------------------- call metadata

def test_success_record_has_metadata_and_no_secret(gemini_env):
    gemini_env(FakeClient(response=good_response()))
    record: dict = {}
    translate_source("DISPLAY 'X'.", record=record)
    assert record["model"] == MODEL and record["prompt_version"] == PROMPT_VERSION
    assert (record["http_status"], record["input_tokens"], record["output_tokens"]) == (200, 1234, 567)
    assert record["error_class"] is None and record["latency_ms"] >= 0
    assert SENTINEL_KEY not in json.dumps(record)


def test_api_error_keeps_status_code_but_not_its_message(gemini_env):
    gemini_env(FakeClient(error=FakeAPIError(429, f"quota exceeded for key {SENTINEL_KEY}")))
    record: dict = {}
    with pytest.raises(TranslationError) as info:
        translate_source("DISPLAY 'X'.", record=record)
    message_is_fixed = str(info.value) == "Gemini translation request failed"
    assert message_is_fixed, "TranslationError must carry fixed text, never the SDK message"
    assert (record["http_status"], record["error_class"]) == (429, "FakeAPIError")
    assert SENTINEL_KEY not in json.dumps(record)


def test_missing_key_makes_no_request(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("GEMINI_MODEL", MODEL)
    record: dict = {}
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        translate_source("DISPLAY 'X'.", record=record)
    assert record == {}


# ---------------------------------------------------------------- through the orchestrator and API

@pytest.fixture()
def run_pipeline(monkeypatch, no_host_processes):
    """Upload the real sample and run the pipeline with the REAL translator code and a fake runner engine."""
    app_db.init_db()
    client = TestClient(app)

    def start():
        engine = FakeEngine(script=lambda impl, i, data: ("ok", 0, "same\n"))
        monkeypatch.setattr(runner_adapter, "engine_factory", lambda workdir: engine)
        pid = client.post("/api/projects", json={"name": "gemini-unit"}).json()["id"]
        client.post(f"/api/projects/{pid}/files",
                    files={"file": ("shipping_calculator.cob", SAMPLE.read_bytes(), "text/plain")},
                    data={"role": "cobol_source"})
        return client.post("/api/runs", json={"project_id": pid, "config": {"mode": "verishift"}}).json()["run_id"]
    return client, start


def _calls(run_id):
    with app_db.SessionLocal() as s:
        return s.query(GeminiCall).filter_by(run_id=run_id).all()


def test_successful_translation_writes_one_gemini_call_row(gemini_env, run_pipeline):
    gemini_env(FakeClient(response=good_response()))
    client, start = run_pipeline
    run_id = start()
    assert client.get(f"/api/runs/{run_id}").json()["status"] == "awaiting_review"
    (row,) = _calls(run_id)
    assert (row.purpose, row.model_id, row.prompt_version, row.attempt) == ("translate", MODEL, PROMPT_VERSION, 1)
    assert (row.http_status, row.input_tokens, row.output_tokens) == (200, 1234, 567)
    assert row.latency_ms >= 0 and row.artifact_path is None


def test_failed_translation_writes_the_row_and_reports_a_fixed_message(gemini_env, run_pipeline):
    gemini_env(FakeClient(error=FakeAPIError(503, "backend unavailable")))
    client, start = run_pipeline
    run_id = start()
    status = client.get(f"/api/runs/{run_id}").json()
    assert (status["status"], status["stage"]) == ("failed", "translating")
    assert status["errors"][0]["details"]["message"] == "Gemini translation request failed"
    (row,) = _calls(run_id)
    assert (row.http_status, row.output_tokens) == (503, 0)


def test_unconfigured_key_fails_the_run_without_a_gemini_call_row(monkeypatch, run_pipeline):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    client, start = run_pipeline
    run_id = start()
    status = client.get(f"/api/runs/{run_id}").json()
    assert (status["status"], status["stage"]) == ("failed", "translating")
    assert status["errors"][0]["details"]["message"] == "GEMINI_API_KEY environment variable is not set"
    assert _calls(run_id) == []


# ---------------------------------------------------------------- the key never leaks

def _everything_persisted_or_shown(client, run_id) -> str:
    """Every text the system stored or showed for the run: all DB rows, all artifact files, all API views."""
    chunks: list[str] = []
    with app_db.engine.connect() as conn:
        for table in Base.metadata.sorted_tables:
            for row in conn.execute(select(table)):
                chunks.append(repr(tuple(row)))
    for path in Path(settings.artifacts_dir).rglob("*"):
        if path.is_file():
            chunks.append(path.read_bytes().decode("utf-8", errors="replace"))
    for url in (f"/api/runs/{run_id}", f"/api/runs/{run_id}/results", f"/api/runs/{run_id}/rules",
                f"/api/runs/{run_id}/code", f"/api/runs/{run_id}/report?format=md",
                f"/api/runs/{run_id}/report?format=html", f"/api/runs/{run_id}/report?format=json"):
        chunks.append(client.get(url).text)
    return "\n".join(chunks)


@pytest.mark.parametrize("outcome", ["success", "sdk_error_echoing_the_key", "timeout"])
def test_api_key_never_appears_anywhere(gemini_env, run_pipeline, capsys, caplog, outcome):
    caplog.set_level(logging.DEBUG)
    if outcome == "success":
        gemini_env(FakeClient(response=good_response()))
    elif outcome == "timeout":
        gemini_env(FakeClient(error=TimeoutError(f"timed out calling ?key={SENTINEL_KEY}")))
    else:
        gemini_env(FakeClient(error=FakeAPIError(401, f"API key not valid: {SENTINEL_KEY}")))
    client, start = run_pipeline
    run_id = start()

    with app_db.SessionLocal() as s:
        assert s.get(Run, run_id).status == ("awaiting_review" if outcome == "success" else "failed")
    assert FakeClient.instances[-1].api_key == SENTINEL_KEY       # the key WAS used for the request...
    persisted = _everything_persisted_or_shown(client, run_id)
    out, err = capsys.readouterr()
    for name, text in (("database/artifacts/API", persisted), ("stdout", out), ("stderr", err),
                       ("logs", caplog.text)):
        # Booleans, not `key not in text`: a failing assertion must never print the text (and so the key).
        leaked_whole, leaked_part = SENTINEL_KEY in text, "SENTINEL" in text
        assert not leaked_whole, f"API key leaked into {name}"           # ...and is found nowhere afterwards
        assert not leaked_part, f"part of the API key leaked into {name}"
