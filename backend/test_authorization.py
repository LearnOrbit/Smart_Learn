"""Sprint 1 authorization regression tests.

Covers the approved route authorization policy:

* unauthenticated callers are rejected,
* students only reach their own records,
* faculty only reach resources inside their authorized scope,
* students can never write grades or other faculty-controlled fields,
* admin keeps institutional access.

Every check is performed against the database, never against client-supplied
IDs alone.
"""

import pytest

import database
from database import Assignment, Submission, StudentPerformance, User
from main import app, get_current_user
from database import get_db

ADMIN = {"id": "admin-1", "role": "admin", "email": "admin@example.com", "name": "Admin"}
TEACHER_A = {"id": "teacher-a", "role": "teacher", "email": "ta@example.com", "name": "Teacher A"}
TEACHER_B = {"id": "teacher-b", "role": "teacher", "email": "tb@example.com", "name": "Teacher B"}
STUDENT_A = {"id": "student-a", "role": "student", "email": "sa@example.com", "name": "Student A"}
STUDENT_B = {"id": "student-b", "role": "student", "email": "sb@example.com", "name": "Student B"}


@pytest.fixture
def authz_client(client, db_session):
    """Test client with modern (UUID) tables available in-memory."""
    database.Base.metadata.create_all(bind=db_session.get_bind())
    app.dependency_overrides[get_current_user] = lambda: ADMIN
    yield client
    app.dependency_overrides.pop(get_current_user, None)


def as_user(user):
    app.dependency_overrides[get_current_user] = lambda: user


def _seed_assignment(db_session, teacher_id="teacher-a", status="published"):
    assignment = Assignment(
        teacher_id=teacher_id,
        title="Sprint 1 assignment",
        description="desc",
        status=status,
        total_marks=10,
    )
    db_session.add(assignment)
    db_session.commit()
    db_session.refresh(assignment)
    return assignment


def _seed_submission(db_session, assignment_id, student_id):
    submission = Submission(
        assignment_id=assignment_id,
        student_id=student_id,
        content="answer",
    )
    db_session.add(submission)
    db_session.commit()
    db_session.refresh(submission)
    return submission


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

def test_public_health_endpoint_stays_public(authz_client):
    app.dependency_overrides.pop(get_current_user, None)
    assert authz_client.get("/health").status_code == 200


def test_protected_routes_reject_anonymous_callers(authz_client):
    app.dependency_overrides.pop(get_current_user, None)
    for path in ("/api/submissions", "/students/", "/api/analytics/students",
                 "/api/student-scores/student-a", "/api/reports/co-attainment"):
        assert authz_client.get(path).status_code == 401, path


def test_signup_cannot_grant_admin_role(authz_client, db_session):
    app.dependency_overrides.pop(get_current_user, None)
    response = authz_client.post("/auth/signup", json={
        "email": "sneaky@example.com",
        "password": "longenough",
        "name": "Sneaky",
        "role": "admin",
    })
    assert response.status_code == 403, response.text
    created = db_session.query(User).filter(User.email == "sneaky@example.com").first()
    assert created is None


# ---------------------------------------------------------------------------
# Legacy institutional routes
# ---------------------------------------------------------------------------

def test_legacy_student_crud_is_admin_only(authz_client):
    as_user(STUDENT_A)
    assert authz_client.get("/students/").status_code == 403
    assert authz_client.post(
        "/students/", json={"email": "new@example.com", "name": "New Student"}).status_code == 403
    assert authz_client.put("/students/1", json={"name": "x"}).status_code == 403
    assert authz_client.delete("/students/1").status_code == 403

    as_user(TEACHER_A)
    assert authz_client.get("/students/").status_code == 403

    as_user(ADMIN)
    assert authz_client.get("/students/").status_code == 200


def test_legacy_results_require_faculty_or_admin(authz_client):
    as_user(STUDENT_A)
    assert authz_client.get("/results/").status_code == 403
    assert authz_client.post("/results/", json={"submission_id": 1, "marks_obtained": 5}).status_code == 403

    as_user(TEACHER_A)
    assert authz_client.get("/results/").status_code == 200


def test_legacy_submissions_are_not_writable_by_students(authz_client):
    as_user(STUDENT_A)
    assert authz_client.post("/submissions/", json={"assessment_id": 1, "student_id": 1, "content": "x"}).status_code == 403
    assert authz_client.put("/submissions/1", json={"content": "x"}).status_code == 403


