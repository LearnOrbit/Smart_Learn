"""Sprint 1 remainder regression tests.

Covers the second hardening pass:

1. authenticated file downloads (the static ``/uploads`` mount was removed),
2. classroom archive/unarchive/delete restricted to the owning teacher,
3. faculty-only + owner-scoped grading / analytics writes,
4. opt-in default-user seeding and test-environment isolation,
5. API docs disabled outside development,
6. per-user rate limits and a hard timeout on expensive endpoints,
7. no duplicate route definitions and no unused AI SDK dependency.
"""

import os
import time
from collections import Counter
from pathlib import Path
from urllib.parse import quote

import pytest

import authz
import database
from auth import create_access_token
from database import (
    Assignment,
    ModelSolution,
    Question,
    QuestionEvaluation,
    Submission,
)
from database_classroom import Classroom, ClassroomMember
from main import app, get_current_user

import main as main_mod

ADMIN = {"id": "admin-1", "role": "admin", "email": "admin@example.com", "name": "Admin"}
TEACHER_A = {"id": "teacher-a", "role": "teacher", "email": "ta@example.com", "name": "Teacher A"}
TEACHER_B = {"id": "teacher-b", "role": "teacher", "email": "tb@example.com", "name": "Teacher B"}
STUDENT_A = {"id": "student-a", "role": "student", "email": "sa@example.com", "name": "Student A"}
STUDENT_B = {"id": "student-b", "role": "student", "email": "sb@example.com", "name": "Student B"}


@pytest.fixture
def api(client, db_session):
    """Test client with the modern (UUID) tables available in-memory."""
    database.Base.metadata.create_all(bind=db_session.get_bind())
    yield client


def as_user(user):
    app.dependency_overrides[get_current_user] = lambda: user


def as_anonymous():
    app.dependency_overrides.pop(get_current_user, None)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _seed_assignment(db, teacher_id=TEACHER_A["id"], status="published"):
    assignment = Assignment(
        teacher_id=teacher_id,
        title="Sprint 1 remainder",
        description="desc",
        status=status,
        total_marks=10,
    )
    db.add(assignment)
    db.commit()
    db.refresh(assignment)
    return assignment


def _seed_submission(db, assignment_id, student_id, pdf_path=None, image_path=None):
    submission = Submission(
        assignment_id=assignment_id,
        student_id=student_id,
        content="answer",
        pdf_path=pdf_path,
        image_path=image_path,
    )
    db.add(submission)
    db.commit()
    db.refresh(submission)
    return submission


def _seed_classroom(db, teacher_id, code):
    classroom = Classroom(code=code, name="Class", teacher_id=teacher_id, teacher_name="T")
    db.add(classroom)
    db.commit()
    db.refresh(classroom)
    return classroom


def _write_upload(root: Path, rel: str, content: bytes = b"%PDF-1.4 test-bytes") -> Path:
    target = Path(root) / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    return target


@pytest.fixture
def uploads_dir(tmp_path, monkeypatch):
    """Point main.UPLOADS_DIR at a per-test temp directory."""
    monkeypatch.setattr(main_mod, "UPLOADS_DIR", str(tmp_path))
    return tmp_path


# ---------------------------------------------------------------------------
# 1. Authorized file downloads (static mount removed)
# ---------------------------------------------------------------------------

def test_static_uploads_mount_is_gone(api):
    """GET /uploads/<file> must 404 even for files that exist on disk."""
    uploads = Path(__file__).with_name("uploads")
    existing = next((p for p in uploads.rglob("*") if p.is_file()), None)
    if existing is None:
        pytest.skip("no uploaded files present locally")
    rel = existing.relative_to(uploads).as_posix()
    assert api.get(f"/uploads/{quote(rel)}").status_code == 404


