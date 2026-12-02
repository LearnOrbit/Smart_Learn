"""Hardening pass 2 regression tests.

Covers:

1. authenticated frontend file downloads (legacy ``file_path`` values must
   resolve through ``GET /api/files`` now that ``/uploads`` is gone),
2. ``/docs``, ``/redoc`` and ``/openapi.json`` only when ENVIRONMENT is
   explicitly ``development``,
3. ``SECRET_KEY`` required unless ENVIRONMENT is explicitly dev/test,
4. the default OpenAI-compatible AI provider (stdlib-only) replacing the
   direct ``google.genai`` call,
5. faculty-only ``GET /api/ai/bank/mcqs``,
6. per-user daily AI quotas (429 with a clear message),
7. housekeeping assertions (env template + ``.gitattributes``).
"""

import io
import json
import socket
import urllib.error
from pathlib import Path

import pytest

import authz
import database
from auth import create_access_token, resolve_secret_key, _DEV_FALLBACK_KEY
from database import Assignment, Submission
from main import app, get_current_user

import main as main_mod

ROOT = Path(__file__).resolve().parents[1]

ADMIN = {"id": "admin-1", "role": "admin", "email": "admin@example.com", "name": "Admin"}
TEACHER_A = {"id": "teacher-a", "role": "teacher", "email": "ta@example.com", "name": "Teacher A"}
STUDENT_A = {"id": "student-a", "role": "student", "email": "sa@example.com", "name": "Student A"}

FLASHCARDS_PAYLOAD = {"topic": "Binary Search Trees", "count": 6, "difficulty": "exam_ready"}


@pytest.fixture
def uploads_dir(tmp_path, monkeypatch):
    """Point main.UPLOADS_DIR at a per-test temp directory."""
    monkeypatch.setattr(main_mod, "UPLOADS_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def api(client, db_session):
    """Test client with the modern (UUID) tables available in-memory."""
    database.Base.metadata.create_all(bind=db_session.get_bind())
    yield client


def as_user(user):
    app.dependency_overrides[get_current_user] = lambda: user


def _bearer(user) -> dict:
    """Authorization header carrying a real JWT for ``user``.

    The route still uses the dependency override (no DB lookup), while the
    guard middleware sees the token and applies rate limits / quotas.
    """
    token = create_access_token({"sub": user["id"], "role": user["role"]})
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# 1. Legacy file_path values resolve through /api/files
# ---------------------------------------------------------------------------

def test_legacy_material_file_path_resolves_through_files_endpoint(api, uploads_dir):
    """A stored ``material_<hex>.pdf`` value (legacy ``file_path``) is served
    by GET /api/files/materials/<value>; the old /uploads URL is gone."""
    name = "material_deadbeef01234567.pdf"
    (uploads_dir / name).write_bytes(b"%PDF-1.4 legacy-bytes")

    as_user(ADMIN)
    response = api.get(f"/api/files/materials/{name}")
    assert response.status_code == 200
    assert response.content == b"%PDF-1.4 legacy-bytes"

    # The static mount that used to serve this path was removed.
    assert api.get(f"/uploads/{name}").status_code == 404


def test_legacy_submission_file_path_resolves_through_files_endpoint(api, db_session, uploads_dir):
    """Submission rows keep working with legacy nested paths such as
    ``submissions/<user>/<uuid>.pdf`` — resolved via /api/files/submissions/<id>."""
    assignment = Assignment(
        teacher_id=TEACHER_A["id"],
        title="Legacy path",
        description="d",
        status="published",
        total_marks=10,
    )
    db_session.add(assignment)
    db_session.commit()
    db_session.refresh(assignment)

    rel = f"submissions/{STUDENT_A['id']}/legacy-upload.pdf"
    target = uploads_dir / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"%PDF-1.4 nested-legacy")

    submission = Submission(
        assignment_id=assignment.id,
        student_id=STUDENT_A["id"],
        content="answer",
        pdf_path=rel,
        image_path=None,
    )
    db_session.add(submission)
    db_session.commit()
    db_session.refresh(submission)

    as_user(STUDENT_A)
    response = api.get(f"/api/files/submissions/{submission.id}")
    assert response.status_code == 200
    assert response.content == b"%PDF-1.4 nested-legacy"


