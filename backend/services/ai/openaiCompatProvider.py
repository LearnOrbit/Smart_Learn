"""OpenAI-compatible chat-completions provider (the default AI provider).

Why this exists: the app should be able to run against ANY endpoint that
speaks the OpenAI ``/chat/completions`` protocol — OpenAI itself, or a
self-hosted/local server (Ollama, vLLM, LM Studio, llama.cpp server,
llamafile, ...).  It is deliberately dependency-free: only the Python
standard library (``urllib``) is used, so no paid or closed-source SDK is
required to run the default provider.

Configuration (read from the environment at call time):

=======================  ==================================================
``LLM_BASE_URL``         Endpoint root, e.g. ``https://api.openai.com/v1``
                         or ``http://localhost:11434/v1``.  Required.
``LLM_MODEL``            Model name (default ``gpt-4o-mini``).
``LLM_API_KEY``          Optional bearer token; the header is only sent
                         when a key is configured.
``LLM_TIMEOUT_SECONDS``  Per-request timeout (default 60).
=======================  ==================================================

Structured output: :meth:`OpenAICompatProvider.generate_json` asks for
schema-constrained JSON via ``response_format`` and degrades gracefully
along a capability ladder (``json_schema`` → ``json_object`` → plain
prompt) for servers that only implement part of the spec.  If the model
still returns something unparseable, the request is retried a bounded
number of times with a stricter instruction before giving up with
``AIValidationError``.
"""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple

from .aiProvider import (
    AIAuthError,
    AIRateLimitError,
    AITimeoutError,
    AIUnknownError,
    AIValidationError,
)

log = logging.getLogger(__name__)

DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_TIMEOUT_SECONDS = 60.0
# Bounded retries when the model returns unparseable JSON:
# 1 initial attempt + 2 retries.
MAX_JSON_ATTEMPTS = 3

# response_format capability ladder — tried in order until the server
# accepts one; the winner is remembered per provider instance.
_FORMAT_JSON_SCHEMA = "json_schema"
_FORMAT_JSON_OBJECT = "json_object"
_FORMAT_NONE = "none"
_FORMAT_LADDER = (_FORMAT_JSON_SCHEMA, _FORMAT_JSON_OBJECT, _FORMAT_NONE)
# Substrings (lower-case) that identify a 400 caused by an unsupported
# response_format / schema shape rather than by our request content.
_FORMAT_ERROR_MARKERS = ("response_format", "json_schema", "json object", "strict", "schema")