def test_submission_files_are_scoped(api, db_session, uploads_dir):
    assignment = _seed_assignment(db_session)
    submission = _seed_submission(
        db_session, assignment.id, STUDENT_A["id"],
        pdf_path="submissions/a.pdf", image_path="student-a/pic.png")
    _write_upload(uploads_dir, "submissions/a.pdf", b"PDF-BYTES")
    _write_upload(uploads_dir, "student-a/pic.png", b"PNG-BYTES")
    url = f"/api/files/submissions/{submission.id}"

    as_anonymous()
    assert api.get(url).status_code == 401

    # Student: own submission only.
    as_user(STUDENT_A)
    response = api.get(url)
    assert response.status_code == 200
    assert response.content == b"PDF-BYTES"
    assert api.get(f"{url}?field=image").content == b"PNG-BYTES"

    as_user(STUDENT_B)
    assert api.get(url).status_code == 403

    # Teacher: only submissions of their own assignments.
    as_user(TEACHER_B)
    assert api.get(url).status_code == 403

    as_user(TEACHER_A)
    assert api.get(url).status_code == 200

    as_user(ADMIN)
    assert api.get(url).status_code == 200


def test_solution_files_are_teacher_only(api, db_session, uploads_dir):
    assignment = _seed_assignment(db_session, teacher_id=TEACHER_A["id"])
    solution = ModelSolution(
        assignment_id=assignment.id,
        solution_text="the answer",
        created_by=TEACHER_A["id"],
        file_path="solutions/sol.pdf",
    )
    db_session.add(solution)
    db_session.commit()
    db_session.refresh(solution)
    _write_upload(uploads_dir, "solutions/sol.pdf", b"SOLUTION-BYTES")
    url = f"/api/files/solutions/{solution.id}"

    as_anonymous()
    assert api.get(url).status_code == 401

    as_user(STUDENT_A)
    assert api.get(url).status_code == 403

    as_user(TEACHER_B)
    assert api.get(url).status_code == 403

    as_user(TEACHER_A)
    response = api.get(url)
    assert response.status_code == 200
    assert response.content == b"SOLUTION-BYTES"

    as_user(ADMIN)
    assert api.get(url).status_code == 200


def test_material_files_require_classroom_affiliation(api, db_session, uploads_dir):
    _write_upload(uploads_dir, "material_abc123.pdf", b"MATERIAL-BYTES")
    url = "/api/files/materials/material_abc123.pdf"

    as_anonymous()
    assert api.get(url).status_code == 401

    # Student who joined no classroom: denied.
    as_user(STUDENT_A)
    assert api.get(url).status_code == 403

    # A classroom owner (teacher) is a classroom affiliate.
    classroom = _seed_classroom(db_session, TEACHER_B["id"], "MAT001")
    as_user(TEACHER_B)
    assert api.get(url).status_code == 200

    # A student who joined a classroom becomes one too.
    db_session.add(ClassroomMember(
        classroom_id=classroom.id, student_id=STUDENT_A["id"], student_name="A"))
    db_session.commit()
    as_user(STUDENT_A)
    response = api.get(url)
    assert response.status_code == 200
    assert response.content == b"MATERIAL-BYTES"

    # A student who joined no classroom remains denied.
    as_user(STUDENT_B)
    assert api.get(url).status_code == 403


def test_file_endpoint_rejects_unknown_kinds_missing_and_traversal(api, uploads_dir):
    _write_upload(uploads_dir, "ok.pdf", b"OK")
    # A secret OUTSIDE the uploads directory must never be reachable.
    secret = Path(uploads_dir).parent / "secret.txt"
    secret.write_bytes(b"TOP-SECRET")

    as_user(ADMIN)
    assert api.get("/api/files/bogus/anything").status_code == 404
    assert api.get("/api/files/submissions/does-not-exist").status_code == 404
    assert api.get("/api/files/materials/does-not-exist.pdf").status_code == 404
    # ".." resolves to the parent directory (not a file) -> 404.
    assert api.get("/api/files/materials/..").status_code == 404
    # Encoded path traversal must be refused by the realpath guard.
    assert api.get("/api/files/materials/..%5Csecret.txt").status_code == 404
    assert api.get("/api/files/materials/..%2Fsecret.txt").status_code == 404
    # Sanity: an authorized material still downloads.
    assert api.get("/api/files/materials/ok.pdf").status_code == 200
    assert secret.exists()


# ---------------------------------------------------------------------------
# 2. Classroom archive / unarchive / delete: owning teacher only
# ---------------------------------------------------------------------------