# ---------------------------------------------------------------------------
# 2. API docs only when ENVIRONMENT is explicitly "development"
# ---------------------------------------------------------------------------

def test_docs_paths_require_explicit_development(monkeypatch):
    from main import _docs_paths

    monkeypatch.setenv("ENVIRONMENT", "development")
    assert _docs_paths() == ("/docs", "/redoc", "/openapi.json")

    # Case- and whitespace-insensitive, but only for "development".
    monkeypatch.setenv("ENVIRONMENT", " Development  ")
    assert _docs_paths() == ("/docs", "/redoc", "/openapi.json")

    for env in ("test", "production", "staging", "prod", "Development-mode"):
        monkeypatch.setenv("ENVIRONMENT", env)
        assert _docs_paths() == (None, None, None), env

    # Unset ENVIRONMENT (and APP_ENV) must NOT enable the docs.
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    assert _docs_paths() == (None, None, None)

    # APP_ENV=development alone is not enough either: only ENVIRONMENT counts.
    monkeypatch.setenv("APP_ENV", "development")
    assert _docs_paths() == (None, None, None)


# ---------------------------------------------------------------------------
# 3. SECRET_KEY required unless ENVIRONMENT is explicitly development/test
# ---------------------------------------------------------------------------

def test_secret_key_is_required_outside_development_and_test():
    # Explicit dev/test: the well-known dev fallback is allowed.
    assert resolve_secret_key(None, "development") == _DEV_FALLBACK_KEY
    assert resolve_secret_key(None, "Development") == _DEV_FALLBACK_KEY
    assert resolve_secret_key(None, "test") == _DEV_FALLBACK_KEY

    # Everything else — including an unset/unknown ENVIRONMENT — must fail.
    for env in ("", "production", "prod", "staging", "unknown", "  "):
        with pytest.raises(RuntimeError, match="SECRET_KEY is required"):
            resolve_secret_key(None, env)

    # A configured key always wins.
    assert resolve_secret_key("configured-key", "production") == "configured-key"


# ---------------------------------------------------------------------------
# 4. Default AI provider: OpenAI-compatible, no vendor SDK in the route
# ---------------------------------------------------------------------------

def test_default_provider_is_openai_compat(monkeypatch):
    from services.ai import (
        DEFAULT_PROVIDER,
        GeminiProvider,
        MockProvider,
        OpenAICompatProvider,
        AIUnknownError,
        get_provider,
    )

    assert DEFAULT_PROVIDER == "openai-compat"

    monkeypatch.delenv("AI_PROVIDER", raising=False)
    assert isinstance(get_provider(), OpenAICompatProvider)

    monkeypatch.setenv("AI_PROVIDER", "openai-compat")
    assert isinstance(get_provider(), OpenAICompatProvider)

    monkeypatch.setenv("AI_PROVIDER", "mock")
    assert isinstance(get_provider(), MockProvider)

    # The legacy provider remains selectable (requires google-genai
    # installed separately); construction never touches the network.
    monkeypatch.setenv("AI_PROVIDER", "gemini")
    assert isinstance(get_provider(), GeminiProvider)

    monkeypatch.setenv("AI_PROVIDER", "nope")
    with pytest.raises(AIUnknownError):
        get_provider()


def test_provider_requires_base_url_before_any_network_io(monkeypatch):
    from services.ai import AIAuthError, OpenAICompatProvider

    monkeypatch.delenv("LLM_BASE_URL", raising=False)

    def _fail(*_a, **_k):  # pragma: no cover — must never run
        raise AssertionError("network I/O attempted before configuration check")

    monkeypatch.setattr("urllib.request.urlopen", _fail)

    provider = OpenAICompatProvider(base_url="")
    with pytest.raises(AIAuthError):
        provider.generate_json(
            system="s", user="u", json_schema={"type": "object"})
    with pytest.raises(AIAuthError):
        provider.generate_text(system="s", user="u")


