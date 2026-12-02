"""Reusable authentication / authorization helpers.

These helpers deliberately work with the ``dict`` shape returned by
``main.get_current_user`` so they can be used from any route module
without importing ``main`` (which would create a circular import).

Policy summary (see docs/ROUTE_AUTHORIZATION_MATRIX.md):

* ``admin`` has institutional oversight.
* ``teacher`` (faculty) is scoped to classrooms they own and assignments
  they created.  Faculty may only see students who belong to one of those
  classrooms or who have submitted work for one of their assignments.
* ``student`` may only see their own records and published assignments in
  classrooms they belong to (legacy assignments without a DB classroom are
  treated as institution-wide published material).
* Resource-level checks are always performed against the database; IDs
  supplied by a client are never trusted on their own.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone
from typing import Iterable, Optional

from fastapi import HTTPException, status
from sqlalchemy import or_
from sqlalchemy.orm import Session

from database import (
    Assignment,
    Submission,
    StudentPerformance,
    Subject,
)
from database_classroom import Classroom, ClassroomMember

ADMIN_ROLE = "admin"
TEACHER_ROLE = "teacher"
STUDENT_ROLE = "student"

# Some deployments use institution-specific role names.  Treat them as
# administrative/faculty equivalents rather than silently denying them.
_ADMIN_EQUIVALENTS = {ADMIN_ROLE, "institution_admin", "super_admin"}
_FACULTY_EQUIVALENTS = {TEACHER_ROLE, "faculty", "instructor", "hod"}


# ---------------------------------------------------------------------------
# Role helpers
# ---------------------------------------------------------------------------

def is_admin(user: Optional[dict]) -> bool:
    return bool(user) and str(user.get("role") or "").lower() in _ADMIN_EQUIVALENTS


def is_faculty(user: Optional[dict]) -> bool:
    return bool(user) and (
        str(user.get("role") or "").lower() in _FACULTY_EQUIVALENTS
        or is_admin(user)
    )


def is_student(user: Optional[dict]) -> bool:
    return bool(user) and str(user.get("role") or "").lower() == STUDENT_ROLE


def require_authenticated(user: Optional[dict]) -> dict:
    if not user or not user.get("id"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    return user


def require_roles(user: Optional[dict], *roles: str) -> dict:
    """Require the current user to have one of ``roles``.

    ``admin`` always passes.  Role comparison is case-insensitive and
    accepts common faculty aliases for ``teacher``.
    """
    user = require_authenticated(user)
    if is_admin(user):
        return user
    allowed = {r.lower() for r in roles}
    if "teacher" in allowed or "faculty" in allowed:
        allowed |= _FACULTY_EQUIVALENTS
    if str(user.get("role") or "").lower() not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to perform this action",
        )
    return user


def require_admin(user: Optional[dict]) -> dict:
    user = require_authenticated(user)
    if not is_admin(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator access required",
        )
    return user


def require_faculty(user: Optional[dict]) -> dict:
    user = require_authenticated(user)
    if not is_faculty(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Faculty access required",
        )
    return user


def require_student(user: Optional[dict]) -> dict:
    return require_roles(user, STUDENT_ROLE)


def require_owner_or_admin(user: Optional[dict], owner_id: Optional[str]) -> dict:
    user = require_authenticated(user)
    if is_admin(user):
        return user
    if not owner_id or str(owner_id) != str(user.get("id")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the owner or an administrator may perform this action",
        )
    return user


# ---------------------------------------------------------------------------
# Faculty scope lookups
# ---------------------------------------------------------------------------

def owned_classroom_ids(db: Session, teacher_id: str) -> list[str]:
    rows = (
        db.query(Classroom.id)
        .filter(Classroom.teacher_id == teacher_id)
        .all()
    )
    return [row[0] for row in rows]


def faculty_student_ids(db: Session, teacher_id: str) -> set[str]:
    """Return every student id inside the teacher's academic scope.

    Scope is the union of:
      * students enrolled in a classroom owned by the teacher;
      * students who submitted work for an assignment created by the teacher;
      * students whose performance record was last updated by the teacher.
    """
    student_ids: set[str] = set()

    classroom_ids = owned_classroom_ids(db, teacher_id)
    if classroom_ids:
        rows = (
            db.query(ClassroomMember.student_id)
            .filter(ClassroomMember.classroom_id.in_(classroom_ids))
            .all()
        )
        student_ids.update(row[0] for row in rows if row[0])

    rows = (
        db.query(Submission.student_id)
        .join(Assignment, Assignment.id == Submission.assignment_id)
        .filter(Assignment.teacher_id == teacher_id)
        .all()
    )
    student_ids.update(row[0] for row in rows if row[0])

    rows = (
        db.query(StudentPerformance.student_id)
        .filter(StudentPerformance.updated_by == teacher_id)
        .all()
    )
    student_ids.update(row[0] for row in rows if row[0])

    return student_ids


def user_exists(db: Session, user_id: str) -> bool:
    from database import User

    return db.query(User.id).filter(User.id == user_id).first() is not None


# ---------------------------------------------------------------------------
# Student-record access
# ---------------------------------------------------------------------------

def can_access_student(db: Session, user: Optional[dict], student_id: str) -> bool:
    user = require_authenticated(user)
    if is_admin(user):
        return True
    if str(user.get("id")) == str(student_id):
        return True
    if is_faculty(user):
        return str(student_id) in faculty_student_ids(db, str(user.get("id")))
    return False


def assert_can_access_student(db: Session, user: Optional[dict], student_id: str) -> None:
    if not can_access_student(db, user, student_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to access this student's records",
        )


def scoped_student_ids(db: Session, user: Optional[dict]) -> Optional[set[str]]:
    """Return the set of students a user may see, or ``None`` for all.

    ``None`` means unrestricted (administrator).
    """
    user = require_authenticated(user)
    if is_admin(user):
        return None
    if is_student(user):
        return {str(user.get("id"))}
    return faculty_student_ids(db, str(user.get("id")))


# ---------------------------------------------------------------------------
# Classroom access
# ---------------------------------------------------------------------------

def can_manage_classroom(db: Session, user: Optional[dict], classroom: Classroom) -> bool:
    user = require_authenticated(user)
    if is_admin(user):
        return True
    return is_faculty(user) and str(classroom.teacher_id) == str(user.get("id"))


def assert_can_manage_classroom(db: Session, user: Optional[dict], classroom: Classroom) -> None:
    if not can_manage_classroom(db, user, classroom):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the class owner or an administrator may perform this action",
        )


def is_classroom_member(db: Session, student_id: str, classroom_id: str) -> bool:
    return (
        db.query(ClassroomMember.id)
        .filter(
            ClassroomMember.classroom_id == classroom_id,
            ClassroomMember.student_id == student_id,
        )
        .first()
        is not None
    )


def can_view_classroom(db: Session, user: Optional[dict], classroom: Classroom) -> bool:
    user = require_authenticated(user)
    if is_admin(user) or can_manage_classroom(db, user, classroom):
        return True
    return is_student(user) and is_classroom_member(
        db, str(user.get("id")), str(classroom.id)
    )


# ---------------------------------------------------------------------------
# Assignment / assessment access
# ---------------------------------------------------------------------------

def can_manage_assignment(db: Session, user: Optional[dict], assignment: Assignment) -> bool:
    user = require_authenticated(user)
    if is_admin(user):
        return True
    return is_faculty(user) and str(assignment.teacher_id) == str(user.get("id"))


def assert_can_manage_assignment(db: Session, user: Optional[dict], assignment: Assignment) -> None:
    if not can_manage_assignment(db, user, assignment):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the assignment owner or an administrator may perform this action",
        )


def student_can_view_assignment(db: Session, student_id: str, assignment: Assignment) -> bool:
    if str(assignment.status or "").lower() != "published":
        return False
    classroom_id = getattr(assignment, "classroom_id", None)
    if not classroom_id:
        # Legacy/institution-wide assignment: published material is visible.
        return True
    # If the classroom id corresponds to a real DB classroom, require
    # membership.  Older localStorage-only classroom ids cannot be checked
    # against membership, so they remain visible to preserve the existing
    # workflow until those ids are migrated.
    classroom = db.query(Classroom).filter(Classroom.id == classroom_id).first()
    if classroom is None:
        return True
    return is_classroom_member(db, student_id, str(classroom_id))


def can_view_assignment(db: Session, user: Optional[dict], assignment: Assignment) -> bool:
    user = require_authenticated(user)
    if is_admin(user) or can_manage_assignment(db, user, assignment):
        return True
    if is_student(user):
        return student_can_view_assignment(db, str(user.get("id")), assignment)
    return False


def assert_can_view_assignment(db: Session, user: Optional[dict], assignment: Assignment) -> None:
    if not can_view_assignment(db, user, assignment):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to access this assignment",
        )


def visible_assignment_query(db: Session, user: Optional[dict]):
    """Return a SQLAlchemy query of assignments visible to ``user``."""
    user = require_authenticated(user)
    query = db.query(Assignment)
    if is_admin(user):
        return query
    if is_faculty(user):
        return query.filter(Assignment.teacher_id == str(user.get("id")))
    # Student: published assignments only.  Membership filtering is applied
    # in Python where DB classroom rows exist (see student_can_view_assignment)
    # so legacy localStorage classrooms keep working.
    return query.filter(Assignment.status == "published")


# ---------------------------------------------------------------------------
# Submission / result access
# ---------------------------------------------------------------------------

def can_view_submission(db: Session, user: Optional[dict], submission: Submission) -> bool:
    user = require_authenticated(user)
    if is_admin(user):
        return True
    if is_student(user):
        return str(submission.student_id) == str(user.get("id"))
    assignment = (
        db.query(Assignment)
        .filter(Assignment.id == submission.assignment_id)
        .first()
    )
    return bool(assignment and can_manage_assignment(db, user, assignment))


def assert_can_view_submission(db: Session, user: Optional[dict], submission: Submission) -> None:
    if not can_view_submission(db, user, submission):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to access this submission",
        )


def assert_can_grade_submission(db: Session, user: Optional[dict], submission: Submission) -> None:
    """Only the owning faculty member (or admin) may change grades."""
    user = require_authenticated(user)
    assignment = (
        db.query(Assignment)
        .filter(Assignment.id == submission.assignment_id)
        .first()
    )
    if not assignment or not can_manage_assignment(db, user, assignment):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the course faculty or an administrator may grade this submission",
        )


# ---------------------------------------------------------------------------
# Subject / outcome access
# ---------------------------------------------------------------------------

def can_manage_subject(user: Optional[dict], subject: Optional[Subject]) -> bool:
    user = require_authenticated(user)
    if is_admin(user):
        return True
    return bool(
        is_faculty(user)
        and subject is not None
        and str(subject.created_by) == str(user.get("id"))
    )


def assert_can_manage_subject(user: Optional[dict], subject: Optional[Subject]) -> None:
    if not can_manage_subject(user, subject):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the subject owner or an administrator may perform this action",
        )


# ---------------------------------------------------------------------------
# Simple in-process rate limiting
# ---------------------------------------------------------------------------

_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[str, list[float]] = {}


def check_rate_limit(key: str, max_calls: int, window_seconds: float) -> None:
    """Raise HTTP 429 when ``key`` exceeds ``max_calls`` in the window.

    This is a per-process limiter intended for expensive endpoints such as
    outcome parsing and AI generation.  A shared store (Redis) is required
    for multi-worker deployments; until then this still prevents a single
    caller from exhausting the provider quota.
    """
    now = time.monotonic()
    with _RATE_LOCK:
        bucket = _RATE_BUCKETS.setdefault(key, [])
        cutoff = now - window_seconds
        while bucket and bucket[0] < cutoff:
            bucket.pop(0)
        if len(bucket) >= max_calls:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many requests. Please wait a moment and try again.",
            )
        bucket.append(now)


def reset_rate_limits() -> None:
    """Test helper: clear all limiter buckets and daily AI quota counters."""
    with _RATE_LOCK:
        _RATE_BUCKETS.clear()
    with _DAILY_LOCK:
        _DAILY_STATE["day"] = None
        _DAILY_STATE["counts"] = {}


# ---------------------------------------------------------------------------
# Per-user daily AI quota (separate from the short sliding-window limiter)
# ---------------------------------------------------------------------------

# Keyed by UTC date so the budget resets at midnight UTC; guarded by its own
# lock because the middleware calls it on every guarded AI request.
_DAILY_LOCK = threading.Lock()
_DAILY_STATE: dict = {"day": None, "counts": {}}


def _daily_quota(role: Optional[str]) -> int:
    """Daily AI budget for ``role``, read from the environment each call.

    ``AI_DAILY_QUOTA_STUDENT`` (default 100) applies to students and to
    tokens issued before the role claim existed; ``AI_DAILY_QUOTA_FACULTY``
    (default 500) applies to faculty and administrators.  A value ``<= 0``
    disables the quota entirely.
    """
    faculty = is_faculty({"role": role})
    name = "AI_DAILY_QUOTA_FACULTY" if faculty else "AI_DAILY_QUOTA_STUDENT"
    default = "500" if faculty else "100"
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return int(default)


def check_daily_ai_quota(user_id: str, role: Optional[str] = None) -> None:
    """Raise HTTP 429 once ``user_id`` exhausts their daily AI budget.

    The budget is shared across every guarded AI endpoint (/api/tools,
    /api/chat, /api/study-material, /api/flashcards, /api/re-evaluate and
    /api/extract-text) and resets at 00:00 UTC.  It complements (and does
    not replace) the short-window :func:`check_rate_limit`.
    """
    limit = _daily_quota(role)
    if limit <= 0:
        return  # quota disabled by configuration
    today = datetime.now(timezone.utc).date().isoformat()
    key = f"{user_id}:{today}"
    with _DAILY_LOCK:
        if _DAILY_STATE["day"] != today:
            # New UTC day: the old counts are stale, drop them all.
            _DAILY_STATE["day"] = today
            _DAILY_STATE["counts"] = {}
        counts = _DAILY_STATE["counts"]
        used = counts.get(key, 0)
        if used >= limit:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Daily AI quota reached ({limit} requests per day). "
                    "Your quota resets at midnight UTC — try again tomorrow "
                    "or contact your administrator to raise the limit."
                ),
            )
        counts[key] = used + 1