def test_classroom_archive_unarchive_delete_require_owning_teacher(api, db_session):
    classroom = _seed_classroom(db_session, TEACHER_A["id"], "OWN001")

    as_anonymous()
    assert api.patch(f"/api/classrooms/{classroom.id}/archive").status_code == 401

    as_user(TEACHER_B)
    assert api.patch(f"/api/classrooms/{classroom.id}/archive").status_code == 403
    assert api.patch(f"/api/classrooms/{classroom.id}/unarchive").status_code == 403
    assert api.delete(f"/api/classrooms/{classroom.id}").status_code == 403

    as_user(STUDENT_A)
    assert api.patch(f"/api/classrooms/{classroom.id}/archive").status_code == 403
    assert api.delete(f"/api/classrooms/{classroom.id}").status_code == 403

    # Admins are not the owner: policy says owner only.
    as_user(ADMIN)
    assert api.patch(f"/api/classrooms/{classroom.id}/archive").status_code == 403

    as_user(TEACHER_A)
    assert api.patch(f"/api/classrooms/{classroom.id}/archive").status_code == 200
    db_session.refresh(classroom)
    assert classroom.archived is True

    assert api.patch(f"/api/classrooms/{classroom.id}/unarchive").status_code == 200
    db_session.refresh(classroom)
    assert classroom.archived is False

    assert api.delete(f"/api/classrooms/{classroom.id}").status_code == 200
    assert db_session.query(Classroom).filter(
        Classroom.id == classroom.id).first() is None


# ---------------------------------------------------------------------------
# 3. Faculty-only, owner-scoped writes
# ---------------------------------------------------------------------------

def _seed_evaluation(db):
    assignment = _seed_assignment(db, teacher_id=TEACHER_A["id"])
    question = Question(
        assignment_id=assignment.id, question_number=1,
        question_text="Explain X", marks=10)
    db.add(question)
    db.commit()
    db.refresh(question)
    submission = _seed_submission(db, assignment.id, STUDENT_A["id"])
    evaluation = QuestionEvaluation(
        submission_id=submission.id, question_id=question.id,
        ai_score=5, final_score=5, max_marks=10)
    db.add(evaluation)
    db.commit()
    db.refresh(evaluation)
    return evaluation


def test_evaluation_override_is_faculty_and_owner_scoped(api, db_session):
    evaluation = _seed_evaluation(db_session)
    url = f"/api/evaluations/{evaluation.id}/override"

    as_anonymous()
    assert api.put(url, json={"final_score": 9}).status_code == 401

    as_user(STUDENT_A)
    assert api.put(url, json={"final_score": 9}).status_code == 403

    as_user(STUDENT_B)
    assert api.put(url, json={"final_score": 9}).status_code == 403

    as_user(TEACHER_B)
    assert api.put(url, json={"final_score": 9}).status_code == 403

    as_user(TEACHER_A)
    response = api.put(url, json={"final_score": 9, "feedback": "better"})
    assert response.status_code == 200
    db_session.refresh(evaluation)
    assert evaluation.final_score == 9
    assert evaluation.teacher_override == 9


@pytest.mark.skipif(not main_mod.LES_AVAILABLE, reason="LES engine not installed")
def test_les_snapshot_is_faculty_only_and_owner_scoped(api, db_session):
    classroom = _seed_classroom(db_session, TEACHER_A["id"], "LES001")
    db_session.add(ClassroomMember(
        classroom_id=classroom.id, student_id=STUDENT_A["id"], student_name="A"))
    db_session.commit()

    payload = {
        "student_id": STUDENT_A["id"],
        "post_score": 70.0,
        "student_data": {
            "attendance": 80.0, "assignment_scores": 70.0,
            "internal_assessment": 70.0, "lab_performance": 70.0,
            "study_hours": 2.0, "concept_mastery": 60.0,
        },
    }

    as_anonymous()
    assert api.post("/api/analytics/les-snapshot", json=payload).status_code == 401

    # Students can no longer write LES data — not even for themselves.
    as_user(STUDENT_A)
    assert api.post("/api/analytics/les-snapshot", json=payload).status_code == 403
    as_user(STUDENT_B)
    assert api.post("/api/analytics/les-snapshot", json=payload).status_code == 403

    # Faculty outside the student's scope are denied.
    as_user(TEACHER_B)
    assert api.post("/api/analytics/les-snapshot", json=payload).status_code == 403

    # The scoped owning teacher may write.
    as_user(TEACHER_A)
    response = api.post("/api/analytics/les-snapshot", json=payload)
    assert response.status_code == 200
    assert "les" in response.json()