def test_generate_json_parses_the_model_reply(monkeypatch):
    from services.ai import OpenAICompatProvider

    provider = OpenAICompatProvider(base_url="http://localhost:9/v1")
    provider._post = lambda payload: '```json\n{"items": [1, 2]}\n```'
    out = provider.generate_json(
        system="s", user="u", json_schema={"type": "object"}, schema_name="t")
    assert out == {"items": [1, 2]}


def test_generate_json_retries_on_invalid_json_then_raises(monkeypatch):
    from services.ai import AIValidationError, OpenAICompatProvider
    from services.ai import openaiCompatProvider as provider_mod

    calls = []

    def _always_invalid(payload):
        calls.append(payload)
        return "sorry, not JSON"

    provider = OpenAICompatProvider(base_url="http://localhost:9/v1")
    provider._post = _always_invalid

    with pytest.raises(AIValidationError):
        provider.generate_json(
            system="s", user="u", json_schema={"type": "object"})
    assert len(calls) == provider_mod.MAX_JSON_ATTEMPTS


def test_response_format_capability_ladder_downgrades(monkeypatch):
    """A server that rejects response_format=... gets the next rung."""
    from services.ai import OpenAICompatProvider

    state = {"n": 0}

    def _post(payload):
        state["n"] += 1
        if state["n"] == 1:
            raise urllib.error.HTTPError(
                "http://localhost:9/v1/chat/completions", 400, "Bad Request", {},
                io.BytesIO(b'{"error": {"message": "response_format json_schema is not supported"}}'),
            )
        return '{"ok": true}'

    provider = OpenAICompatProvider(base_url="http://localhost:9/v1")
    provider._post = _post
    assert provider.generate_json(
        system="s", user="u", json_schema={"type": "object"}) == {"ok": True}
    assert provider._format_mode == "json_object"


def test_provider_http_errors_map_to_typed_exceptions():
    from services.ai import (
        AIAuthError,
        AIRateLimitError,
        AITimeoutError,
        AIUnknownError,
        AIValidationError,
    )
    from services.ai.openaiCompatProvider import OpenAICompatProvider

    def _err(code):
        return urllib.error.HTTPError("http://x", code, "err", {},
                                      io.BytesIO(b'{"error": "boom"}'))

    cases = [
        (401, AIAuthError),
        (403, AIAuthError),
        (429, AIRateLimitError),
        (408, AITimeoutError),
        (504, AITimeoutError),
        (400, AIValidationError),
        (422, AIValidationError),
        (500, AIUnknownError),
    ]
    for code, exc_type in cases:
        mapped = OpenAICompatProvider._map_http_error(_err(code), "body")
        assert isinstance(mapped, exc_type), code


def test_provider_socket_timeout_maps_to_timeout_error(monkeypatch):
    from services.ai import AITimeoutError, OpenAICompatProvider

    def _timeout(*_a, **_k):
        raise socket.timeout("timed out")

    monkeypatch.setattr("urllib.request.urlopen", _timeout)
    provider = OpenAICompatProvider(base_url="http://localhost:9/v1")
    with pytest.raises(AITimeoutError):
        provider.generate_text(system="s", user="u")


def test_parse_outcomes_goes_through_the_configured_provider(api, monkeypatch):
    """POST /api/parse-outcomes must use get_provider() (no direct
    google.genai call) and honour its typed errors."""
    from services.ai import AIAuthError

    class StubProvider:
        def __init__(self):
            self.calls = []

        def generate_json(self, system, user, **kwargs):
            self.calls.append(kwargs)
            return {
                "course_outcomes": ["Explain how a stack works."],
                "lab_outcomes": ["Implement a stack in Python."],
            }

    stub = StubProvider()
    monkeypatch.setattr("services.ai.get_provider", lambda: stub)

    as_user(TEACHER_A)
    response = api.post("/api/parse-outcomes", json={"text": "CO1: Explain how a stack works."})
    assert response.status_code == 200
    rows = response.json()
    assert [r["code"] for r in rows] == ["CO1", "LO1"]
    assert stub.calls and stub.calls[0]["schema_name"] == "parsed_outcomes"

    # Provider auth failures surface as 503, never a stack trace.
    def _raise():
        raise AIAuthError("missing key")

    monkeypatch.setattr("services.ai.get_provider", _raise)
    response = api.post("/api/parse-outcomes", json={"text": "CO1: x"})
    assert response.status_code == 503
    assert "missing key" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 5. GET /api/ai/bank/mcqs is faculty-only