_TIMEOUT_MESSAGE = "The AI service took too long to respond. Please try again."
_UNREACHABLE_MESSAGE = "We couldn't reach the AI service. Please try again in a moment."


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _loads_json_object(text: Any) -> Dict[str, Any]:
    """Parse a JSON object out of a model reply, tolerating code fences.

    Raises ``ValueError`` for anything that isn't a JSON object so the
    caller can run its bounded retry loop.
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError("empty reply")
    candidate = text.strip()
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        # Fall back to the outermost {...} block (handles ```json fences
        # and stray prose around the object).
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("no JSON object in reply")
        parsed = json.loads(candidate[start:end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("reply was not a JSON object")
    return parsed


class OpenAICompatProvider:
    """Talks to any OpenAI-compatible ``/chat/completions`` endpoint.

    Constructed lazily by the factory; reading the environment happens
    here but no network I/O occurs until a generate_* call, so importing
    this module is always safe.
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
    ):
        # Never log `api_key`; the kwarg exists so tests can inject a
        # dummy value without touching the environment.
        raw_base = os.getenv("LLM_BASE_URL", "") if base_url is None else base_url
        self.base_url = (raw_base or "").strip().rstrip("/")
        raw_key = os.getenv("LLM_API_KEY", "") if api_key is None else api_key
        self.api_key = (raw_key or "").strip()
        self.model = (model or os.getenv("LLM_MODEL", "") or DEFAULT_MODEL).strip()
        self.timeout = (
            timeout if timeout is not None
            else _env_float("LLM_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)
        )
        if self.timeout <= 0:
            self.timeout = DEFAULT_TIMEOUT_SECONDS
        # Cached result of the response_format capability probe.
        self._format_mode: Optional[str] = None

    # ---- public API ------------------------------------------------------

    def generate_json(
        self,
        system: str,
        user: str,
        *,
        json_schema: Dict[str, Any],
        schema_name: str = "response",
        model: Optional[str] = None,
        temperature: float = 0.4,
    ) -> Dict[str, Any]:
        self._require_config()
        chosen_model = model or self.model
        # The schema is also spelled out in the prompt: servers that don't
        # support response_format still get a schema-constrained request.
        system_full = (
            f"{system}\n\nRespond with a single JSON object that matches "
            f"this JSON Schema ({schema_name}):\n"
            f"{json.dumps(json_schema)}"
        )
        json_payload = {
            "name": re.sub(r"[^A-Za-z0-9_-]", "_", schema_name)[:64] or "response",
            "schema": json_schema,
        }

        last_error: Optional[Exception] = None
        for attempt in range(1, MAX_JSON_ATTEMPTS + 1):
            messages = [
                {"role": "system", "content": system_full},
                {"role": "user", "content": user},
            ]
            if attempt > 1:
                messages.append({
                    "role": "user",
                    "content": (
                        "Your previous reply was not valid JSON. Reply again "
                        "with ONLY a single JSON object matching the schema — "
                        "no prose, no code fences."
                    ),
                })
            text = self._complete(
                messages, chosen_model, temperature, json_payload=json_payload)
            try:
                return _loads_json_object(text)
            except (ValueError, TypeError) as e:
                last_error = e
                log.warning(
                    "OpenAI-compatible reply for %s was not valid JSON "
                    "(attempt %d/%d)", schema_name, attempt, MAX_JSON_ATTEMPTS)
        raise AIValidationError(
            "The AI returned a response we couldn't parse. Please try again."
        ) from last_error

    def generate_text(
        self,
        system: str,
        user: str,
        *,
        model: Optional[str] = None,
        temperature: float = 0.4,
    ) -> str:
        self._require_config()
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        return self._complete(
            messages, model or self.model, temperature, json_payload=None).strip()

    # ---- internals -------------------------------------------------------

    def _require_config(self) -> None:
        if not self.base_url:
            raise AIAuthError(
                "LLM_BASE_URL is not configured on the server. Add it to "
                "backend/.env (plus LLM_API_KEY if the endpoint requires "
                "one) and restart the API."
            )

    def _endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def _format_ladder(self, structured: bool) -> Tuple[str, ...]:
        if not structured:
            return (_FORMAT_NONE,)
        if self._format_mode is not None:
            # Remember what worked (or was ruled out) on an earlier call.
            return (self._format_mode,)
        return _FORMAT_LADDER

    def _complete(
        self,
        messages: list,
        model: str,
        temperature: float,
        *,
        json_payload: Optional[Dict[str, Any]],
    ) -> str:
        """POST one chat completion, negotiating response_format capability."""
        modes = self._format_ladder(json_payload is not None)
        for index, mode in enumerate(modes):
            payload: Dict[str, Any] = {
                "model": model,
                "messages": messages,
                "temperature": temperature,
            }
            if mode == _FORMAT_JSON_SCHEMA and json_payload is not None:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": json_payload["name"],
                        "strict": True,
                        "schema": json_payload["schema"],
                    },
                }
            elif mode == _FORMAT_JSON_OBJECT:
                payload["response_format"] = {"type": "json_object"}
            try:
                return self._post(payload)
            except urllib.error.HTTPError as e:
                body = _read_error_body(e)
                # A 400 that complains about response_format/schema means the
                # server doesn't support this rung — remember the downgrade
                # and try the next one.
                if (
                    e.code == 400
                    and json_payload is not None
                    and index + 1 < len(modes)
                    and _mentions(body, _FORMAT_ERROR_MARKERS)
                ):
                    self._format_mode = modes[index + 1]
                    log.info(
                        "LLM endpoint rejected response_format=%s; "
                        "retrying with %s", mode, modes[index + 1])
                    continue
                raise self._map_http_error(e, body) from e
        raise AIUnknownError(_UNREACHABLE_MESSAGE)  # pragma: no cover

    def _post(self, payload: Dict[str, Any]) -> str:
        data = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            self._endpoint(), data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError:
            raise  # handled (and mapped) by _complete
        except (socket.timeout, TimeoutError) as e:
            raise AITimeoutError(_TIMEOUT_MESSAGE) from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, (socket.timeout, TimeoutError)):
                raise AITimeoutError(_TIMEOUT_MESSAGE) from e
            log.warning("LLM endpoint unreachable: %s", type(e).__name__)
            raise AIUnknownError(_UNREACHABLE_MESSAGE) from e
        except OSError as e:
            log.warning("LLM endpoint connection failed: %s", type(e).__name__)
            raise AIUnknownError(_UNREACHABLE_MESSAGE) from e

        try:
            parsed = json.loads(body)
            content = parsed["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise AIUnknownError(
                "The AI service returned an unexpected response. "
                "Please try again."
            ) from e
        return content if isinstance(content, str) else ""

    @staticmethod
    def _map_http_error(e: urllib.error.HTTPError, body: str = "") -> Exception:
        """Translate an HTTP error into our typed provider exceptions."""
        code = getattr(e, "code", 0) or 0
        if code in (401, 403):
            return AIAuthError(
                "The server's LLM API key is invalid or missing. Configure "
                "LLM_API_KEY in backend/.env."
            )
        if code == 429:
            return AIRateLimitError(
                "The AI service's rate limit was hit. Please wait a moment "
                "and try again."
            )
        if code in (408, 504):
            return AITimeoutError(_TIMEOUT_MESSAGE)
        if 400 <= code < 500:
            log.warning("OpenAI-compatible %s error: %s", code, body[:200])
            return AIValidationError(
                "The AI couldn't generate a response for this request. "
                "Try refining your prompt."
            )
        log.warning("OpenAI-compatible %s error: %s", code, body[:200])
        return AIUnknownError(_UNREACHABLE_MESSAGE)


def _read_error_body(e: urllib.error.HTTPError) -> str:
    try:
        return e.read().decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 — body is only used for diagnostics
        return ""


def _mentions(body: str, markers) -> bool:
    lowered = (body or "").lower()
    return any(marker in lowered for marker in markers)