def test_outcome_and_mapping_routes_require_academic_scope(authz_client):
    as_user(STUDENT_A)
    for path in ("/program-outcomes/", "/course-outcomes/", "/co-po-mappings/",
                 "/assessments/", "/api/program-outcomes", "/api/co-po-mappings",
                 "/api/learning-outcomes"):
        assert authz_client.get(path).status_code == 403, path

    as_user(TEACHER_A)
    for path in ("/program-outcomes/", "/course-outcomes/", "/co-po-mappings",
                 "/assessments/", "/api/program-outcomes", "/api/co-po-mappings"):
        assert authz_client.get(path).status_code == 200, path


# ---------------------------------------------------------------------------
# Submissions: grading is faculty-controlled
# ---------------------------------------------------------------------------

def test_student_cannot_change_grades(authz_client, db_session):
    assignment = _seed_assignment(db_session)
    submission = _seed_submission(db_session, assignment.id, STUDENT_A["id"])

    as_user(STUDENT_A)
    response = authz_client.put(
        f"/api/submissions/{submission.id}", json={"marks": 100, "grade": "A+", "feedback": "full marks"})
    assert response.status_code == 403

    db_session.refresh(submission)
    assert submission.marks is None
    assert submission.grade is None
    assert submission.feedback is None


def test_faculty_cannot_grade_another_teachers_submission(authz_client, db_session):
    assignment = _seed_assignment(db_session, teacher_id=TEACHER_A["id"])
    submission = _seed_submission(db_session, assignment.id, STUDENT_A["id"])

    as_user(TEACHER_B)
    assert authz_client.put(
        f"/api/submissions/{submission.id}", json={"marks": 10}).status_code == 403

    as_user(TEACHER_A)
    assert authz_client.put(
        f"/api/submissions/{submission.id}", json={"marks": 10}).status_code == 200

    db_session.refresh(submission)
    assert submission.marks == 10


def test_student_submission_listing_is_scoped(authz_client, db_session):
    assignment = _seed_assignment(db_session)
    own = _seed_submission(db_session, assignment.id, STUDENT_A["id"])
    other = _seed_submission(db_session, assignment.id, STUDENT_B["id"])

    as_user(STUDENT_A)
    rows = authz_client.get("/api/submissions").json()
    ids = {row["id"] for row in rows}
    assert str(own.id) in ids
    assert str(other.id) not in ids

    # Another student's id can never be used to read someone else's work.
    response = authz_client.get(f"/api/submissions?student_id={STUDENT_B['id']}")
    assert response.status_code == 403 or all(
        row["id"] != str(other.id) for row in response.json())


def test_faculty_submission_listing_only_covers_own_assignments(authz_client, db_session):
    assignment = _seed_assignment(db_session, teacher_id=TEACHER_A["id"])
    submission = _seed_submission(db_session, assignment.id, STUDENT_A["id"])

    as_user(TEACHER_B)
    assert authz_client.get("/api/submissions").json() == []

    as_user(TEACHER_A)
    rows = authz_client.get("/api/submissions").json()
    assert {row["id"] for row in rows} == {str(submission.id)}


def test_grade_write_endpoints_require_faculty(authz_client, db_session):
    assignment = _seed_assignment(db_session)
    submission = _seed_submission(db_session, assignment.id, STUDENT_A["id"])

    as_user(STUDENT_A)
    assert authz_client.post(f"/api/re-evaluate/{submission.id}").status_code == 403
    assert authz_client.post(f"/api/evaluate-submission/{submission.id}").status_code == 403
    # Own evaluations remain readable, nobody else's.
    assert authz_client.get(f"/api/evaluations/{submission.id}").status_code in (200, 404)
    as_user(STUDENT_B)
    assert authz_client.get(f"/api/evaluations/{submission.id}").status_code == 403


# ---------------------------------------------------------------------------
# Analytics / student records
# ---------------------------------------------------------------------------

def test_student_analytics_requires_authentication(authz_client):
    app.dependency_overrides.pop(get_current_user, None)
    assert authz_client.get(f"/api/student-analytics/{STUDENT_A['id']}/quick").status_code == 401


def test_student_analytics_enforces_ownership(authz_client, db_session):
    perf = StudentPerformance(student_id=STUDENT_A["id"], attendance=80)
    db_session.add(perf)
    db_session.commit()

    as_user(STUDENT_A)
    assert authz_client.get(
        f"/api/student-analytics/{STUDENT_B['id']}/quick").status_code == 403
    assert authz_client.get(
        f"/api/student-analytics/{STUDENT_A['id']}/quick").status_code == 200


def test_student_scores_enforce_ownership(authz_client):
    as_user(STUDENT_A)
    assert authz_client.get(f"/api/student-scores/{STUDENT_B['id']}").status_code == 403