@pytest.mark.skipif(not main_mod.LES_AVAILABLE, reason="LES engine not installed")
def test_log_intervention_is_faculty_only_and_owner_scoped(api, db_session):
    classroom = _seed_classroom(db_session, TEACHER_A["id"], "INT001")
    db_session.add(ClassroomMember(
        classroom_id=classroom.id, student_id=STUDENT_A["id"], student_name="A"))
    db_session.commit()

    payload = {
        "student_id": STUDENT_A["id"],
        "les_at_intervention": 1.5,
        "risk_at_intervention": "Moderate",
        "weak_concepts": ["algebra"],
        "advisory_plan": "Practice daily for 30 minutes.",
    }

    as_anonymous()
    assert api.post("/api/analytics/log-intervention", json=payload).status_code == 401

    as_user(STUDENT_A)
    assert api.post("/api/analytics/log-intervention", json=payload).status_code == 403
    as_user(STUDENT_B)
    assert api.post("/api/analytics/log-intervention", json=payload).status_code == 403
    as_user(TEACHER_B)
    assert api.post("/api/analytics/log-intervention", json=payload).status_code == 403

    as_user(TEACHER_A)
    response = api.post("/api/analytics/log-intervention", json=payload)
    assert response.status_code == 200
    assert response.json()["student_id"] == STUDENT_A["id"]


# ---------------------------------------------------------------------------
# 4. Opt-in seeding + test-environment isolation
# ---------------------------------------------------------------------------

def _import_time_session():
    from database import SessionLocal
    return SessionLocal()


def _clear_import_time_users():
    from database import User
    db = _import_time_session()
    try:
        db.query(User).delete()
        db.commit()
    finally:
        db.close()


def _import_time_user_count():
    from database import User
    db = _import_time_session()
    try:
        return db.query(User).count()
    finally:
        db.close()


def test_conftest_isolates_the_test_environment():
    assert os.environ["DATABASE_URL"] == "sqlite:///:memory:"
    assert os.environ["ENVIRONMENT"] == "test"
    assert os.environ["SEED_DEFAULT_USERS"] == "false"


def test_auth_treats_test_environment_as_non_production():
    import auth
    assert auth._IS_PRODUCTION is False
    # The dev fallback may exist, but its value is never asserted/printed.
    assert bool(auth.SECRET_KEY)


def test_default_user_seeding_is_explicit_opt_in(monkeypatch):
    _clear_import_time_users()
    try:
        # ENVIRONMENT=test: never seed.
        monkeypatch.setenv("ENVIRONMENT", "test")
        monkeypatch.delenv("SEED_DEFAULT_USERS", raising=False)
        main_mod._seed_default_users()
        assert _import_time_user_count() == 0

        # ENVIRONMENT=production: never seed.
        monkeypatch.setenv("ENVIRONMENT", "production")
        main_mod._seed_default_users()
        assert _import_time_user_count() == 0

        # ENVIRONMENT unset: never seed (must be EXPLICITLY "development").
        monkeypatch.delenv("ENVIRONMENT", raising=False)
        monkeypatch.delenv("APP_ENV", raising=False)
        main_mod._seed_default_users()
        assert _import_time_user_count() == 0

        # SEED_DEFAULT_USERS=false also disables seeding.
        monkeypatch.setenv("ENVIRONMENT", "development")
        monkeypatch.setenv("SEED_DEFAULT_USERS", "false")
        main_mod._seed_default_users()
        assert _import_time_user_count() == 0

        # Explicit development + seeding allowed: creates the two defaults.
        monkeypatch.delenv("SEED_DEFAULT_USERS", raising=False)
        main_mod._seed_default_users()
        assert _import_time_user_count() == 2
    finally:
        _clear_import_time_users()


# ---------------------------------------------------------------------------
# 5. API docs disabled outside development
# ---------------------------------------------------------------------------