# ---------------------------------------------------------------------------

def test_ai_bank_mcqs_is_faculty_only(api):
    url = "/api/ai/bank/mcqs"

    as_user(STUDENT_A)
    assert api.get(url).status_code == 403

    as_user(ADMIN)
    assert api.get(url).status_code == 403

    as_user(TEACHER_A)
    response = api.get(url)
    assert response.status_code == 200
    assert response.json() == {"mcqs": []}

    # Unauthenticated callers still get 401.
    app.dependency_overrides.pop(get_current_user, None)
    assert api.get(url).status_code == 401


# ---------------------------------------------------------------------------
# 6. Per-user daily AI quotas
# ---------------------------------------------------------------------------

def test_student_daily_ai_quota_returns_429(api, monkeypatch):
    monkeypatch.setenv("AI_DAILY_QUOTA_STUDENT", "2")
    as_user(STUDENT_A)
    headers = _bearer(STUDENT_A)

    for _ in range(2):
        assert api.post("/api/flashcards", json=FLASHCARDS_PAYLOAD,
                        headers=headers).status_code == 200

    response = api.post("/api/flashcards", json=FLASHCARDS_PAYLOAD, headers=headers)
    assert response.status_code == 429
    detail = response.json()["detail"]
    assert "Daily AI quota" in detail
    assert "2 requests per day" in detail
    assert "resets at midnight UTC" in detail

    # Requests without a bearer token are skipped by the quota guard (the
    # route's own auth dependency still decides 200 vs 401).
    assert api.post("/api/flashcards", json=FLASHCARDS_PAYLOAD).status_code == 200


def test_faculty_daily_ai_quota_uses_the_faculty_budget(api, monkeypatch):
    monkeypatch.setenv("AI_DAILY_QUOTA_STUDENT", "1")
    monkeypatch.setenv("AI_DAILY_QUOTA_FACULTY", "3")
    as_user(TEACHER_A)
    headers = _bearer(TEACHER_A)

    for _ in range(3):
        assert api.post("/api/flashcards", json=FLASHCARDS_PAYLOAD,
                        headers=headers).status_code == 200

    response = api.post("/api/flashcards", json=FLASHCARDS_PAYLOAD, headers=headers)
    assert response.status_code == 429
    assert "3 requests per day" in response.json()["detail"]


def test_daily_ai_quota_rolls_over_at_utc_day(monkeypatch):
    monkeypatch.setenv("AI_DAILY_QUOTA_STUDENT", "1")

    authz.check_daily_ai_quota("user-x", "student")
    with pytest.raises(Exception) as exc:
        authz.check_daily_ai_quota("user-x", "student")
    assert getattr(exc.value, "status_code", None) == 429

    # Simulate midnight UTC: the stale counts must be dropped.
    authz._DAILY_STATE["day"] = "1999-01-01"
    authz.check_daily_ai_quota("user-x", "student")


def test_daily_ai_quota_can_be_disabled(monkeypatch):
    monkeypatch.setenv("AI_DAILY_QUOTA_STUDENT", "0")
    for _ in range(5):
        authz.check_daily_ai_quota("user-y", "student")


# ---------------------------------------------------------------------------
# 7. Housekeeping: env template + .gitattributes
# ---------------------------------------------------------------------------

def test_env_example_documents_new_configuration():
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    for key in (
        "ENVIRONMENT=development",
        "LLM_BASE_URL=",
        "LLM_MODEL=",
        "LLM_TIMEOUT_SECONDS",
        "AI_DAILY_QUOTA_STUDENT",
        "AI_DAILY_QUOTA_FACULTY",
    ):
        assert key in env_example, key
    # No secrets are committed in the template.
    assert "SECRET_KEY=\n" in env_example


def test_gitattributes_normalizes_line_endings():
    attrs = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "* text=auto eol=lf" in attrs