def test_analytics_student_list_requires_faculty_and_is_scoped(authz_client, db_session):
    for user in (User(id=STUDENT_A["id"], email=STUDENT_A["email"],
                      name=STUDENT_A["name"], role="student",
                      password_hash="x"),
                 User(id=STUDENT_B["id"], email=STUDENT_B["email"],
                      name=STUDENT_B["name"], role="student",
                      password_hash="x")):
        db_session.add(user)
    db_session.commit()

    as_user(STUDENT_A)
    assert authz_client.get("/api/analytics/students").status_code == 403

    as_user(TEACHER_B)
    response = authz_client.get("/api/analytics/students")
    assert response.status_code == 200
    # Teacher B owns no classrooms/assignments: no students are in scope.
    assert response.json()["count"] == 0


# ---------------------------------------------------------------------------
# Reports / exports / answer keys
# ---------------------------------------------------------------------------

def test_reports_require_faculty(authz_client):
    as_user(STUDENT_A)
    for path in ("/api/reports/student-performance-csv",
                 "/api/reports/co-attainment",
                 "/api/reports/po-attainment",
                 "/api/reports/accreditation-package"):
        assert authz_client.get(path).status_code == 403, path

    as_user(TEACHER_A)
    assert authz_client.get("/api/reports/co-attainment").status_code == 200


def test_model_solutions_are_hidden_from_students_and_peers(authz_client, db_session):
    assignment = _seed_assignment(db_session, teacher_id=TEACHER_A["id"])
    from database import ModelSolution
    db_session.add(ModelSolution(
        assignment_id=assignment.id, solution_text="the answer",
        created_by=TEACHER_A["id"]))
    db_session.commit()

    as_user(STUDENT_A)
    assert authz_client.get("/api/model-solutions").status_code == 403

    as_user(TEACHER_B)
    assert authz_client.get("/api/model-solutions").json() == []

    as_user(TEACHER_A)
    rows = authz_client.get("/api/model-solutions").json()
    assert len(rows) == 1
    assert rows[0]["solution_text"] == "the answer"


# ---------------------------------------------------------------------------
# Outcome parsing, attendance, tools
# ---------------------------------------------------------------------------

def test_outcome_parsing_is_faculty_only(authz_client):
    as_user(STUDENT_A)
    assert authz_client.post(
        "/api/parse-outcomes", json={"text": "LO1: define things"}).status_code == 403


def test_outcome_parsing_is_rate_limited(authz_client):
    import authz as authz_mod
    authz_mod.reset_rate_limits()
    as_user(TEACHER_A)
    allowed = 0
    for _ in range(12):
        if authz_client.post("/api/parse-outcomes", json={"text": "x"}).status_code == 429:
            break
        allowed += 1
    else:
        pytest.fail("rate limiter never triggered for outcome parsing")
    assert allowed <= 12


def test_attendance_writes_require_faculty(authz_client):
    as_user(STUDENT_A)
    response = authz_client.post(
        "/api/attendance/sessions", json={"title": "Lecture", "session_date": "2026-09-07"})
    assert response.status_code == 403


def test_faculty_tools_are_not_available_to_students(authz_client):
    as_user(STUDENT_A)
    assert authz_client.post("/api/tools/workload", json={
        "faculty": ["Prof. Smith"], "courses": ["CS101"], "weekly_hours": 30}).status_code == 403
    assert authz_client.post("/api/tools/communication-draft", json={
        "purpose": "deadline", "key_points": ["x"]}).status_code == 403

    # Student-appropriate tools remain available.
    assert authz_client.post("/api/tools/coding-assessment", json={
        "code": "print('ok')", "tests": "assert True"}).status_code == 200


# ---------------------------------------------------------------------------
# Coding assessment: static analysis only, never executes user code
# ---------------------------------------------------------------------------

def test_coding_assessment_never_executes_user_code():
    """Regression guard: tools_routes must stay static-only.

    The coding assessment parses/inspects submitted code; it must never call
    exec/eval/compile or spawn processes, otherwise an authenticated student
    could run arbitrary code on the server.
    """
    from pathlib import Path
    source = Path(__file__).with_name("tools_routes.py").read_text(encoding="utf-8")

    forbidden = (
        r"\bexec\s*\(",
        r"\beval\s*\(",
        r"(?<![\w.])compile\s*\(",  # bare compile(), not re.compile()
        r"\bsubprocess\b",
        r"\bos\.system\s*\(",
        r"\bos\.popen\s*\(",
        r"\b__import__\s*\(",
        r"\bpickle\.loads?\s*\(",
        r"\bimportlib\b",
    )
    import re
    for pattern in forbidden:
        assert re.search(pattern, source) is None, (
            f"tools_routes.py must not use {pattern!r} (user code must never be executed)")

    # Sanity: the endpoint exists and is authentication-gated.
    assert "@router.post(\"/coding-assessment\")" in source
    assert "Depends(_user)" in source
