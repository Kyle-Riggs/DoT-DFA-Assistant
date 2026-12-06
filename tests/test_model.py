"""Model clients against a fake Ollama server on 127.0.0.1, plus record and replay."""

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from dfa_assistant.model import (
    ModelError,
    ModelUnavailable,
    OllamaClient,
    RecordingClient,
    ReplayClient,
)
from dfa_assistant.prompt import PROMPT_VERSION

MODEL = "qwen3-vl:8b-instruct"
SCHEMA = {"type": "object"}


class FakeOllama:
    """A scripted stand-in for the Ollama HTTP API. Records every /api/chat request it receives."""

    def __init__(self, answers=None, delay=0.0, models=(MODEL,), status=200):
        self.answers = list(answers or ['{"document_type": "application", "type_page": 1, "dates": []}'])
        self.delay, self.models, self.status, self.requests = delay, models, status, []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/api/tags":
                    self._json(200, {"models": [{"name": m, "model": m, "digest": "sha256:abc123"} for m in fake.models]})
                elif self.path == "/api/version":
                    self._json(200, {"version": "0.40.21"})
                else:
                    self._json(404, {})

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append(payload)
                time.sleep(fake.delay)
                if fake.status != 200:
                    return self._json(fake.status, {"error": "boom"})
                answer = fake.answers.pop(0) if len(fake.answers) > 1 else fake.answers[0]
                self._json(200, {"message": {"role": "assistant", "content": answer}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def ollama():
    fake = FakeOllama()
    yield fake
    fake.close()


def test_info_reports_model_digest_and_runtime_version(ollama):
    info = OllamaClient(MODEL, ollama.url).info()
    assert (info.model_id, info.model_version, info.mode, info.runtime_version) == (
        MODEL, "sha256:abc123", "live", "0.40.21")


def test_request_is_deterministic_schema_bound_and_carries_page_images(ollama):
    out = OllamaClient(MODEL, ollama.url).generate("k", "classify this", [b"PNG1", b"PNG2"], SCHEMA)
    assert json.loads(out)["document_type"] == "application"
    [req] = ollama.requests
    assert req["options"] == {"temperature": 0, "seed": 0} and req["stream"] is False
    assert req["format"] == SCHEMA and req["model"] == MODEL
    msg = req["messages"][0]
    assert msg["content"] == "classify this"
    assert [base64.b64decode(i) for i in msg["images"]] == [b"PNG1", b"PNG2"]


def test_model_not_pulled_is_unavailable_with_the_fix(ollama):
    with pytest.raises(ModelUnavailable, match="ollama pull other:7b"):
        OllamaClient("other:7b", ollama.url).info()


def test_runtime_not_running_is_unavailable():
    fake = FakeOllama()
    url = fake.url
    fake.close()  # nothing listens on that port any more
    with pytest.raises(ModelUnavailable, match="cannot reach"):
        OllamaClient(MODEL, url).info()


def test_slow_answer_is_a_retryable_model_error():
    fake = FakeOllama(delay=1.5)
    try:
        with pytest.raises(ModelError, match="no answer within"):
            OllamaClient(MODEL, fake.url, timeout_s=0.5).generate("k", "p", [], SCHEMA)
    finally:
        fake.close()


def test_server_error_is_a_retryable_model_error():
    fake = FakeOllama(status=500)
    try:
        with pytest.raises(ModelError, match="HTTP 500"):
            OllamaClient(MODEL, fake.url).generate("k", "p", [], SCHEMA)
    finally:
        fake.close()


@pytest.mark.parametrize("url", ["http://192.168.1.20:11434", "https://api.example.com", "http://ollama:11434"])
def test_non_loopback_runtime_is_refused(url):
    with pytest.raises(ValueError, match="loopback"):
        OllamaClient(MODEL, url)


def test_record_then_replay_round_trip(ollama, tmp_path):
    ollama.answers = ['{"a": 1}', '{"b": 2}']
    rec = RecordingClient(OllamaClient(MODEL, ollama.url))
    rec.info()
    assert rec.generate("doc-1", "p", [b"x"], SCHEMA) == '{"a": 1}'
    assert rec.generate("doc-1", "p", [b"x"], SCHEMA) == '{"a": 1}'  # identical file: asked once
    assert rec.generate("doc-2", "p", [b"y"], SCHEMA) == '{"b": 2}'
    assert len(ollama.requests) == 2
    path = rec.save(tmp_path / "replay.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert (data["model_id"], data["model_version"], data["prompt_version"]) == (MODEL, "sha256:abc123", PROMPT_VERSION)
    replay = ReplayClient(path)
    assert replay.info().mode == "replay" and replay.info().model_version == "sha256:abc123"
    assert replay.generate("doc-2", "ignored", [], SCHEMA) == '{"b": 2}'
    with pytest.raises(ModelError, match="no recorded answer"):
        replay.generate("doc-3", "p", [], SCHEMA)


def test_recording_again_merges_with_the_same_model_and_prompt(ollama, tmp_path):
    path = tmp_path / "replay.json"
    first = RecordingClient(OllamaClient(MODEL, ollama.url))
    first.generate("doc-1", "p", [], SCHEMA)
    first.save(path)
    second = RecordingClient(OllamaClient(MODEL, ollama.url))
    second.generate("doc-2", "p", [], SCHEMA)
    second.save(path)
    assert set(json.loads(path.read_text(encoding="utf-8"))["responses"]) == {"doc-1", "doc-2"}


def test_replay_recorded_with_another_prompt_is_refused(tmp_path):
    path = tmp_path / "old.json"
    path.write_text(json.dumps({"format": 1, "model_id": MODEL, "model_version": "x", "prompt_version": "p0",
                                "responses": {}}), encoding="utf-8")
    with pytest.raises(ModelUnavailable, match="Record again"):
        ReplayClient(path)


def test_missing_replay_file_is_unavailable(tmp_path):
    with pytest.raises(ModelUnavailable, match="cannot read replay file"):
        ReplayClient(tmp_path / "nope.json")