def test_api_docs_are_disabled_outside_development(api):
    assert app.docs_url is None
    assert app.redoc_url is None
    assert app.openapi_url is None
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert api.get(path).status_code == 404, path


# ---------------------------------------------------------------------------
# 6. Rate limits + hard timeout on expensive endpoints
# ---------------------------------------------------------------------------

def test_guarded_path_groups_cover_required_endpoints():
    guard = main_mod._RequestGuardsMiddleware(app=lambda *a, **k: None)
    guarded = (
        "/api/tools/coding-assessment",
        "/api/tools/wellness-support",
        "/api/chat",
        "/api/study-material",
        "/api/flashcards",
        "/api/re-evaluate/some-id",
        "/api/re-evaluate-assignment/some-id",
        "/api/extract-text/pdf",
        "/api/extract-text/image",
    )
    for path in guarded:
        assert guard._match(path) is not None, path
    for path in ("/health", "/auth/login", "/api/submissions",
                 "/api/files/submissions/x", "/api/analytics/students"):
        assert guard._match(path) is None, path


def test_expensive_endpoints_rate_limit_each_user(api):
    authz.reset_rate_limits()
    as_user(STUDENT_A)
    headers = {"Authorization": f"Bearer {create_access_token(data={'sub': 'rate-user-1'})}"}
    body = {"code": "print('ok')", "tests": "assert True"}

    statuses = [
        api.post("/api/tools/coding-assessment", json=body, headers=headers).status_code
        for _ in range(62)
    ]
    assert statuses[:60] == [200] * 60, statuses
    assert statuses[60] == 429 and statuses[61] == 429

    # A different user still has their own budget.
    other = {"Authorization": f"Bearer {create_access_token(data={'sub': 'rate-user-2'})}"}
    assert api.post(
        "/api/tools/coding-assessment", json=body, headers=other).status_code == 200

    # Without a token the request is rejected by authentication (401), and
    # dependency-overridden tests are not throttled.
    assert api.post("/api/tools/coding-assessment", json=body).status_code == 200


def test_guarded_endpoints_enforce_a_hard_timeout(api, monkeypatch):
    import tools_routes

    as_user(STUDENT_A)

    def _slow(*args, **kwargs):
        time.sleep(0.6)
        return False

    monkeypatch.setattr(tools_routes, "_is_crisis_message", _slow)
    monkeypatch.setenv("REQUEST_TIMEOUT_SECONDS", "0.1")

    started = time.monotonic()
    response = api.post("/api/tools/wellness-support", json={"message": "hello"})
    elapsed = time.monotonic() - started

    assert response.status_code == 504, response.text
    assert response.json()["detail"] == "Request timed out"
    assert elapsed < 5

    # Paths outside the guarded groups are unaffected by the timeout.
    assert api.get("/health").status_code == 200


# ---------------------------------------------------------------------------
# 7. Duplicate routes + unused dependency
# ---------------------------------------------------------------------------

def test_no_duplicate_route_definitions():
    keys = []
    for route in app.routes:
        methods = getattr(route, "methods", None)
        if not methods:
            continue
        key = (
            tuple(sorted(m for m in methods if m not in ("HEAD", "OPTIONS"))),
            route.path,
        )
        keys.append(key)
    duplicates = [key for key, count in Counter(keys).items() if count > 1]
    assert duplicates == [], f"duplicate route registrations: {duplicates}"


def test_served_endpoints_after_deduplication(api):
    """The surviving registrations still answer correctly."""
    as_user(STUDENT_A)
    assert api.get("/api/student/assignments").status_code == 200
    assert api.get("/api/submissions").status_code == 200

    as_user(TEACHER_B)
    response = api.get("/api/analytics/students")
    assert response.status_code == 200
    assert response.json()["count"] == 0


def test_unused_anthropic_dependency_removed():
    backend = Path(__file__).parent
    requirements = (backend / "requirements.txt").read_text(encoding="utf-8")
    assert "anthropic" not in requirements.lower()
    for py_file in backend.glob("*.py"):
        if py_file.name == Path(__file__).name:
            continue  # this test file names the SDK explicitly
        source = py_file.read_text(encoding="utf-8", errors="ignore")
        assert "anthropic" not in source, f"{py_file.name} references anthropic"
