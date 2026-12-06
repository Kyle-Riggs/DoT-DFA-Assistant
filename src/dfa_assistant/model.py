"""Model clients for the Extraction Service (A2 7.2, 7.7; FR-17; NFR-13).

  OllamaClient     a local Ollama runtime over its HTTP API, loopback only.
  RecordingClient  wraps OllamaClient and saves every answer to a replay file.
  ReplayClient     serves recorded answers from a replay file, so anyone can run
                   the pipeline without a GPU. The file says which model and
                   prompt produced the answers; replay is refused if the prompt
                   version differs.

Answers are keyed by the sha256 of the document file, so a recording made on
one run replays on any run of the same files.

Nothing leaves the machine (FR-17): the Ollama URL must be a loopback address,
and the HTTP opener ignores proxy settings so a system proxy cannot route page
images elsewhere.
"""

from __future__ import annotations

import base64
import json
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

from .prompt import PROMPT_VERSION

DEFAULT_URL = "http://127.0.0.1:11434"
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
REPLAY_FORMAT = 1


class ModelUnavailable(RuntimeError):
    """The runtime or model cannot be reached at all. Extraction halts and can resume (A2 7.7)."""


class ModelError(RuntimeError):
    """One request failed (timeout, server error, missing replay answer). Eligible for one retry."""


@dataclass(frozen=True)
class ModelInfo:
    model_id: str
    model_version: str
    mode: str  # live | recording | replay
    runtime_version: str | None = None


class ModelClient(Protocol):
    def info(self) -> ModelInfo: ...
    def generate(self, key: str, prompt: str, images: list[bytes], schema: dict[str, Any]) -> str: ...


# ---- Ollama ----------------------------------------------------------------------------

class OllamaClient:
    def __init__(self, model: str, base_url: str = DEFAULT_URL, timeout_s: float = 180.0):
        host = urlparse(base_url).hostname
        if host not in LOOPBACK:
            raise ValueError(f"the model runtime must be on this machine (loopback), not {host!r} (FR-17)")
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _call(self, path: str, payload: dict | None = None, timeout: float | None = None) -> dict:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(self.base_url + path, data=data,
                                     headers={"Content-Type": "application/json"} if data else {})
        try:
            with self._opener.open(req, timeout=timeout or self.timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:300]
            raise ModelError(f"runtime returned HTTP {exc.code}: {body}") from None
        except (socket.timeout, TimeoutError) as exc:
            raise ModelError(f"no answer within {timeout or self.timeout_s:.0f}s") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise ModelError(f"no answer within {timeout or self.timeout_s:.0f}s") from exc
            raise ModelUnavailable(f"cannot reach the model runtime at {self.base_url}: {exc.reason}") from exc
        except (ConnectionError, json.JSONDecodeError) as exc:
            raise ModelUnavailable(f"cannot talk to the model runtime at {self.base_url}: {exc}") from exc

    def info(self) -> ModelInfo:
        try:
            tags = self._call("/api/tags", timeout=10)
            version = self._call("/api/version", timeout=10).get("version")
        except ModelError as exc:
            raise ModelUnavailable(str(exc)) from exc
        wanted = {self.model, f"{self.model}:latest"}
        found = next((m for m in tags.get("models", []) if m.get("name") in wanted or m.get("model") in wanted), None)
        if found is None:
            raise ModelUnavailable(f"model {self.model!r} is not installed; run: ollama pull {self.model}")
        return ModelInfo(self.model, found.get("digest", "unknown"), "live", version)

    def generate(self, key: str, prompt: str, images: list[bytes], schema: dict[str, Any]) -> str:
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt,
                          "images": [base64.b64encode(i).decode("ascii") for i in images]}],
            "format": schema,
            "stream": False,
            "options": {"temperature": 0, "seed": 0},
        }
        out = self._call("/api/chat", payload)
        content = (out.get("message") or {}).get("content")
        if not isinstance(content, str):
            raise ModelError("runtime answer had no message content")
        return content


# ---- record and replay ------------------------------------------------------------------------

class RecordingClient:
    """Pass requests to a live client and keep every answer, keyed by document sha256."""

    def __init__(self, inner: OllamaClient):
        self.inner = inner
        self.responses: dict[str, str] = {}
        self._info: ModelInfo | None = None

    def info(self) -> ModelInfo:
        live = self.inner.info()
        self._info = ModelInfo(live.model_id, live.model_version, "recording", live.runtime_version)
        return self._info

    def preload(self, path: str | Path) -> int:
        """Keep answers already recorded in ``path`` by the same model version and prompt; return how many."""
        path = Path(path)
        if not path.is_file():
            return 0
        info = self._info or self.info()
        old = json.loads(path.read_text(encoding="utf-8"))
        if (old.get("model_id"), old.get("model_version"), old.get("prompt_version")) != (
                info.model_id, info.model_version, PROMPT_VERSION):
            return 0
        self.responses.update(old.get("responses", {}))
        return len(old.get("responses", {}))

    def generate(self, key: str, prompt: str, images: list[bytes], schema: dict[str, Any]) -> str:
        if key not in self.responses:  # identical files share one answer
            self.responses[key] = self.inner.generate(key, prompt, images, schema)
        return self.responses[key]

    def save(self, path: str | Path, *, merge: bool = True) -> Path:
        info = self._info or self.info()
        path = Path(path)
        responses = dict(self.responses)
        if merge and path.is_file():
            old = json.loads(path.read_text(encoding="utf-8"))
            if (old.get("model_id"), old.get("model_version"), old.get("prompt_version")) == (
                    info.model_id, info.model_version, PROMPT_VERSION):
                responses = {**old.get("responses", {}), **responses}
        record = {
            "format": REPLAY_FORMAT,
            "note": "Recorded answers of a local model to the fixture pages. Synthetic data only.",
            "model_id": info.model_id,
            "model_version": info.model_version,
            "runtime": f"ollama {info.runtime_version}" if info.runtime_version else "ollama",
            "prompt_version": PROMPT_VERSION,
            "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "responses": dict(sorted(responses.items())),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        return path


class ReplayClient:
    """Serve recorded answers. A document with no recorded answer fails like a model error."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ModelUnavailable(f"cannot read replay file {self.path}: {exc}") from exc
        if data.get("format") != REPLAY_FORMAT:
            raise ModelUnavailable(f"{self.path}: unsupported replay format {data.get('format')!r}")
        if data.get("prompt_version") != PROMPT_VERSION:
            raise ModelUnavailable(f"{self.path} was recorded with prompt {data.get('prompt_version')!r}; "
                                   f"this build uses {PROMPT_VERSION!r}. Record again (NFR-14).")
        self.data = data

    def info(self) -> ModelInfo:
        return ModelInfo(self.data["model_id"], self.data["model_version"], "replay", self.data.get("runtime"))

    def generate(self, key: str, prompt: str, images: list[bytes], schema: dict[str, Any]) -> str:
        try:
            return self.data["responses"][key]
        except KeyError:
            raise ModelError(f"no recorded answer for document {key[:12]}") from None
