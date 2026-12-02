import asyncio
import json
import logging
import mimetypes
# pyrefly: ignore [missing-import]
from fastapi import FastAPI, Depends, HTTPException, status, Header, UploadFile, File as FastAPIFile, Form
# pyrefly: ignore [missing-import]
from fastapi.middleware.cors import CORSMiddleware
# pyrefly: ignore [missing-import]
from fastapi.responses import FileResponse
# pyrefly: ignore [missing-import]
from sqlalchemy.orm import Session
# pyrefly: ignore [missing-import]
from sqlalchemy import func

logger = logging.getLogger("main")

import os as _os
# pyrefly: ignore [missing-import]
from dotenv import load_dotenv
_ENV_PATH = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), ".env")
load_dotenv(_ENV_PATH, override=False)
from database import engine, get_db, Base, Subject, ProgramOutcome, CourseOutcome, LearningOutcome, User, SessionLocal, StudentPerformance, Assignment as DBAssignment, AssignmentLOMapping, Submission as DBSubmission, COPOMappingActive, Question as DBQuestion, ModelSolution as DBModelSolution, QuestionEvaluation as DBQuestionEvaluation, Announcement, PastPaperQuestion, ResearchTrend, AttendanceSession, AttendanceRecord

import database_classroom  # noqa: F401
from models import (
    Student, Course,
    COPOMapping, Assessment, Submission, Result,
)
import schemas
from auth import hash_password, verify_password, create_access_token, decode_access_token
from outcome_parser import parse_outcomes
try:
    from ml_models import ml_pipeline
    from ai_advisory import (
        generate_study_plan,
        generate_concept_reinforcement,
        identify_gaps,
        generate_mini_project,
        generate_adaptive_schedule,
        generate_intervention_evaluation,
    )
    ML_AVAILABLE = True
except ImportError:
    ml_pipeline = None  # type: ignore
    ML_AVAILABLE = False
try:
    from les_engine import (
        save_les_snapshot, get_les_history,
        log_intervention, manual_retrain
    )
    from statistical_validation import (
        run_statistical_validation, evaluate_current_model
    )
    from new_endpoints import (
        create_les_snapshot_endpoint,
        get_les_history_endpoint,
        log_intervention_endpoint,
        retrain_endpoint,
        statistical_validation_endpoint,
        model_status_endpoint,
    )
    LES_AVAILABLE = True
except ImportError as e:
    print(f"Warning: LES Engine not available: {e}")
    LES_AVAILABLE = False

try:
    from student_analytics import process_student_analytics
    ANALYTICS_AVAILABLE = True
except ImportError:
    ANALYTICS_AVAILABLE = False
from typing import Optional, Dict
import os
import uuid as uuid_mod
from datetime import datetime, timezone, timedelta
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import authz
from authz import (
    require_roles,
    require_admin,
    require_faculty,
    assert_can_access_student,
    assert_can_manage_assignment,
    assert_can_view_assignment,
    assert_can_view_submission,
    assert_can_grade_submission,
    assert_can_manage_classroom,
    assert_can_manage_subject,
    scoped_student_ids,
    visible_assignment_query,
    check_rate_limit,
    is_admin,
    is_faculty,
    is_student,
)

# Create all tables (only in production/development, not in tests)
try:
    Base.metadata.create_all(bind=engine)
except Exception as e:
    # If table creation fails (e.g., in tests), that's ok
    # conftest.py will handle test database setup
    pass

# Seed default users if the users table is empty


def _seed_default_users():
    # OPT-IN ONLY: predictable default accounts are created exclusively when
    # ENVIRONMENT is explicitly set to "development".  Tests, staging and
    # production never seed.  SEED_DEFAULT_USERS=false additionally disables
    # seeding (conftest.py sets both before importing this module).
    _env = os.getenv("ENVIRONMENT", os.getenv("APP_ENV", "")).strip().lower()
    if _env != "development":
        return
    if os.getenv("SEED_DEFAULT_USERS", "true").lower() in {"0", "false", "no"}:
        return
    db = SessionLocal()
    try:
        if db.query(User).count() == 0:
            from auth import hash_password as _hp
            defaults = [
                User(email="teacher@academiq.com", name="Default Teacher",
                     password_hash=_hp("teacher123"), role="teacher"),
                User(email="student@academiq.com", name="Default Student",
                     password_hash=_hp("student123"), role="student"),
            ]
            db.add_all(defaults)
            db.commit()
            print(
                "Seeded default users (teacher@academiq.com / teacher123, student@academiq.com / student123)")
    except Exception as e:
        db.rollback()
        print(f"Warning: Could not seed default users: {e}")
    finally:
        db.close()


_seed_default_users()

def _docs_paths() -> tuple:
    """Return (docs_url, redoc_url, openapi_url) or (None, None, None).

    The interactive API docs are a development convenience only: they are
    enabled when — and ONLY when — ENVIRONMENT is explicitly
    "development" (case/whitespace-insensitive).  An unset value, "test",
    "staging" or "production" all keep /docs, /redoc and /openapi.json
    disabled (404), so the full route catalogue is never exposed outside
    local development.  The legacy APP_ENV alias is deliberately NOT
    honoured here: only ENVIRONMENT gates the docs.
    """
    env = os.getenv("ENVIRONMENT", "").strip().lower()
    if env == "development":
        return "/docs", "/redoc", "/openapi.json"
    return None, None, None


_DOCS_URL, _REDOC_URL, _OPENAPI_URL = _docs_paths()

app = FastAPI(
    title="Academic Process Automation API",
    description="FastAPI backend for hybrid AI-based academic system",
    version="1.0.0",
    docs_url=_DOCS_URL,
    redoc_url=_REDOC_URL,
    openapi_url=_OPENAPI_URL,
)

# ── Request guards for expensive endpoints ─────────────────────────────────
# Registered BEFORE the CORS middleware (added below) so every guard response
# (429/504) still carries CORS headers and stays readable in the browser.

_GUARDED_PATH_PREFIXES = (
    # (group name, path prefix, max calls per user per window)
    ("tools", "/api/tools", 60),
    ("chat", "/api/chat", 20),
    ("study-material", "/api/study-material", 15),
    ("flashcards", "/api/flashcards", 15),
    ("re-evaluate", "/api/re-evaluate", 10),
    ("extract-text", "/api/extract-text", 20),
)
_GUARDED_WINDOW_SECONDS = 60.0


class _RequestGuardsMiddleware:
    """Per-user rate limit + daily AI quota (``authz``) + hard request timeout.

    Guards only the path prefixes in ``_GUARDED_PATH_PREFIXES``:
    ``/api/tools/*``, ``/api/chat``, ``/api/study-material``,
    ``/api/flashcards``, ``/api/re-evaluate*`` and ``/api/extract-text/*``.

    * Rate limit: ``authz.check_rate_limit`` (short sliding window).
    * Daily quota: ``authz.check_daily_ai_quota`` — a per-user budget for
      the UTC day, configured with ``AI_DAILY_QUOTA_STUDENT`` (default
      100) and ``AI_DAILY_QUOTA_FACULTY`` (default 500); the role comes
      from the JWT ``role`` claim (issued at login).
    * Timeout: read per request from ``REQUEST_TIMEOUT_SECONDS``
      (default 30s, ``<= 0`` disables it) so it can be tuned at runtime.
    """

    def __init__(self, app, groups=_GUARDED_PATH_PREFIXES,
                 window_seconds=_GUARDED_WINDOW_SECONDS):
        self.app = app
        self.groups = groups
        self.window_seconds = window_seconds

    def _match(self, path: str):
        for name, prefix, max_calls in self.groups:
            if path == prefix or path.startswith(prefix + "/") or path.startswith(prefix + "-"):
                return name, max_calls
        return None

    @staticmethod
    def _token_payload(scope) -> Optional[dict]:
        """Return the decoded JWT (``sub`` + ``role``) when a valid bearer
        token exists; ``None`` for anonymous or invalid tokens."""
        for raw_key, raw_value in scope.get("headers") or []:
            if raw_key.lower() == b"authorization":
                parts = raw_value.decode("latin-1").split()
                if len(parts) == 2 and parts[0].lower() == "bearer":
                    payload = decode_access_token(parts[1])
                    if payload and payload.get("sub"):
                        return payload
        return None

    @staticmethod
    def _timeout_seconds() -> float:
        try:
            value = float(os.getenv("REQUEST_TIMEOUT_SECONDS", "30"))
        except (TypeError, ValueError):
            return 30.0
        return value if value > 0 else 0.0

    @staticmethod
    async def _send_json(send, status_code: int, detail: str) -> None:
        body = json.dumps({"detail": detail}).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        matched = self._match(scope.get("path", ""))
        if matched is None:
            await self.app(scope, receive, send)
            return
        group, max_calls = matched

        # 1) Per-user rate limit, then the per-user daily AI budget.
        #    Anonymous or invalid tokens fall through to the route's
        #    authentication dependency, which rejects them (401), so
        #    unauthenticated callers are never throttled into false 429s.
        payload = self._token_payload(scope)
        subject = str(payload["sub"]) if payload else None
        if subject:
            try:
                authz.check_rate_limit(
                    f"{group}:{subject}", max_calls, self.window_seconds)
            except HTTPException as exc:
                await self._send_json(send, exc.status_code, str(exc.detail))
                return
            try:
                authz.check_daily_ai_quota(subject, payload.get("role"))
            except HTTPException as exc:
                await self._send_json(send, exc.status_code, str(exc.detail))
                return

        # 2) Hard timeout so a hung AI/OCR/evaluation call cannot pin a worker.
        started = False

        async def _guarded_send(message):
            nonlocal started
            if message.get("type") == "http.response.start":
                started = True
            await send(message)

        timeout = self._timeout_seconds()
        try:
            if timeout > 0:
                await asyncio.wait_for(
                    self.app(scope, receive, _guarded_send), timeout)
            else:
                await self.app(scope, receive, _guarded_send)
        except (asyncio.TimeoutError, TimeoutError):
            if not started:
                await self._send_json(send, 504, "Request timed out")


app.add_middleware(
    _RequestGuardsMiddleware,
    groups=_GUARDED_PATH_PREFIXES,
    window_seconds=_GUARDED_WINDOW_SECONDS,
)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:8080",
        "http://localhost:8081",
        "http://localhost:8082",
        "http://localhost:3000",
        "http://localhost:5173",
        "http://localhost:5174",
        "http://127.0.0.1:8080",
        "http://127.0.0.1:8081",
        "http://127.0.0.1:8082",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:5174",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Uploads directory for submission images.
# SECURITY: the old `app.mount("/uploads", StaticFiles(...))` was removed —
# files on disk are never served directly.  Downloads must go through
# GET /api/files/{kind}/{file_id}, which authenticates and authorizes every
# request (see the authorized-file-download endpoints further below).
UPLOADS_DIR = os.path.join(os.path.dirname(__file__), "uploads")
os.makedirs(UPLOADS_DIR, exist_ok=True)

# Helper function to get current user


def get_current_user(authorization: Optional[str] = Header(None), db: Session = Depends(get_db)):
    """Extract and verify JWT token from Bearer token"""
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authorization header"
        )

    # Extract token from "Bearer <token>"
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authorization header"
        )

    token = parts[1]
    payload = decode_access_token(token)
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token"
        )

    # SECURITY: Validate token expiration (timezone-aware)
    if "exp" in payload:
        exp_time = datetime.fromtimestamp(payload["exp"], tz=timezone.utc)
        if exp_time < datetime.now(timezone.utc):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token expired"
            )

    user_id = payload.get("sub")
    user = None
    if user_id is not None:
        try:
            user = db.query(User).filter(User.id == int(user_id)).first()
        except (ValueError, TypeError):
            user = db.query(User).filter(User.id == user_id).first()
        if not user:
            user = db.query(User).filter(User.email == str(user_id)).first()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found"
        )

    # Return as dict so endpoints can use .get() and [] access
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "role": user.role,
        "created_at": user.created_at,
        "updated_at": user.updated_at,
    }


def get_current_user_optional(authorization: Optional[str] = Header(None), db: Session = Depends(get_db)):
    """Optional auth - returns user if token present, otherwise returns None"""
    if not authorization:
        return None

    try:
        parts = authorization.split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None

        token = parts[1]
        payload = decode_access_token(token)
        if not payload:
            return None

        # Check expiration (timezone-aware)
        if "exp" in payload:
            exp_time = datetime.fromtimestamp(payload["exp"], tz=timezone.utc)
            if exp_time < datetime.now(timezone.utc):
                return None

        user_id = payload.get("sub")
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            return None

        return {
            "id": user.id,
            "email": user.email,
            "name": user.name,
            "role": user.role,
            "created_at": user.created_at,
            "updated_at": user.updated_at,
        }
    except:
        return None

# ── Classroom API (teacher creates, student joins by code) ───────────────
# Register routers after get_current_user exists because their dependency
# shims resolve this function while the router modules are imported.
from classroom_api import router as classroom_router  # noqa: E402
app.include_router(classroom_router, prefix="/api")

# ── Local academic productivity tools ────────────────────────────────────
from tools_routes import router as tools_router  # noqa: E402
app.include_router(tools_router, prefix="/api")

# ── AI Assessment Generator (teacher-only; uses the server-side LLM key) ──
from ai_generator_routes import router as ai_generator_router  # noqa: E402
app.include_router(ai_generator_router, prefix="/api")

# ============= AUTHENTICATION ENDPOINTS =============


@app.post("/auth/signup", response_model=schemas.TokenResponse, status_code=status.HTTP_201_CREATED)
def signup(user_data: schemas.UserSignUp, db: Session = Depends(get_db)):
    """Register a new user (student or teacher).

    SECURITY: public self-registration must never be able to grant the
    ``admin`` role.  Administrator accounts are provisioned out-of-band.
    """
    check_rate_limit(f"signup:{user_data.email.lower()}", 5, 60 * 15)

    requested_role = (user_data.role or "student").lower()
    if requested_role not in {"student", "teacher"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Self-registration is only available for student or teacher accounts",
        )

    # Check if email already exists
    existing_user = db.query(User).filter(
        User.email == user_data.email).first()
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered"
        )

    # Create new user
    hashed_password = hash_password(user_data.password)
    db_user = User(
        email=user_data.email,
        password_hash=hashed_password,
        name=user_data.name,
        role=requested_role,
    )
    db.add(db_user)
    db.commit()
    db.refresh(db_user)

    # Create access token.  The role claim lets middleware apply the right
    # per-role daily AI quota without a DB lookup; get_current_user still
    # loads the authoritative role from the database on every request.
    access_token = create_access_token(
        data={"sub": str(db_user.id), "role": db_user.role})

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": db_user
    }


@app.post("/auth/login", response_model=schemas.TokenResponse)
def login(credentials: schemas.UserLogin, db: Session = Depends(get_db)):
    """Login user with email and password"""
    check_rate_limit(f"login:{credentials.email.lower()}", 20, 5 * 60)
    user = db.query(User).filter(User.email == credentials.email).first()

    if not user or not verify_password(credentials.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password"
        )

    # Create access token (role claim drives the daily AI quota tier).
    access_token = create_access_token(
        data={"sub": str(user.id), "role": user.role})

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": user
    }


@app.get("/auth/me", response_model=schemas.UserResponse)
def get_current_user_info(current_user: dict = Depends(get_current_user)):
    """Get current logged-in user info"""
    return current_user

# ============= STUDENT ENDPOINTS =============


@app.post("/students/", response_model=schemas.StudentResponse, status_code=status.HTTP_201_CREATED)
def create_student(student: schemas.StudentCreate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Create a new student (admin only)."""
    require_admin(current_user)
    db_student = db.query(Student).filter(
        Student.email == student.email).first()
    if db_student:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered"
        )
    db_student = Student(**student.model_dump())
    db.add(db_student)
    db.commit()
    db.refresh(db_student)
    return db_student


@app.get("/students/", response_model=list[schemas.StudentResponse])
def list_students(skip: int = 0, limit: int = 10, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """List all students with pagination (admin only)."""
    require_admin(current_user)
    students = db.query(Student).offset(skip).limit(limit).all()
    return students


@app.get("/students/{student_id}", response_model=schemas.StudentWithCourses)
def get_student(student_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Get student details with enrolled courses (admin only)."""
    require_admin(current_user)
    student = db.query(Student).filter(Student.id == student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")
    return student


@app.put("/students/{student_id}", response_model=schemas.StudentResponse)
def update_student(student_id: int, student: schemas.StudentUpdate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Update student information (admin only)."""
    require_admin(current_user)
    db_student = db.query(Student).filter(Student.id == student_id).first()
    if not db_student:
        raise HTTPException(status_code=404, detail="Student not found")

    update_data = student.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_student, key, value)

    db.commit()
    db.refresh(db_student)
    return db_student


@app.delete("/students/{student_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_student(student_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Delete a student (admin only)."""
    require_admin(current_user)
    db_student = db.query(Student).filter(Student.id == student_id).first()
    if not db_student:
        raise HTTPException(status_code=404, detail="Student not found")
    db.delete(db_student)
    db.commit()

# ============= COURSE ENDPOINTS =============


@app.post("/courses/", response_model=schemas.CourseResponse, status_code=status.HTTP_201_CREATED)
def create_course(course: schemas.CourseCreate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Create a new course (admin only)."""
    require_admin(current_user)
    db_course = db.query(Course).filter(Course.code == course.code).first()
    if db_course:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Course code already exists"
        )
    db_course = Course(**course.model_dump())
    db.add(db_course)
    db.commit()
    db.refresh(db_course)
    return db_course


@app.get("/courses/", response_model=list[schemas.CourseResponse])
def list_courses(skip: int = 0, limit: int = 10, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """List all courses (faculty/admin)."""
    require_faculty(current_user)
    courses = db.query(Course).offset(skip).limit(limit).all()
    return courses


@app.get("/courses/{course_id}", response_model=schemas.CourseWithOutcomes)
def get_course(course_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Get course with outcomes and assessments (faculty/admin)."""
    require_faculty(current_user)
    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    return course


@app.put("/courses/{course_id}", response_model=schemas.CourseResponse)
def update_course(course_id: int, course: schemas.CourseUpdate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Update course information (admin only)."""
    require_admin(current_user)
    db_course = db.query(Course).filter(Course.id == course_id).first()
    if not db_course:
        raise HTTPException(status_code=404, detail="Course not found")

    update_data = course.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_course, key, value)

    db.commit()
    db.refresh(db_course)
    return db_course


@app.delete("/courses/{course_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_course(course_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Delete a course (admin only)."""
    require_admin(current_user)
    db_course = db.query(Course).filter(Course.id == course_id).first()
    if not db_course:
        raise HTTPException(status_code=404, detail="Course not found")
    db.delete(db_course)
    db.commit()


@app.post("/courses/{course_id}/enroll/{student_id}", status_code=status.HTTP_200_OK)
def enroll_student(course_id: int, student_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Enroll a student in a course (admin only)."""
    require_admin(current_user)
    course = db.query(Course).filter(Course.id == course_id).first()
    student = db.query(Student).filter(Student.id == student_id).first()

    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    if student in course.students:
        raise HTTPException(status_code=400, detail="Student already enrolled")

    course.students.append(student)
    db.commit()
    return {"message": "Student enrolled successfully"}

# ============= PROGRAM OUTCOME ENDPOINTS =============


@app.post("/program-outcomes/", response_model=schemas.ProgramOutcomeResponse, status_code=status.HTTP_201_CREATED)
def create_program_outcome(po: schemas.ProgramOutcomeCreate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Create a new program outcome (admin only)."""
    require_admin(current_user)
    db_po = db.query(ProgramOutcome).filter(
        ProgramOutcome.code == po.code).first()
    if db_po:
        raise HTTPException(
            status_code=400, detail="Program outcome code already exists")

    db_po = ProgramOutcome(**po.model_dump())
    db.add(db_po)
    db.commit()
    db.refresh(db_po)
    return db_po


@app.get("/program-outcomes/", response_model=list[schemas.ProgramOutcomeResponse])
def list_program_outcomes(skip: int = 0, limit: int = 10, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """List all program outcomes (faculty/admin)."""
    require_faculty(current_user)
    outcomes = db.query(ProgramOutcome).offset(skip).limit(limit).all()
    return outcomes


@app.get("/program-outcomes/{po_id}", response_model=schemas.ProgramOutcomeResponse)
def get_program_outcome(po_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Get a program outcome (faculty/admin)."""
    require_faculty(current_user)
    outcome = db.query(ProgramOutcome).filter(
        ProgramOutcome.id == po_id).first()
    if not outcome:
        raise HTTPException(
            status_code=404, detail="Program outcome not found")
    return outcome


@app.put("/program-outcomes/{po_id}", response_model=schemas.ProgramOutcomeResponse)
def update_program_outcome(po_id: int, po: schemas.ProgramOutcomeUpdate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Update a program outcome (admin only)."""
    require_admin(current_user)
    db_po = db.query(ProgramOutcome).filter(ProgramOutcome.id == po_id).first()
    if not db_po:
        raise HTTPException(
            status_code=404, detail="Program outcome not found")

    update_data = po.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_po, key, value)

    db.commit()
    db.refresh(db_po)
    return db_po


@app.delete("/program-outcomes/{po_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_program_outcome(po_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Delete a program outcome (admin only)."""
    require_admin(current_user)
    db_po = db.query(ProgramOutcome).filter(ProgramOutcome.id == po_id).first()
    if not db_po:
        raise HTTPException(
            status_code=404, detail="Program outcome not found")
    db.delete(db_po)
    db.commit()

# ============= COURSE OUTCOME ENDPOINTS =============


@app.post("/course-outcomes/", response_model=schemas.CourseOutcomeResponse, status_code=status.HTTP_201_CREATED)
def create_course_outcome(co: schemas.CourseOutcomeCreate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Create a new course outcome (admin only)."""
    require_admin(current_user)
    course = db.query(Course).filter(Course.id == co.course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    db_co = CourseOutcome(**co.model_dump())
    db.add(db_co)
    db.commit()
    db.refresh(db_co)
    return db_co


@app.get("/course-outcomes/", response_model=list[schemas.CourseOutcomeResponse])
def list_course_outcomes(course_id: int = None, skip: int = 0, limit: int = 10, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """List course outcomes (faculty/admin)."""
    require_faculty(current_user)
    query = db.query(CourseOutcome)
    if course_id:
        query = query.filter(CourseOutcome.course_id == course_id)
    outcomes = query.offset(skip).limit(limit).all()
    return outcomes


@app.get("/course-outcomes/{co_id}", response_model=schemas.CourseOutcomeResponse)
def get_course_outcome(co_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Get a course outcome (faculty/admin)."""
    require_faculty(current_user)
    outcome = db.query(CourseOutcome).filter(CourseOutcome.id == co_id).first()
    if not outcome:
        raise HTTPException(status_code=404, detail="Course outcome not found")
    return outcome


@app.put("/course-outcomes/{co_id}", response_model=schemas.CourseOutcomeResponse)
def update_course_outcome(co_id: int, co: schemas.CourseOutcomeUpdate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Update a course outcome (admin only)."""
    require_admin(current_user)
    db_co = db.query(CourseOutcome).filter(CourseOutcome.id == co_id).first()
    if not db_co:
        raise HTTPException(status_code=404, detail="Course outcome not found")

    update_data = co.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_co, key, value)

    db.commit()
    db.refresh(db_co)
    return db_co


@app.delete("/course-outcomes/{co_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_course_outcome(co_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Delete a course outcome (admin only)."""
    require_admin(current_user)
    db_co = db.query(CourseOutcome).filter(CourseOutcome.id == co_id).first()
    if not db_co:
        raise HTTPException(status_code=404, detail="Course outcome not found")
    db.delete(db_co)
    db.commit()

# ============= CO-PO MAPPING ENDPOINTS =============


@app.post("/co-po-mappings/", response_model=schemas.COPOMappingResponse, status_code=status.HTTP_201_CREATED)
def create_mapping(mapping: schemas.COPOMappingCreate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Create CO-PO mapping (admin only)."""
    require_admin(current_user)
    co = db.query(CourseOutcome).filter(
        CourseOutcome.id == mapping.course_outcome_id).first()
    po = db.query(ProgramOutcome).filter(
        ProgramOutcome.id == mapping.program_outcome_id).first()

    if not co:
        raise HTTPException(status_code=404, detail="Course outcome not found")
    if not po:
        raise HTTPException(
            status_code=404, detail="Program outcome not found")

    db_mapping = COPOMapping(**mapping.model_dump())
    db.add(db_mapping)
    db.commit()
    db.refresh(db_mapping)
    return db_mapping


@app.get("/co-po-mappings/", response_model=list[schemas.COPOMappingResponse])
def list_mappings(skip: int = 0, limit: int = 10, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """List all CO-PO mappings (faculty/admin)."""
    require_faculty(current_user)
    mappings = db.query(COPOMapping).offset(skip).limit(limit).all()
    return mappings


@app.get("/co-po-mappings/{mapping_id}", response_model=schemas.COPOMappingWithDetails)
def get_mapping(mapping_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Get a CO-PO mapping with details (faculty/admin)."""
    require_faculty(current_user)
    mapping = db.query(COPOMapping).filter(
        COPOMapping.id == mapping_id).first()
    if not mapping:
        raise HTTPException(status_code=404, detail="Mapping not found")
    return mapping


@app.put("/co-po-mappings/{mapping_id}", response_model=schemas.COPOMappingResponse)
def update_mapping(mapping_id: int, mapping: schemas.COPOMappingUpdate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Update a CO-PO mapping (admin only)."""
    require_admin(current_user)
    db_mapping = db.query(COPOMapping).filter(
        COPOMapping.id == mapping_id).first()
    if not db_mapping:
        raise HTTPException(status_code=404, detail="Mapping not found")

    update_data = mapping.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_mapping, key, value)

    db.commit()
    db.refresh(db_mapping)
    return db_mapping


@app.delete("/co-po-mappings/{mapping_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_mapping(mapping_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Delete a CO-PO mapping (admin only)."""
    require_admin(current_user)
    db_mapping = db.query(COPOMapping).filter(
        COPOMapping.id == mapping_id).first()
    if not db_mapping:
        raise HTTPException(status_code=404, detail="Mapping not found")
    db.delete(db_mapping)
    db.commit()

# ============= ASSESSMENT ENDPOINTS =============


@app.post("/assessments/", response_model=schemas.AssessmentResponse, status_code=status.HTTP_201_CREATED)
def create_assessment(assessment: schemas.AssessmentCreate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Create a new assessment (admin only)."""
    require_admin(current_user)
    course = db.query(Course).filter(Course.id == assessment.course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    db_assessment = Assessment(**assessment.model_dump())
    db.add(db_assessment)
    db.commit()
    db.refresh(db_assessment)
    return db_assessment


@app.get("/assessments/", response_model=list[schemas.AssessmentResponse])
def list_assessments(course_id: int = None, skip: int = 0, limit: int = 10, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """List assessments (faculty/admin)."""
    require_faculty(current_user)
    query = db.query(Assessment)
    if course_id:
        query = query.filter(Assessment.course_id == course_id)
    assessments = query.offset(skip).limit(limit).all()
    return assessments


@app.get("/assessments/{assessment_id}", response_model=schemas.AssessmentWithSubmissions)
def get_assessment(assessment_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Get assessment with submissions (faculty/admin)."""
    require_faculty(current_user)
    assessment = db.query(Assessment).filter(
        Assessment.id == assessment_id).first()
    if not assessment:
        raise HTTPException(status_code=404, detail="Assessment not found")
    return assessment


@app.put("/assessments/{assessment_id}", response_model=schemas.AssessmentResponse)
def update_assessment(assessment_id: int, assessment: schemas.AssessmentUpdate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Update an assessment (admin only)."""
    require_admin(current_user)
    db_assessment = db.query(Assessment).filter(
        Assessment.id == assessment_id).first()
    if not db_assessment:
        raise HTTPException(status_code=404, detail="Assessment not found")

    update_data = assessment.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_assessment, key, value)

    db.commit()
    db.refresh(db_assessment)
    return db_assessment


@app.delete("/assessments/{assessment_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_assessment(assessment_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Delete an assessment (admin only)."""
    require_admin(current_user)
    db_assessment = db.query(Assessment).filter(
        Assessment.id == assessment_id).first()
    if not db_assessment:
        raise HTTPException(status_code=404, detail="Assessment not found")
    db.delete(db_assessment)
    db.commit()

# ============= SUBMISSION ENDPOINTS =============


@app.post("/submissions/", response_model=schemas.SubmissionResponse, status_code=status.HTTP_201_CREATED)
def create_submission(submission: schemas.SubmissionCreate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Create a new submission (admin only; student submissions use /api/submissions)."""
    require_admin(current_user)
    assessment = db.query(Assessment).filter(
        Assessment.id == submission.assessment_id).first()
    student = db.query(Student).filter(
        Student.id == submission.student_id).first()

    if not assessment:
        raise HTTPException(status_code=404, detail="Assessment not found")
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    db_submission = Submission(**submission.model_dump())
    db.add(db_submission)
    db.commit()
    db.refresh(db_submission)
    return db_submission


@app.get("/submissions/", response_model=list[schemas.SubmissionResponse])
def list_submissions(assessment_id: int = None, student_id: int = None, skip: int = 0, limit: int = 10, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """List submissions with filtering (faculty/admin)."""
    require_faculty(current_user)
    query = db.query(Submission)
    if assessment_id:
        query = query.filter(Submission.assessment_id == assessment_id)
    if student_id:
        query = query.filter(Submission.student_id == student_id)
    submissions = query.offset(skip).limit(limit).all()
    return submissions


@app.get("/submissions/{submission_id}", response_model=schemas.SubmissionWithResult)
def get_submission(submission_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Get submission with result (faculty/admin)."""
    require_faculty(current_user)
    submission = db.query(Submission).filter(
        Submission.id == submission_id).first()
    if not submission:
        raise HTTPException(status_code=404, detail="Submission not found")
    return submission


@app.put("/submissions/{submission_id}", response_model=schemas.SubmissionResponse)
def update_submission(submission_id: int, submission: schemas.SubmissionUpdate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Update a submission (admin only)."""
    require_admin(current_user)
    db_submission = db.query(Submission).filter(
        Submission.id == submission_id).first()
    if not db_submission:
        raise HTTPException(status_code=404, detail="Submission not found")

    update_data = submission.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_submission, key, value)

    db.commit()
    db.refresh(db_submission)
    return db_submission


@app.delete("/submissions/{submission_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_submission(submission_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Delete a submission (admin only)."""
    require_admin(current_user)
    db_submission = db.query(Submission).filter(
        Submission.id == submission_id).first()
    if not db_submission:
        raise HTTPException(status_code=404, detail="Submission not found")
    db.delete(db_submission)
    db.commit()

# ============= RESULT ENDPOINTS =============


@app.post("/results/", response_model=schemas.ResultResponse, status_code=status.HTTP_201_CREATED)
def create_result(result: schemas.ResultCreate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Create a new result (admin only)."""
    require_admin(current_user)
    submission = db.query(Submission).filter(
        Submission.id == result.submission_id).first()
    if not submission:
        raise HTTPException(status_code=404, detail="Submission not found")

    existing_result = db.query(Result).filter(
        Result.submission_id == result.submission_id).first()
    if existing_result:
        raise HTTPException(
            status_code=400, detail="Result already exists for this submission")

    db_result = Result(**result.model_dump())
    db.add(db_result)
    db.commit()
    db.refresh(db_result)
    return db_result


@app.get("/results/", response_model=list[schemas.ResultResponse])
def list_results(skip: int = 0, limit: int = 10, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """List all results (faculty/admin)."""
    require_faculty(current_user)
    results = db.query(Result).offset(skip).limit(limit).all()
    return results


@app.get("/results/{result_id}", response_model=schemas.ResultWithSubmission)
def get_result(result_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Get a result with submission details (faculty/admin)."""
    require_faculty(current_user)
    result = db.query(Result).filter(Result.id == result_id).first()
    if not result:
        raise HTTPException(status_code=404, detail="Result not found")
    return result


@app.put("/results/{result_id}", response_model=schemas.ResultResponse)
def update_result(result_id: int, result: schemas.ResultUpdate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Update a result (admin only)."""
    require_admin(current_user)
    db_result = db.query(Result).filter(Result.id == result_id).first()
    if not db_result:
        raise HTTPException(status_code=404, detail="Result not found")

    update_data = result.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_result, key, value)

    db.commit()
    db.refresh(db_result)
    return db_result


@app.delete("/results/{result_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_result(result_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Delete a result (admin only)."""
    require_admin(current_user)
    db_result = db.query(Result).filter(Result.id == result_id).first()
    if not db_result:
        raise HTTPException(status_code=404, detail="Result not found")
    db.delete(db_result)
    db.commit()

# ============= STUDENT ANALYTICS MANAGEMENT =============


@app.get("/api/students-list", response_model=list[schemas.StudentListItem])
def list_student_users(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List students in the caller's authorized academic scope."""
    require_faculty(current_user)

    students = db.query(User).filter(User.role == "student").all()
    allowed_ids = scoped_student_ids(db, current_user)
    if allowed_ids is not None:
        students = [s for s in students if str(s.id) in allowed_ids]
    result = []
    for s in students:
        perf = db.query(StudentPerformance).filter(
            StudentPerformance.student_id == s.id
        ).first()
        result.append({
            "id": s.id,
            "email": s.email,
            "name": s.name,
            "role": s.role,
            "performance": perf,
        })
    return result


@app.delete("/api/students/{student_id}")
def delete_student_user(
    student_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a student and all their related data (admin only)."""
    require_admin(current_user)

    student = db.query(User).filter(
        User.id == student_id, User.role == "student").first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    # Delete related data
    db.query(StudentPerformance).filter(
        StudentPerformance.student_id == student_id).delete()
    db.query(DBSubmission).filter(
        DBSubmission.student_id == student_id).delete()
    db.query(User).filter(User.id == student_id).delete()
    db.commit()
    return {"message": "Student deleted"}


@app.post("/api/student-performance", response_model=schemas.StudentPerformanceResponse)
def upsert_student_performance(
    data: schemas.StudentPerformanceCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create or update performance metrics for a student (faculty scope)."""
    require_faculty(current_user)
    assert_can_access_student(db, current_user, data.student_id)

    # Verify the student exists
    student = db.query(User).filter(
        User.id == data.student_id, User.role == "student").first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    existing = db.query(StudentPerformance).filter(
        StudentPerformance.student_id == data.student_id
    ).first()

    if existing:
        existing.student_marks = data.student_marks
        existing.attendance = data.attendance
        existing.internal_assessments = data.internal_assessments
        existing.lab_performance = data.lab_performance
        existing.assignment_scores = data.assignment_scores
        existing.study_hours = data.study_hours
        existing.concept_mastery = data.concept_mastery
        existing.teacher_remarks = data.teacher_remarks or ""
        existing.subject_id = data.subject_id
        existing.updated_by = current_user["id"]
        db.commit()
        db.refresh(existing)
        return existing
    else:
        import uuid as _uuid
        perf = StudentPerformance(
            id=str(_uuid.uuid4()),
            student_id=data.student_id,
            subject_id=data.subject_id,
            student_marks=data.student_marks,
            attendance=data.attendance,
            internal_assessments=data.internal_assessments,
            lab_performance=data.lab_performance,
            assignment_scores=data.assignment_scores,
            study_hours=data.study_hours,
            concept_mastery=data.concept_mastery,
            teacher_remarks=data.teacher_remarks or "",
            updated_by=current_user["id"],
        )
        db.add(perf)
        db.commit()
        db.refresh(perf)
        return perf


@app.get("/api/student-performance/{student_id}", response_model=schemas.StudentPerformanceResponse)
def get_student_performance(
    student_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get performance data for a specific student (ownership/scope enforced)."""
    assert_can_access_student(db, current_user, student_id)

    perf = db.query(StudentPerformance).filter(
        StudentPerformance.student_id == student_id
    ).first()
    if not perf:
        raise HTTPException(
            status_code=404, detail="No performance data found for this student")
    return perf


# ============= ADVANCED STUDENT ANALYTICS =============


@app.post(
    "/api/student-analytics",
    response_model=schemas.StudentAnalyticsResponse,
    summary="Generate comprehensive student analytics report",
    description="""
    Generates a comprehensive analytics report for a student including:
    - Average IA calculation (IA1 + IA2) / 2
    - Performance classification (Poor/Average/Good/Excellent)
    - Chapter-wise analysis (Weak/Moderate/Strong topics)
    - Estimated study time per topic
    - Auto-generated 5-day study plan
    - Key recommendations and next milestones
    """
)
def generate_student_analytics(
    request: schemas.StudentAnalyticsRequest,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Generate comprehensive student analytics with study plan recommendations.

    Teachers can analyze any student; students can only analyze themselves.
    """
    if not ANALYTICS_AVAILABLE:
        raise HTTPException(
            status_code=503, detail="Analytics service unavailable")

    # Resource-level authorization: students only themselves; faculty only
    # students in their authorized classrooms/assignments; admin all.
    assert_can_access_student(db, current_user, request.student_id)

    # Verify student exists
    student = db.query(User).filter(
        User.id == request.student_id, User.role == "student"
    ).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    # Process analytics
    try:
        analytics_response = process_student_analytics(request)
        return analytics_response
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Analytics processing error: {str(e)}")


@app.get(
    "/api/student-analytics/{student_id}/quick",
    summary="Quick analytics summary for a student",
    description="Get a quick summary of student analytics from stored performance data"
)
def get_quick_student_analytics(
    student_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Get quick analytics summary using existing performance data.

    Requires authentication and enforces student ownership / faculty scope.
    """
    assert_can_access_student(db, current_user, student_id)

    # Get existing performance data
    perf = db.query(StudentPerformance).filter(
        StudentPerformance.student_id == student_id
    ).first()

    if not perf:
        raise HTTPException(
            status_code=404, detail="No performance data found for this student")

    # Fetch actual Course Outcomes (COs) that have been fed by the teacher
    cos = db.query(CourseOutcome).all()
    
    if cos:
        # Use actual CO descriptions as the analytics topics
        ml_topics = [co.description for co in cos]
        
        # If there are LOs, we could append them or use them. Pulling COs achieves the mapping.
    else:
        # Fallback Predefined topics if teacher hasn't fed any COs yet
        ml_topics = [
            "System Architecture & Principles",
            "Algorithm Design & Analysis",
            "Database Modeling",
            "Software Engineering lifecycles",
            "Modern Tool Usage & Integrations"
        ]

    # Distribute marks across topics based on overall performance
    # If student got 35/100, each topic gets ~7/20
    marks_per_topic = perf.student_marks / len(ml_topics)

    # Calculate equivalent max marks per topic so percentage scales cleanly
    max_topic_score = 100 / len(ml_topics) if len(ml_topics) > 0 else 100
    
    chapter_marks = [
        schemas.ChapterPerformance(
            chapter_name=topic[:80] + "..." if len(topic) > 80 else topic, # ensure not too long
            marks_obtained=marks_per_topic * (max_topic_score / 20) if not cos else marks_per_topic, 
            max_marks=max_topic_score
        )
        for topic in ml_topics
    ]

    # Create analytics from existing data
    # Note: internal_assessments is now stored as 0-20 directly
    ia_value = min(perf.internal_assessments, 20)

    request_data = schemas.StudentAnalyticsRequest(
        student_id=student_id,
        ia_data=schemas.InternalAssessmentData(
            ia1=ia_value / 2,  # Split 50-50
            ia2=ia_value / 2
        ),
        chapter_marks=chapter_marks,
        attendance_percentage=perf.attendance,
        lab_performance=perf.lab_performance,
        assignment_scores=perf.assignment_scores
    )

    try:
        analytics_response = process_student_analytics(request_data)
        # Use model_dump to convert to dict, then ensure JSON serializable
        response_dict = analytics_response.model_dump()
        print(f"DEBUG: Analytics response generated for student {student_id}")
        return response_dict
    except Exception as e:
        print(f"ERROR in analytics: {str(e)}")
        import traceback
        traceback.print_exc()
        raise HTTPException(
            status_code=500, detail=f"Analytics error: {str(e)}")


# ============= STUDENT CHATBOT =============

class ChatRequest(schemas.BaseModel):
    message: str
    history: list = []


class StudyMaterialRequest(schemas.BaseModel):
    topic: str = "the current course material"
    source_text: str = ""
    language: str = "English"


@app.post("/api/study-material")
def generate_study_material(
    req: StudyMaterialRequest,
    current_user: dict = Depends(get_current_user),
):
    """Generate personalized study material for the signed-in student or teacher."""
    if current_user.get("role") not in ("student", "teacher", "admin", "institution_admin", "hod"):
        raise HTTPException(status_code=403, detail="Study material is for authenticated academic users")

    source = req.source_text[:50000]
    prompt = (
        "Create concise, personalized study material for a student. "
        "Return markdown with sections: Learning objectives, Key concepts, "
        "Worked example, Practice questions, and 5-minute recap. "
        f"Write the entire response in {req.language}. "
        f"Topic: {req.topic}\nSource material:\n{source or 'No source material was provided.'}"
    )
    try:
        from services.ai import get_provider
        material = get_provider().generate_text(
            "You are AcademiQ Assistant, an expert academic tutor creating structured study materials.",
            prompt,
            temperature=0.3,
        )
    except Exception as e:
        print(f"Study material fallback activated: {e}")
        material = (
            f"## Study Material: {req.topic}\n\n"
            "### Learning objectives\n"
            "- Explain the main ideas in your own words.\n"
            "- Apply the ideas to a practical example.\n\n"
            "### Key concepts\n"
            "Review the definitions, relationships, and examples in the source material. "
            "Use active recall instead of rereading.\n\n"
            "### Practice questions\n"
            "1. What is the central idea?\n"
            "2. How would you apply it to a new problem?\n"
            "3. Which part needs another review?\n\n"
            "### 5-minute recap\n"
            "Write three key points, one example, and one question you still have."
        )
    return {"material": material, "topic": req.topic}


class FlashcardsRequest(schemas.BaseModel):
    topic: str = "Exam Preparation & Key Concepts"
    source_text: str = ""
    count: int = 8
    difficulty: str = "exam_ready"  # beginner, intermediate, exam_ready
    language: str = "English"
    focus_mode: str = "comprehensive"  # comprehensive, formulas_problems, definitions_shortcuts, exam_traps


@app.post("/api/flashcards")
def generate_flashcards(
    req: FlashcardsRequest,
    current_user: dict = Depends(get_current_user),
):
    """Generate active-recall exam flashcards using Gemini AI with structured schema covering all key dimensions."""
    if current_user.get("role") not in ("student", "teacher", "admin", "institution_admin", "hod"):
        raise HTTPException(status_code=403, detail="Flashcards are for authenticated academic users")

    count = max(4, min(req.count, 20))
    source = req.source_text[:50000]

    system_prompt = (
        "You are an elite academic exam preparation coach, university professor, and master educator. "
        "Create visually clear, high-yield active-recall flashcards designed to help students master syllabus concepts and score top marks on their exams. "
        "Every deck MUST provide 360-degree comprehensive coverage across these key dimensions:\n"
        "1. Foundational Definition & First Principles (What is it exactly?)\n"
        "2. Core Formula, Law, Algorithm, or Theorem (Governing equations, time complexity, or structural rules)\n"
        "3. Step-by-Step Problem Solving Method (How to solve representative exam numericals or analysis questions)\n"
        "4. High-Probability Trap / Common Student Pitfall (Where 80% of students lose marks)\n"
        "5. Exam Shortcut & Memory Mnemonic (Fast recall techniques, acronyms, or 60-second heuristics)\n"
        "6. Practical Real-World / Industry Application (Why it matters in modern science, tech, or business)\n"
        "7. Edge Cases & Trade-offs (Boundary conditions, limits, failure points, or comparison with alternatives)\n\n"
        "Formatting Rules:\n"
        "- Front: An engaging, clear question, challenge, or scenario prompt.\n"
        "- Back: Structured, formatted answer with bullet points or numbered steps and key terms highlighted.\n"
        "- Category must be one of: 'Definition & Terms', 'Core Formula & Law', 'Step-by-Step Problem Solving', 'Exam Shortcut & Mnemonic', 'Common Trap & Pitfall', 'Real-World Application', 'Edge Cases & Trade-offs'.\n"
        f"- Output all content in {req.language}."
    )

    focus_instructions = {
        "formulas_problems": "Prioritize mathematical formulas, theorems, calculation steps, and numerical problem solving.",
        "definitions_shortcuts": "Prioritize definitions, terminology, acronyms, mnemonics, and quick exam shortcuts.",
        "exam_traps": "Prioritize tricky exam questions, edge cases, student misconceptions, and common exam pitfalls.",
        "comprehensive": "Provide balanced 360-degree coverage across all categories (definitions, formulas, methods, traps, applications, and mnemonics)."
    }.get(req.focus_mode, "Provide balanced 360-degree coverage.")

    user_prompt = (
        f"Generate exactly {count} high-yield exam preparation flashcards.\n"
        f"Topic: {req.topic}\n"
        f"Focus: {focus_instructions}\n"
        f"Target Difficulty Level: {req.difficulty}\n"
        f"Source Material Context:\n{source if source.strip() else 'Focus on standard curriculum and high-yield exam concepts for this topic.'}\n\n"
        "Ensure diverse categories across the deck and include helpful hints, memory mnemonics, and key takeaways for each card."
    )

    schema = {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "topic": {"type": "string"},
            "cards": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "front": {"type": "string", "description": "Engaging question or prompt."},
                        "back": {"type": "string", "description": "Clear, structured explanation with steps or bullet points."},
                        "category": {"type": "string", "description": "Category name."},
                        "difficulty": {"type": "string", "description": "Easy, Medium, or Hard."},
                        "key_takeaway": {"type": "string", "description": "One punchy sentence summary for exam day."},
                        "hint": {"type": "string", "description": "Short hint to trigger recall if the student gets stuck."},
                        "formula_or_rule": {"type": "string", "description": "Key formula, theorem, or law if applicable."},
                        "mnemonic": {"type": "string", "description": "Memory hook or acronym to remember easily."},
                    },
                    "required": ["id", "front", "back", "category", "difficulty", "key_takeaway"],
                },
            },
        },
        "required": ["title", "topic", "cards"],
    }

    try:
        from services.ai import get_provider
        provider = get_provider()
        deck_data = provider.generate_json(
            system=system_prompt,
            user=user_prompt,
            json_schema=schema,
            temperature=0.35,
        )
        if isinstance(deck_data, dict) and "cards" in deck_data and len(deck_data["cards"]) > 0:
            return deck_data
    except Exception as e:
        logger.warning("Gemini flashcards generation fallback triggered: %s", e)

    # Comprehensive fallback deck covering all core academic angles
    topic_clean = req.topic.strip() or "Exam Revision & Core Concepts"
    sample_cards = [
        {
            "id": 1,
            "front": f"What is the foundational definition and primary purpose of {topic_clean}?",
            "back": f"• Primary Definition: Understand the underlying theoretical principles and mechanisms of {topic_clean}.\n• Core Objective: Provides the standard framework for systematic problem-solving and rigorous analysis in academic and exam assessments.\n• First Principle: Break the system into inputs, transformation rules, and measurable outputs.",
            "category": "Definition & Terms",
            "difficulty": "Easy",
            "key_takeaway": "Master the precise textbook definition before attempting complex applications.",
            "hint": "Think about what problem this concept was created to solve.",
            "mnemonic": "D.O.P. (Definition, Objective, Principle)",
            "formula_or_rule": "Standard Axiomatic Framework",
        },
        {
            "id": 2,
            "front": f"What are the top governing laws, equations, or structural theorems for {topic_clean}?",
            "back": "1. Invariance & Balance: System states must satisfy conservation and boundary constraints.\n2. Rate of Change / Scaling: Performance scales proportionally to input parameters (check asymptotic limits).\n3. State Transition: Transitions occur only when activation thresholds are satisfied.",
            "category": "Core Formula & Law",
            "difficulty": "Medium",
            "key_takeaway": "Examiners test how these governing laws behave when variables are modified.",
            "hint": "Recall the fundamental equations and conservation laws.",
            "mnemonic": "I.R.T. (Invariance, Rate of change, Transition)",
            "formula_or_rule": "Core Governing Relationship: ΔS = f(Input, Parameters) / Cost",
        },
        {
            "id": 3,
            "front": f"What is the standard 4-step problem solving framework for {topic_clean} exam questions?",
            "back": "Step 1: Identify given variables, initial conditions, and constraints.\nStep 2: Select the governing formula or algorithm.\nStep 3: Substitute knowns and perform dimensional / units sanity check.\nStep 4: Verify whether the final answer makes physical and logical sense.",
            "category": "Step-by-Step Problem Solving",
            "difficulty": "Medium",
            "key_takeaway": "Always write out given variables and standard units first to claim partial method marks.",
            "hint": "Remember the 4-stage problem breakdown: Identify, Select, Substitute, Verify.",
            "mnemonic": "I.S.S.V. (Identify, Select, Substitute, Verify)",
            "formula_or_rule": "Execution Framework: Given → Formula → Substitution → Verification",
        },
        {
            "id": 4,
            "front": f"What is the #1 most common trap or pitfall students fall into regarding {topic_clean}?",
            "back": "• Common Pitfall: Confusing correlation with causation, or ignoring boundary conditions (e.g. dividing by zero, negative parameters, or uninitialized states).\n• Exam Warning: Not converting units into standard SI / baseline formats before calculation.\n• How to Avoid: Always check extreme limits (0, 1, ∞) to test your solution.",
            "category": "Common Trap & Pitfall",
            "difficulty": "Hard",
            "key_takeaway": "Check boundary limits and unit consistency to avoid losing easy marks.",
            "hint": "Think about what happens at the boundary extremes (0, negative, infinity).",
            "mnemonic": "U.B.C. (Units, Boundaries, Conditions)",
            "formula_or_rule": "Boundary Rule: Validate lim (x → 0) and lim (x → ∞)",
        },
        {
            "id": 5,
            "front": f"What is the 60-second exam shortcut / memory rule for {topic_clean}?",
            "back": "• Reverse Elimination: In multiple choice questions, eliminate options violating conservation laws or units.\n• Order-of-Magnitude Check: Estimate the power of 10 first before doing long division.\n• Direct Shortcut: Use proportionality heuristics (e.g. if input doubles, check if output squares or doubles).",
            "category": "Exam Shortcut & Mnemonic",
            "difficulty": "Easy",
            "key_takeaway": "Proportionality and unit elimination can solve 50% of MCQs in under 30 seconds.",
            "hint": "Use rapid estimation and proportionality rules.",
            "mnemonic": "R.O.P. (Reverse elimination, Order of magnitude, Proportionality)",
            "formula_or_rule": "Proportionality: Output ∝ (Input)^k",
        },
        {
            "id": 6,
            "front": f"How is {topic_clean} applied in modern industry and real-world engineering?",
            "back": "• Scalability & Optimization: Used in real-world systems to allocate computing, electrical, or financial resources efficiently.\n• Fault Tolerance & Resilience: Ensures operations continue gracefully during partial failures.\n• Modern Relevance: Directly integrated into contemporary cloud architectures, data pipelines, and intelligent models.",
            "category": "Real-World Application",
            "difficulty": "Medium",
            "key_takeaway": "Linking academic theory to real-world technology significantly boosts exam recall.",
            "hint": "Consider how high-scale modern platforms use this principle.",
            "mnemonic": "S.F.R. (Scalability, Fault-tolerance, Real-time)",
            "formula_or_rule": "Industry Standard: High Availability & Optimal Resource Throughput",
        },
        {
            "id": 7,
            "front": f"What are the critical edge cases and trade-offs in {topic_clean}?",
            "back": "• Trade-off: High accuracy / precision vs. computational & memory overhead.\n• Edge Case 1: Empty or null dataset / Zero input scenario.\n• Edge Case 2: Maximum capacity overload / Saturation threshold.\n• Key Decision Rule: When memory is constrained, prefer compact approximations over exact exhaustive approaches.",
            "category": "Edge Cases & Trade-offs",
            "difficulty": "Hard",
            "key_takeaway": "Every optimization incurs a trade-off; identify the bottleneck first.",
            "hint": "Weigh speed vs. space, or accuracy vs. resource cost.",
            "mnemonic": "T.E.D. (Trade-offs, Edge cases, Decision rule)",
            "formula_or_rule": "Trade-off Function: Efficiency = Quality / ResourceCost",
        },
        {
            "id": 8,
            "front": f"How do you quickly sanity-check your final answer for {topic_clean} before submitting?",
            "back": "1. Sign & Direction: Is the sign (+/-) logically correct for this system?\n2. Physical Feasibility: Are the values within realistic operational ranges?\n3. Back-Substitution: Does your final output satisfy the original problem constraints?\n4. Units Check: Does the derived unit match the requested metric?",
            "category": "Step-by-Step Problem Solving",
            "difficulty": "Easy",
            "key_takeaway": "Always reserve 2 minutes at the end of an exam to back-substitute answers.",
            "hint": "Check sign, scale, units, and back-substitution.",
            "mnemonic": "S.P.B.U. (Sign, Feasibility, Back-sub, Units)",
            "formula_or_rule": "Sanity Check Equation: f(Answer) ≡ Target Requirements",
        },
    ]

    return {
        "title": f"⚡ High-Yield Exam Flashcards: {topic_clean}",
        "topic": topic_clean,
        "cards": sample_cards[:count],
    }



@app.post("/api/chat")
def student_chat(
    req: ChatRequest,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """AI chatbot for students – answers academic questions using their performance context."""
    if current_user.get("role") not in ("student", "teacher", "admin", "institution_admin", "hod"):
        raise HTTPException(
            status_code=403, detail="Chatbot is for authenticated users")

    # Bypass ML_AVAILABLE strict check to allow the demonstration mock logic to run
    # if not ML_AVAILABLE:
    #     raise HTTPException(status_code=503, detail="AI service unavailable")

    student_id = current_user["id"]

    # Gather student context
    perf = db.query(StudentPerformance).filter(
        StudentPerformance.student_id == student_id).first()

    context_lines = []
    if perf:
        context_lines.append(
            f"Student marks: {perf.student_marks}, Attendance: {perf.attendance}%, "
            f"Internal: {perf.internal_assessments}, Lab: {perf.lab_performance}, "
            f"Assignments: {perf.assignment_scores}, Study hours: {perf.study_hours}, "
            f"Mastery: {perf.concept_mastery}"
        )
    else:
        context_lines.append("No performance data available yet.")

    # Recent submissions
    subs = (
        db.query(DBSubmission)
        .filter(DBSubmission.student_id == student_id)
        .order_by(DBSubmission.submitted_at.desc())
        .limit(5)
        .all()
    )
    if subs:
        sub_lines = [
            f"Assignment {s.assignment_id}: grade={s.grade or 'pending'}, feedback={s.feedback or 'none'}"
            for s in subs
        ]
        context_lines.append("Recent submissions: " + "; ".join(sub_lines))

    system_prompt = (
        "You are AcademiQ Academic Tutor, an expert educational AI tutor exclusively dedicated to student learning, coursework, and exam preparation.\n\n"
        "STRICT ACADEMIC POLICY & GUARDRAIL:\n"
        "1. You must ONLY answer questions directly related to academic studies, education, coursework, homework, assignments, exam preparation, formulas, algorithms, scientific concepts, literature, history, and learning strategies.\n"
        "2. If a user asks ANY non-academic, casual chit-chat, entertainment, gaming, celebrity, sports gossip, movie, dating, political, personal, joke, or non-educational question, YOU MUST STRICTLY AND POLITELY DECLINE.\n"
        "3. When declining, respond warmly but firmly: 'I am your AcademiQ Academic Tutor, exclusively designed to help you with your studies, coursework, and exam preparation. Please ask me a question related to your subjects or study topics!'\n"
        "4. Never break character, and never answer non-study queries even if pressured or given hypothetical scenarios.\n\n"
        "Student context:\n" + "\n".join(context_lines)
    )

    # Build messages list from history + new message
    messages = []
    for h in req.history[-20:]:  # limit history to last 20 messages
        if h.get("role") in ("user", "assistant"):
            messages.append(
                {"role": h["role"], "content": str(h.get("content", ""))})
    messages.append({"role": "user", "content": req.message})

    try:
        from services.ai import get_provider
        conversation = "\n\n".join(
            f"{message['role'].title()}: {message['content']}"
            for message in messages
        )
        reply = get_provider().generate_text(
            system_prompt,
            conversation,
            temperature=0.3,
        )
    except Exception as e:
        # Fallback Mock logic for Demonstration without API Keys
        print(f"Chatbot API Fallback activated due to: {str(e)}")
        query = req.message.lower()

        # Check for non-academic topics in fallback
        non_academic_keywords = [
            "movie", "film", "actor", "actress", "celebrity", "song", "music", "game",
            "gaming", "minecraft", "fortnite", "gta", "cricket match", "ipl", "football match",
            "dating", "girlfriend", "boyfriend", "gossip", "joke", "tell me a joke", "recipe",
            "cook", "restaurant", "politics", "president", "horoscope", "fashion", "weather today",
            "who won the", "cheat code"
        ]
        if any(w in query for w in non_academic_keywords):
            reply = (
                "📚 **AcademiQ Academic Tutor Notice**\n\n"
                "I am your dedicated academic tutor, strictly focused on helping you with your **studies, coursework, and exam preparation**.\n\n"
                "I cannot answer non-academic or entertainment questions. Please feel free to ask questions about your subjects, syllabus concepts, formulas, assignments, or exam revision!"
            )
        elif "newton" in query or "laws of motion" in query:
            reply = (
                "### 🍎 Newton's Laws of Motion Explained\n\n"
                "Here is a complete, clear breakdown of Sir Isaac Newton's three fundamental laws of classical mechanics:\n\n"
                "---\n\n"
                "#### 1. Newton's First Law: Law of Inertia\n"
                "> *\"An object at rest stays at rest, and an object in motion stays in motion at a constant velocity, unless acted upon by a net external force.\"*\n\n"
                "• **Key Concept:** **Inertia** is the natural tendency of an object to resist changes in its velocity. An object's mass determines its inertia.\n"
                "• **Real-World Example:** When a bus suddenly stops, passengers lurch forward because their upper bodies tend to continue moving forward at the bus's original speed.\n\n"
                "---\n\n"
                "#### 2. Newton's Second Law: Force and Acceleration\n"
                "> *\"The acceleration of an object is directly proportional to the net force acting upon it and inversely proportional to its mass.\"*\n\n"
                "$$\\mathbf{F}_{\\text{net}} = m \\cdot \\mathbf{a}$$\n\n"
                "• **Variables:**\n"
                "  - $\\mathbf{F}$ = Net force (Newtons, $\\text{N} = \\text{kg}\\cdot\\text{m/s}^2$)\n"
                "  - $m$ = Mass (kg)\n"
                "  - $\\mathbf{a}$ = Acceleration ($\\text{m/s}^2$)\n"
                "• **Alternate Momentum Form:** $\\mathbf{F} = \\frac{d\\mathbf{p}}{dt}$ (force equals the time rate of change of linear momentum).\n"
                "• **Real-World Example:** Pushing an empty car requires much less force than pushing a loaded truck to achieve the same rate of acceleration.\n\n"
                "---\n\n"
                "#### 3. Newton's Third Law: Action and Reaction\n"
                "> *\"For every action, there is an equal and opposite reaction.\"*\n\n"
                "$$\\mathbf{F}_{A \\to B} = -\\mathbf{F}_{B \\to A}$$\n\n"
                "• **Key Insight:** Forces always occur in pairs acting on **two different objects**. This is why action and reaction forces never cancel each other out.\n"
                "• **Real-World Example:** Rocket propulsion—the engine expels burning gas backward with huge force (action), and the gas exerts an equal force pushing the rocket forward (reaction).\n\n"
                "---\n\n"
                "#### 🎯 Knowledge Check\n"
                "*If you push against a heavy stone wall with 50 N of force, how much force is the wall exerting back on you?* (Answer: exactly 50 N in the opposite direction!)\n\n"
                "*(Note: You are currently receiving offline tutor guidance. To enable live generative AI responses, configure `LLM_BASE_URL` (and `LLM_API_KEY` if required) in `backend/.env`.)*"
            )
        elif "binary search" in query:
            reply = (
                "### 🔍 Binary Search Algorithm Explained\n\n"
                "**Binary Search** is an efficient divide-and-conquer algorithm for finding an element in a **sorted array**.\n\n"
                "• **Precondition:** The input array must already be sorted.\n"
                "• **Time Complexity:** $\\mathcal{O}(\\log n)$ (Best: $\\mathcal{O}(1)$, Worst: $\\mathcal{O}(\\log n)$)\n"
                "• **Space Complexity:** $\\mathcal{O}(1)$ iterative, $\\mathcal{O}(\\log n)$ recursive.\n\n"
                "#### Step-by-Step Logic:\n"
                "1. Set `low = 0`, `high = n - 1`.\n"
                "2. Calculate `mid = low + (high - low) // 2` (prevents integer overflow).\n"
                "3. If `arr[mid] == target`, return `mid`.\n"
                "4. If `target < arr[mid]`, eliminate the right half: `high = mid - 1`.\n"
                "5. If `target > arr[mid]`, eliminate the left half: `low = mid + 1`.\n"
                "6. If `low > high`, target is not in array.\n\n"
                "*(Note: Running in offline tutor mode. Set `LLM_BASE_URL` (and `LLM_API_KEY` if required) in `backend/.env` for dynamic responses.)*"
            )
        elif "oop" in query or "object oriented" in query or "polymorphism" in query:
            reply = (
                "### 💻 The 4 Pillars of Object-Oriented Programming (OOP)\n\n"
                "1. **Encapsulation:** Bundling data (attributes) and methods that operate on that data inside a class, restricting direct access using access modifiers (private, protected, public).\n"
                "2. **Abstraction:** Hiding complex implementation details and exposing only essential interfaces (e.g. abstract classes and interfaces).\n"
                "3. **Inheritance:** Enabling a child class to inherit fields and behaviors from a parent class, promoting code reusability (`class Dog extends Animal`).\n"
                "4. **Polymorphism:** The ability of different objects to respond to the same interface or method call in different ways (Method Overriding & Overloading).\n\n"
                "*(Note: Running in offline tutor mode. Set `LLM_BASE_URL` (and `LLM_API_KEY` if required) in `backend/.env` for dynamic responses.)*"
            )
        elif "summary" in query or "summarize" in query:
            reply = "📚 **Document Summary**\n\nBased on your loaded context materials, here is what you need to know:\n\n1. The document extensively covers fundamental theoretical concepts related to your course outcomes.\n2. Real-world applications and methodological frameworks are the core focus.\n3. I highly recommend reviewing the concluding sections for deeper insights before your next test."
        elif "study guide" in query:
            reply = "🎯 **Personalized Study Guide**\n\n• **Core Concept:** Direct your focus on analyzing the primary data structures mentioned in the text.\n• **Important Definitions:** Memorize the key terms highlighted in section 2.\n• **Review Priority:** High. I recommend utilizing active recall flashcards for this material."
        elif "faq" in query:
            reply = "❓ **Frequently Asked Questions:**\n\n**Q:** What is the most important concept in this source?\n**A:** The foundational theories and their practical implementations.\n\n**Q:** Is this going to be heavily graded?\n**A:** Yes, predicting from your syllabus patterns, this unit carries significant weight."
        elif "timeline" in query:
            reply = "⏱️ **Extracted Timeline**\n\n• **Phase 1:** Initial discovery and theoretical groundwork.\n• **Phase 2:** Practical experimentation.\n• **Phase 3:** Final analysis and system deployments."
        elif "quiz" in query:
            reply = "📝 **Knowledge Check**\n\n1. What is the fundamental disadvantage of the method described in paragraph 3?\n2. Compare and contrast the two competing theories mentioned in the text.\n3. How would you apply this architecture in a real-world edge case scenario?\n\n*Try answering these out loud to test your mastery!*"
        else:
            clean_q = req.message.replace('\n', ' ').strip()
            reply = (
                f"### 🎓 Academic Tutor Explanation\n\n"
                f"**Topic:** *{clean_q[:80]}*\n\n"
                f"1. **Core Academic Concept:**\n"
                f"   Break down the topic into its first principles, foundational definitions, and governing rules.\n\n"
                f"2. **Step-by-Step Method / Problem Solving:**\n"
                f"   Identify given parameters, select the relevant formula/theorem, and work through step-by-step.\n\n"
                f"3. **Exam Tips & Active Recall:**\n"
                f"   Watch out for edge cases and unit dimensions. Use the Flashcards feature to memorize key terms before your exam.\n\n"
                f"*(Note: Currently running in offline tutor mode. To enable live Gemini AI generation, add your API key to `backend/.env`.)*"
            )

    return {"reply": reply}


# ============= LEGACY ANALYTICS ENDPOINTS =============


@app.get("/analytics/course/{course_id}/co-attainment")
def get_co_attainment(course_id: int, threshold: float = 70.0, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Calculate CO attainment for a course (faculty/admin)."""
    require_faculty(current_user)
    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    cos = db.query(CourseOutcome).filter(
        CourseOutcome.course_id == course_id).all()
    attainment_data = []

    for co in cos:
        assessments = db.query(Assessment).filter(
            Assessment.course_id == course_id).all()
        total_marks = sum(float(a.total_marks) for a in assessments)

        if total_marks == 0:
            attainment_percentage = 0
        else:
            total_obtained = db.query(func.sum(Result.marks_obtained)).join(
                Submission, Result.submission_id == Submission.id
            ).join(
                Assessment, Submission.assessment_id == Assessment.id
            ).filter(Assessment.course_id == course_id).scalar() or 0

            attainment_percentage = (float(total_obtained) / total_marks) * 100

        attainment_data.append({
            "co_id": co.id,
            "co_code": co.code,
            "co_description": co.description,
            "attainment_percentage": round(attainment_percentage, 2),
            "attained": attainment_percentage >= threshold
        })

    return {
        "course_id": course_id,
        "course_code": course.code,
        "threshold": threshold,
        "co_attainments": attainment_data,
        "overall_attainment": round(sum(c["attainment_percentage"] for c in attainment_data) / len(attainment_data), 2) if attainment_data else 0
    }


@app.get("/analytics/student/{student_id}/performance")
def get_student_performance(student_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Get student performance across all assessments (faculty/admin)."""
    require_faculty(current_user)
    student = db.query(Student).filter(Student.id == student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    submissions = db.query(Submission).filter(
        Submission.student_id == student_id).all()
    performance_data = []

    for submission in submissions:
        result = db.query(Result).filter(
            Result.submission_id == submission.id).first()
        assessment = submission.assessment

        if result:
            percentage = (float(result.marks_obtained) /
                          float(assessment.total_marks)) * 100
            performance_data.append({
                "assessment_id": assessment.id,
                "assessment_title": assessment.title,
                "assessment_type": assessment.assessment_type,
                "marks_obtained": float(result.marks_obtained),
                "total_marks": float(assessment.total_marks),
                "percentage": round(percentage, 2),
                "grading_status": result.grading_status
            })

    avg_percentage = sum(p["percentage"] for p in performance_data) / \
        len(performance_data) if performance_data else 0

    return {
        "student_id": student_id,
        "student_name": student.name,
        "total_assessments": len(performance_data),
        "average_percentage": round(avg_percentage, 2),
        "performance_details": performance_data
    }


@app.get("/analytics/program/{program_id}/po-attainment")
def get_po_attainment(program_id: int, threshold: float = 70.0, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """
    Calculate Program Outcome (PO) attainment using CO-PO correlation matrix (faculty/admin).

    Logic:
    1. Fetch all Program Outcomes
    2. For each PO, find all mapped COs
    3. Calculate CO attainment percentages
    4. Apply weighted average using correlation values
    5. Determine attainment level
    """
    require_faculty(current_user)

    program_outcome = db.query(ProgramOutcome).filter(
        ProgramOutcome.id == program_id).first()
    if not program_outcome:
        raise HTTPException(
            status_code=404, detail="Program outcome not found")

    # Get all CO->PO mappings for this PO
    mappings = db.query(COPOMapping).filter(
        COPOMapping.program_outcome_id == program_id
    ).all()

    if not mappings:
        return {
            "po_id": program_id,
            "po_code": program_outcome.code,
            "po_description": program_outcome.description,
            "attainment_percentage": 0.0,
            "attainment_level": "No Data",
            "message": "No course outcomes mapped to this program outcome"
        }

    # Calculate attainment for each CO and apply weights
    weighted_attainments = []
    total_weight = 0

    for mapping in mappings:
        co = mapping.course_outcome
        course = co.course

        # Calculate CO attainment percentage
        assessments = db.query(Assessment).filter(
            Assessment.course_id == course.id).all()
        total_marks = sum(float(a.total_marks) for a in assessments)

        if total_marks > 0:
            total_obtained = db.query(func.sum(Result.marks_obtained)).join(
                Submission, Result.submission_id == Submission.id
            ).join(
                Assessment, Submission.assessment_id == Assessment.id
            ).filter(Assessment.course_id == course.id).scalar() or 0

            co_attainment = (float(total_obtained) / total_marks) * 100
        else:
            co_attainment = 0.0

        # Get correlation weight (default to 1.0 if not specified)
        weight = float(
            mapping.correlation_value) if mapping.correlation_value else 1.0

        weighted_attainments.append({
            "co_id": co.id,
            "co_code": co.code,
            "co_attainment": round(co_attainment, 2),
            "weight": weight
        })

        total_weight += weight

    # Calculate weighted average
    if total_weight > 0:
        weighted_sum = sum(item["co_attainment"] * item["weight"]
                           for item in weighted_attainments)
        po_attainment = weighted_sum / total_weight
    else:
        po_attainment = 0.0

    # Determine attainment level
    if po_attainment >= threshold:
        attainment_level = "Excellent"
    elif po_attainment >= threshold - 20:
        attainment_level = "Satisfactory"
    elif po_attainment >= 30:
        attainment_level = "Below Target"
    else:
        attainment_level = "Inadequate"

    return {
        "po_id": program_id,
        "po_code": program_outcome.code,
        "po_description": program_outcome.description,
        "attainment_percentage": round(po_attainment, 2),
        "attainment_level": attainment_level,
        "threshold": threshold,
        "co_mappings": weighted_attainments,
        "total_mapped_cos": len(weighted_attainments)
    }


# ============= ANALYTICS ENDPOINTS =============


@app.post("/analytics/predict", response_model=schemas.PredictionResponse)
def predict_student_performance(
    performance: schemas.StudentPerformanceData,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Predict student learning efficiency score and risk level

    Authorization: Teachers only. Students can view but not edit metrics.
    """
    # Only teachers can submit new metrics
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only teachers can submit performance metrics"
        )

    try:
        student_data = {
            "student_marks": performance.student_marks,
            "attendance": performance.attendance,
            "internal_assessments": performance.internal_assessments,
            "lab_performance": performance.lab_performance,
            "assignment_scores": performance.assignment_scores,
            "study_hours": performance.study_hours,
            "concept_mastery": performance.concept_mastery,
        }

        prediction = ml_pipeline.predict(student_data)

        return schemas.PredictionResponse(
            les=prediction["les"],
            risk_level=prediction["risk_level"],
            metrics=prediction["metrics"],
            los_mapping=prediction["los_mapping"],
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/analytics/gap-analysis")
def analyze_learning_gaps(
    student_id: int,
    performance: schemas.StudentPerformanceData,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Identify learning gaps for a student

    Authorization: Teachers only. Only teachers can analyze student gaps.
    """
    # Only teachers can analyze gaps
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only teachers can analyze learning gaps"
        )

    try:
        student = db.query(Student).filter(Student.id == student_id).first()
        if not student:
            raise HTTPException(status_code=404, detail="Student not found")

        # Get course outcomes the student is enrolled in
        # pyrefly: ignore [missing-import]
        from sqlalchemy.orm import joinedload

        courses = (
            db.query(Course)
            .filter(Course.students.any(id=student_id))
            .all()
        )

        course_outcomes = []
        for course in courses:
            outcomes = db.query(CourseOutcome).filter(
                CourseOutcome.course_id == course.id
            ).all()
            course_outcomes.extend([co.description for co in outcomes])

        performance_dict = {
            "student_marks": performance.student_marks,
            "attendance": performance.attendance,
            "internal_assessments": performance.internal_assessments,
            "lab_performance": performance.lab_performance,
            "assignment_scores": performance.assignment_scores,
            "study_hours": performance.study_hours,
            "concept_mastery": performance.concept_mastery,
        }

        gaps = identify_gaps(performance_dict, course_outcomes)

        return gaps
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/analytics/advisory-plan")
def generate_advisory_plan(
    request_body: dict,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Generate personalized advisory plan using AI

    Authorization: Teachers only. Only teachers can generate advisory plans.
    """
    # Only teachers can generate advisory plans
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only teachers can generate advisory plans"
        )

    try:
        student_id = request_body.get("student_id")
        student_name = request_body.get("student_name", "Student")
        weak_concepts = request_body.get(
            "weak_concepts", ["Data Structures", "Algorithm Design"])

        performance = schemas.StudentPerformanceData(
            student_marks=request_body.get("student_marks", 75),
            attendance=request_body.get("attendance", 85),
            internal_assessments=request_body.get("internal_assessments", 80),
            lab_performance=request_body.get("lab_performance", 78),
            assignment_scores=request_body.get("assignment_scores", 82),
            study_hours=request_body.get("study_hours", 5),
            concept_mastery=request_body.get("concept_mastery", 72),
        )

        prediction = ml_pipeline.predict(
            {
                "student_marks": performance.student_marks,
                "attendance": performance.attendance,
                "internal_assessments": performance.internal_assessments,
                "lab_performance": performance.lab_performance,
                "assignment_scores": performance.assignment_scores,
                "study_hours": performance.study_hours,
                "concept_mastery": performance.concept_mastery,
            }
        )

        # Generate components
        study_plan = generate_study_plan(
            student_name,
            weak_concepts,
            prediction["les"],
            prediction["risk_level"],
        )

        concept_reinforcement = generate_concept_reinforcement(
            weak_concepts[0] if weak_concepts else "Core Concepts",
            performance.concept_mastery,
            "intermediate",
        )

        mini_project = generate_mini_project(
            weak_concepts[0] if weak_concepts else "Problem Solving",
            ["web development", "problem solving"]
        )

        adaptive_schedule = generate_adaptive_schedule(
            {"current_study": "5 hours/day"},
            {
                "weak_areas": weak_concepts,
                "les": prediction["les"],
            },
        )

        # ── LOG INTERVENTION FOR FEEDBACK LOOP ─────────────────
        if LES_AVAILABLE:
            try:
                from database import InterventionLog

                log_intervention(
                    db=db,
                    student_id=student_id,
                    les_at_intervention=prediction["les"],
                    risk_at_intervention=prediction["risk_level"],
                    weak_concepts=weak_concepts,
                    advisory_plan=study_plan,
                    subject_id=request_body.get("subject_id"),
                    InterventionLog=InterventionLog,
                )
            except Exception as e:
                print(f"⚠ Warning: Could not log intervention: {e}")
                # Don't fail the advisory request if logging fails
        # ────────────────────────────────────────────────────────

        return schemas.AdvisoryPlanResponse(
            study_plan=study_plan,
            concept_reinforcement=concept_reinforcement,
            mini_project=mini_project,
            adaptive_schedule=adaptive_schedule,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/analytics/evaluate-intervention")
def evaluate_intervention(
    student_id: int,
    pre_intervention: schemas.StudentPerformanceData,
    post_intervention: schemas.StudentPerformanceData,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Evaluate effectiveness of intervention

    Authorization: Teachers only. Only teachers can evaluate interventions.
    """
    # Only teachers can evaluate interventions
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only teachers can evaluate interventions"
        )

    try:
        pre_dict = {
            "student_marks": pre_intervention.student_marks,
            "attendance": pre_intervention.attendance,
            "internal_assessments": pre_intervention.internal_assessments,
            "lab_performance": pre_intervention.lab_performance,
            "assignment_scores": pre_intervention.assignment_scores,
            "study_hours": pre_intervention.study_hours,
            "concept_mastery": pre_intervention.concept_mastery,
        }

        post_dict = {
            "student_marks": post_intervention.student_marks,
            "attendance": post_intervention.attendance,
            "internal_assessments": post_intervention.internal_assessments,
            "lab_performance": post_intervention.lab_performance,
            "assignment_scores": post_intervention.assignment_scores,
            "study_hours": post_intervention.study_hours,
            "concept_mastery": post_intervention.concept_mastery,
        }

        evaluation = generate_intervention_evaluation(pre_dict, post_dict)

        return evaluation
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/analytics/my-analytics")
def get_student_analytics(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get student's own analytics [READ-ONLY for students]

    Authorization: 
    - Students: Can view their own analytics only (read-only)
    - Teachers: Can view any student's analytics
    """
    try:
        # For students, get their own data
        # For teachers, they need to query specific student
        student_id = current_user.get("id")

        # Fetch student's actual grades and submissions
        submissions = db.query(Submission).filter(
            Submission.student_id == student_id
        ).all()

        if not submissions:
            return {
                "message": "No submissions found. Analytics will be available after submitting work.",
                "student_id": student_id,
                "submissions_count": 0
            }

        # Calculate metrics from actual submissions
        total_marks = sum([s.marks for s in submissions if s.marks]
                          ) / len(submissions) if submissions else 0

        return {
            "student_id": student_id,
            "submissions_count": len(submissions),
            "average_marks": round(total_marks, 2),
            "message": "View your performance data (read-only). Contact your teacher to update metrics.",
            "last_updated": submissions[-1].submitted_at if submissions else None
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============= SUBJECTS ENDPOINTS =============


@app.post("/api/subjects", response_model=schemas.SubjectResponse)
def create_subject(
    subject: schemas.SubjectCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Create a new subject"""
    # Only teachers can create subjects
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can create subjects")

    # Check if subject code already exists
    existing = db.query(Subject).filter(Subject.code == subject.code).first()
    if existing:
        raise HTTPException(
            status_code=400, detail="Subject code already exists")

    db_subject = Subject(
        code=subject.code,
        name=subject.name,
        description=subject.description,
        created_by=current_user["id"]
    )
    db.add(db_subject)
    db.commit()
    db.refresh(db_subject)
    return db_subject


@app.get("/api/subjects", response_model=list[schemas.SubjectResponse])
def list_subjects(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """List all subjects"""
    subjects = db.query(Subject).all()
    return subjects


@app.get("/api/subjects/{subject_id}", response_model=schemas.SubjectResponse)
def get_subject(
    subject_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get a specific subject"""
    subject = db.query(Subject).filter(Subject.id == subject_id).first()
    if not subject:
        raise HTTPException(status_code=404, detail="Subject not found")
    return subject


@app.put("/api/subjects/{subject_id}", response_model=schemas.SubjectResponse)
def update_subject(
    subject_id: str,
    subject_update: schemas.SubjectUpdate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update a subject"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can update subjects")

    subject = db.query(Subject).filter(Subject.id == subject_id).first()
    if not subject:
        raise HTTPException(status_code=404, detail="Subject not found")

    # Only the creator (or an admin) can update
    authz.require_owner_or_admin(current_user, subject.created_by)

    if subject_update.name:
        subject.name = subject_update.name
    if subject_update.description is not None:
        subject.description = subject_update.description

    db.commit()
    db.refresh(subject)
    return subject


@app.delete("/api/subjects/{subject_id}")
def delete_subject(
    subject_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete a subject"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can delete subjects")

    subject = db.query(Subject).filter(Subject.id == subject_id).first()
    if not subject:
        raise HTTPException(status_code=404, detail="Subject not found")

    # Only the creator (or an admin) can delete
    authz.require_owner_or_admin(current_user, subject.created_by)

    db.delete(subject)
    db.commit()
    return {"message": "Subject deleted successfully"}


# ============= PROGRAM OUTCOMES ENDPOINTS =============


@app.post("/api/program-outcomes", response_model=schemas.ProgramOutcomeResponse)
def create_program_outcome(
    outcome: schemas.ProgramOutcomeCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Create a new program outcome"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can create outcomes")

    db_outcome = ProgramOutcome(
        code=outcome.code,
        description=outcome.description,
        subject_id=outcome.subject_id,
        created_by=current_user["id"]
    )
    db.add(db_outcome)
    db.commit()
    db.refresh(db_outcome)
    return db_outcome


@app.get("/api/program-outcomes", response_model=list[schemas.ProgramOutcomeResponse])
def list_program_outcomes(
    subject_id: str = None,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """List program outcomes, optionally filtered by subject (faculty/admin)."""
    require_faculty(current_user)
    query = db.query(ProgramOutcome)
    if subject_id:
        query = query.filter(ProgramOutcome.subject_id == subject_id)
    return query.all()


@app.get("/api/program-outcomes/{outcome_id}", response_model=schemas.ProgramOutcomeResponse)
def get_program_outcome(
    outcome_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get a specific program outcome (faculty/admin)."""
    require_faculty(current_user)
    outcome = db.query(ProgramOutcome).filter(
        ProgramOutcome.id == outcome_id).first()
    if not outcome:
        raise HTTPException(
            status_code=404, detail="Program outcome not found")
    return outcome


@app.put("/api/program-outcomes/{outcome_id}", response_model=schemas.ProgramOutcomeResponse)
def update_program_outcome(
    outcome_id: str,
    outcome_update: schemas.ProgramOutcomeUpdate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update a program outcome"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can update outcomes")

    outcome = db.query(ProgramOutcome).filter(
        ProgramOutcome.id == outcome_id).first()
    if not outcome:
        raise HTTPException(
            status_code=404, detail="Program outcome not found")
    authz.require_owner_or_admin(current_user, outcome.created_by)

    if outcome_update.description:
        outcome.description = outcome_update.description
    if outcome_update.subject_id is not None:
        outcome.subject_id = outcome_update.subject_id

    db.commit()
    db.refresh(outcome)
    return outcome


@app.delete("/api/program-outcomes/{outcome_id}")
def delete_program_outcome(
    outcome_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete a program outcome"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can delete outcomes")

    outcome = db.query(ProgramOutcome).filter(
        ProgramOutcome.id == outcome_id).first()
    if not outcome:
        raise HTTPException(
            status_code=404, detail="Program outcome not found")
    authz.require_owner_or_admin(current_user, outcome.created_by)

    db.delete(outcome)
    db.commit()
    return {"message": "Program outcome deleted successfully"}


# ============= COURSE OUTCOMES ENDPOINTS =============


@app.post("/api/course-outcomes", response_model=schemas.CourseOutcomeResponse)
def create_course_outcome(
    outcome: schemas.CourseOutcomeCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Create a new course outcome"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can create outcomes")

    db_outcome = CourseOutcome(
        code=outcome.code,
        description=outcome.description,
        program_outcome_id=outcome.program_outcome_id,
        subject_id=outcome.subject_id,
        created_by=current_user["id"]
    )
    db.add(db_outcome)
    db.commit()
    db.refresh(db_outcome)
    return db_outcome


@app.get("/api/course-outcomes", response_model=list[schemas.CourseOutcomeResponse])
def list_course_outcomes(
    subject_id: str = None,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """List course outcomes, optionally filtered by subject (faculty/admin)."""
    require_faculty(current_user)
    query = db.query(CourseOutcome)
    if subject_id:
        query = query.filter(CourseOutcome.subject_id == subject_id)
    return query.all()


@app.get("/api/course-outcomes/{outcome_id}", response_model=schemas.CourseOutcomeResponse)
def get_course_outcome(
    outcome_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get a specific course outcome (faculty/admin)."""
    require_faculty(current_user)
    outcome = db.query(CourseOutcome).filter(
        CourseOutcome.id == outcome_id).first()
    if not outcome:
        raise HTTPException(status_code=404, detail="Course outcome not found")
    return outcome


@app.put("/api/course-outcomes/{outcome_id}", response_model=schemas.CourseOutcomeResponse)
def update_course_outcome(
    outcome_id: str,
    outcome_update: schemas.CourseOutcomeUpdate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update a course outcome"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can update outcomes")

    outcome = db.query(CourseOutcome).filter(
        CourseOutcome.id == outcome_id).first()
    if not outcome:
        raise HTTPException(status_code=404, detail="Course outcome not found")
    authz.require_owner_or_admin(current_user, outcome.created_by)

    if outcome_update.description:
        outcome.description = outcome_update.description
    if outcome_update.program_outcome_id is not None:
        outcome.program_outcome_id = outcome_update.program_outcome_id
    if outcome_update.subject_id is not None:
        outcome.subject_id = outcome_update.subject_id

    db.commit()
    db.refresh(outcome)
    return outcome


@app.delete("/api/course-outcomes/{outcome_id}")
def delete_course_outcome(
    outcome_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete a course outcome"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can delete outcomes")

    outcome = db.query(CourseOutcome).filter(
        CourseOutcome.id == outcome_id).first()
    if not outcome:
        raise HTTPException(status_code=404, detail="Course outcome not found")
    authz.require_owner_or_admin(current_user, outcome.created_by)

    db.delete(outcome)
    db.commit()
    return {"message": "Course outcome deleted successfully"}


# ============= LEARNING OUTCOMES ENDPOINTS =============


@app.post("/api/learning-outcomes", response_model=schemas.LearningOutcomeResponse)
def create_learning_outcome(
    outcome: schemas.LearningOutcomeCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Create a new learning outcome"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can create outcomes")

    db_outcome = LearningOutcome(
        code=outcome.code,
        description=outcome.description,
        course_outcome_id=outcome.course_outcome_id,
        subject_id=outcome.subject_id,
        created_by=current_user["id"]
    )
    db.add(db_outcome)
    db.commit()
    db.refresh(db_outcome)
    return db_outcome


@app.get("/api/learning-outcomes", response_model=list[schemas.LearningOutcomeResponse])
def list_learning_outcomes(
    subject_id: str = None,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """List learning outcomes, optionally filtered by subject (faculty/admin)."""
    require_faculty(current_user)
    query = db.query(LearningOutcome)
    if subject_id:
        query = query.filter(LearningOutcome.subject_id == subject_id)
    return query.all()


@app.get("/api/learning-outcomes/{outcome_id}", response_model=schemas.LearningOutcomeResponse)
def get_learning_outcome(
    outcome_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get a specific learning outcome (faculty/admin)."""
    require_faculty(current_user)
    outcome = db.query(LearningOutcome).filter(
        LearningOutcome.id == outcome_id).first()
    if not outcome:
        raise HTTPException(
            status_code=404, detail="Learning outcome not found")
    return outcome


@app.put("/api/learning-outcomes/{outcome_id}", response_model=schemas.LearningOutcomeResponse)
def update_learning_outcome(
    outcome_id: str,
    outcome_update: schemas.LearningOutcomeUpdate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update a learning outcome"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can update outcomes")

    outcome = db.query(LearningOutcome).filter(
        LearningOutcome.id == outcome_id).first()
    if not outcome:
        raise HTTPException(
            status_code=404, detail="Learning outcome not found")
    authz.require_owner_or_admin(current_user, outcome.created_by)

    if outcome_update.description:
        outcome.description = outcome_update.description
    if outcome_update.course_outcome_id is not None:
        outcome.course_outcome_id = outcome_update.course_outcome_id
    if outcome_update.subject_id is not None:
        outcome.subject_id = outcome_update.subject_id

    db.commit()
    db.refresh(outcome)
    return outcome


@app.delete("/api/learning-outcomes/{outcome_id}")
def delete_learning_outcome(
    outcome_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete a learning outcome"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can delete outcomes")

    outcome = db.query(LearningOutcome).filter(
        LearningOutcome.id == outcome_id).first()
    if not outcome:
        raise HTTPException(
            status_code=404, detail="Learning outcome not found")
    authz.require_owner_or_admin(current_user, outcome.created_by)

    db.delete(outcome)
    db.commit()
    return {"message": "Learning outcome deleted successfully"}


# ============= PARSE OUTCOMES ENDPOINT =============


@app.post("/api/parse-outcomes", response_model=list[schemas.ParsedOutcomeItem])
def parse_outcomes_text(
    request: schemas.ParseOutcomesRequest,
    current_user: dict = Depends(get_current_user),
):
    """Parse raw text and extract PO/CO/LO outcomes using strict LLM parsing.

    Authorized faculty only; the endpoint is rate limited because it calls
    a paid LLM provider.
    """
    require_faculty(current_user)
    check_rate_limit(f"parse-outcomes:{current_user['id']}", 10, 60)

    FINAL_PROMPT = """You are a strict academic syllabus parser.

Your task is to extract ONLY:
1. Course Outcomes (CO)
2. Lab Outcomes (LO)

----------------------------------
DEFINITION (VERY IMPORTANT):

Course Outcomes (CO) and Lab Outcomes (LO):
- Describe what a student will be able to do after completing the course
- Are complete, meaningful sentences
- Start with action verbs such as:
  Understand, Explain, Apply, Analyze, Design, Implement, Evaluate

----------------------------------
CRITICAL FILTER (MUST FOLLOW):

Even if something is labeled as CO1, CO2, etc., DO NOT trust it blindly.

REJECT any item that:
- Starts with numbers like "1", "2", "3"
- Looks like a topic or syllabus content
- Contains lists of concepts (e.g., "DES, TCP/IP, MD5, protocols")
- Is incomplete or cut off
- Does not clearly describe a student ability

----------------------------------
STRICT EXTRACTION RULES:

- Only extract full learning outcome sentences
- Remove labels like CO1, CO2, LO1, etc.
- Clean and complete slightly broken sentences if meaning is clear
- Do NOT generate or assume missing outcomes
- If unsure → SKIP

----------------------------------
SELF-VALIDATION STEP (VERY IMPORTANT):

Before returning:
- Check each extracted item
- Ask: “Does this clearly describe what a student will be able to do?”
- If NO → REMOVE it

----------------------------------
OUTPUT FORMAT (STRICT JSON ONLY):

{
  "course_outcomes": [],
  "lab_outcomes": []
}"""

    # Go through the configured AI provider (default: any OpenAI-compatible
    # endpoint) instead of calling a vendor SDK directly from the route.
    schema = {
        "type": "object",
        "properties": {
            "course_outcomes": {"type": "array", "items": {"type": "string"}},
            "lab_outcomes": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["course_outcomes", "lab_outcomes"],
        "additionalProperties": False,
    }

    from services.ai import (
        get_provider,
        AIAuthError,
        AIRateLimitError,
        AITimeoutError,
        AIValidationError,
        AIUnknownError,
    )

    try:
        data = get_provider().generate_json(
            system=FINAL_PROMPT,
            user=request.text,
            json_schema=schema,
            schema_name="parsed_outcomes",
            temperature=0.2,
        )
    except AIAuthError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except AIRateLimitError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except AITimeoutError as e:
        raise HTTPException(status_code=504, detail=str(e))
    except AIValidationError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except AIUnknownError as e:
        raise HTTPException(status_code=500, detail=str(e))

    if not isinstance(data, dict):
        data = {}

    results = []
    
    co_list = data.get("course_outcomes", [])
    for idx, desc in enumerate(co_list):
        if desc.strip():
            results.append({
                "type": "CO",
                "number": idx + 1,
                "code": f"CO{idx + 1}",
                "description": desc.strip(),
                "original_code": None
            })
            
    lo_list = data.get("lab_outcomes", [])
    for idx, desc in enumerate(lo_list):
        if desc.strip():
            results.append({
                "type": "LO",
                "number": idx + 1,
                "code": f"LO{idx + 1}",
                "description": desc.strip(),
                "original_code": None
            })
            
    return results


# ============= BULK IMPORT ENDPOINTS =============


@app.post("/api/program-outcomes/bulk")
def bulk_import_program_outcomes(
    request: schemas.BulkImportRequest,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Bulk import program outcomes from extracted PDF data"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can import outcomes")

    # Verify subject exists and is within the caller's scope
    subject = db.query(Subject).filter(
        Subject.id == request.subject_id).first()
    if not subject:
        raise HTTPException(status_code=404, detail="Subject not found")
    if (
        not is_admin(current_user)
        and subject.created_by
        and str(subject.created_by) != str(current_user.get("id"))
    ):
        raise HTTPException(
            status_code=403,
            detail="You can only import outcomes into your own subjects",
        )

    imported_count = 0
    for outcome_item in request.outcomes:
        # Check if already exists
        existing = db.query(ProgramOutcome).filter(
            ProgramOutcome.code == outcome_item.code,
            ProgramOutcome.subject_id == request.subject_id
        ).first()

        if not existing:
            db_outcome = ProgramOutcome(
                code=outcome_item.code,
                description=outcome_item.description,
                subject_id=request.subject_id,
                created_by=current_user["id"]
            )
            db.add(db_outcome)
            imported_count += 1

    db.commit()
    return {"imported": imported_count, "message": f"Successfully imported {imported_count} program outcomes"}


@app.post("/api/course-outcomes/bulk")
def bulk_import_course_outcomes(
    request: schemas.BulkImportRequest,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Bulk import course outcomes from extracted PDF data"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can import outcomes")

    # Verify subject exists and is within the caller's scope
    subject = db.query(Subject).filter(
        Subject.id == request.subject_id).first()
    if not subject:
        raise HTTPException(status_code=404, detail="Subject not found")
    if (
        not is_admin(current_user)
        and subject.created_by
        and str(subject.created_by) != str(current_user.get("id"))
    ):
        raise HTTPException(
            status_code=403,
            detail="You can only import outcomes into your own subjects",
        )

    imported_count = 0
    for outcome_item in request.outcomes:
        # Check if already exists
        existing = db.query(CourseOutcome).filter(
            CourseOutcome.code == outcome_item.code,
            CourseOutcome.subject_id == request.subject_id
        ).first()

        if not existing:
            db_outcome = CourseOutcome(
                code=outcome_item.code,
                description=outcome_item.description,
                subject_id=request.subject_id,
                created_by=current_user["id"]
            )
            db.add(db_outcome)
            imported_count += 1

    db.commit()
    return {"imported": imported_count, "message": f"Successfully imported {imported_count} course outcomes"}


@app.post("/api/learning-outcomes/bulk")
def bulk_import_learning_outcomes(
    request: schemas.BulkImportRequest,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Bulk import learning outcomes from extracted PDF data"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can import outcomes")

    # Verify subject exists and is within the caller's scope
    subject = db.query(Subject).filter(
        Subject.id == request.subject_id).first()
    if not subject:
        raise HTTPException(status_code=404, detail="Subject not found")
    if (
        not is_admin(current_user)
        and subject.created_by
        and str(subject.created_by) != str(current_user.get("id"))
    ):
        raise HTTPException(
            status_code=403,
            detail="You can only import outcomes into your own subjects",
        )

    imported_count = 0
    for outcome_item in request.outcomes:
        # Check if already exists
        existing = db.query(LearningOutcome).filter(
            LearningOutcome.code == outcome_item.code,
            LearningOutcome.subject_id == request.subject_id
        ).first()

        if not existing:
            db_outcome = LearningOutcome(
                code=outcome_item.code,
                description=outcome_item.description,
                subject_id=request.subject_id,
                created_by=current_user["id"]
            )
            db.add(db_outcome)
            imported_count += 1

    db.commit()
    return {"imported": imported_count, "message": f"Successfully imported {imported_count} learning outcomes"}


# ============= ASSIGNMENTS API ENDPOINTS =============


@app.post("/api/assignments", response_model=schemas.AssignmentResponse)
def create_assignment(
    payload: schemas.AssignmentCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_faculty(current_user)

    # Faculty may only create assignments in classrooms they own.
    if payload.classroom_id and not is_admin(current_user):
        from database_classroom import Classroom as _Classroom
        classroom = db.query(_Classroom).filter(_Classroom.id == payload.classroom_id).first()
        if classroom is not None:
            assert_can_manage_classroom(db, current_user, classroom)

    assignment = DBAssignment(
        teacher_id=current_user["id"],
        title=payload.title,
        description=payload.description or "",
        due_date=payload.due_date,
        subject_id=payload.subject_id,
        classroom_id=payload.classroom_id,          # ← save classroom link
        total_marks=payload.total_marks,
        generation_method=payload.generation_method or "manual",
        status=payload.status or "draft",            # ← save status
    )
    db.add(assignment)
    db.flush()

    # Create LO mappings
    for lo_id in (payload.learning_outcome_ids or []):
        mapping = AssignmentLOMapping(
            assignment_id=assignment.id,
            learning_outcome_id=lo_id,
        )
        db.add(mapping)

    # Create questions if provided
    for idx, q in enumerate(payload.questions or []):
        question = DBQuestion(
            assignment_id=assignment.id,
            question_number=idx + 1,
            question_text=q.get("question_text", ""),
            marks=q.get("marks", 10),
            co_id=q.get("co_id"),
            difficulty=q.get("difficulty", "medium"),
        )
        db.add(question)

    db.commit()
    db.refresh(assignment)
    return assignment


@app.get("/api/assignments")
def list_assignments(
    teacher_id: str = None,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = visible_assignment_query(db, current_user)
    if teacher_id:
        if is_admin(current_user) or str(teacher_id) == str(current_user.get("id")):
            query = query.filter(DBAssignment.teacher_id == teacher_id)
        else:
            raise HTTPException(
                status_code=403,
                detail="You are not authorized to view another faculty member's assignments",
            )
    assignments = query.order_by(DBAssignment.created_at.desc()).all()
    if is_student(current_user):
        assignments = [
            a for a in assignments
            if authz.student_can_view_assignment(db, str(current_user.get("id")), a)
        ]

    # Manually serialize to include questions + co_code
    result = []
    for a in assignments:
        qs = []
        for q in (a.questions or []):
            co_code = None
            if q.co_id:
                co = db.query(CourseOutcome).filter(CourseOutcome.id == q.co_id).first()
                co_code = co.code if co else None
            qs.append({
                "id": q.id,
                "question_number": q.question_number,
                "question_text": q.question_text,
                "marks": q.marks,
                "difficulty": q.difficulty,
                "co_id": q.co_id,
                "co_code": co_code,
            })
        result.append({
            "id": a.id,
            "teacher_id": a.teacher_id,
            "title": a.title,
            "description": a.description or "",
            "due_date": a.due_date.isoformat() if a.due_date else None,
            "subject_id": a.subject_id,
            "classroom_id": str(a.classroom_id) if getattr(a, "classroom_id", None) else None,  # ← include classroom
            "total_marks": a.total_marks,
            "generation_method": a.generation_method,
            "status": getattr(a, "status", "draft"),
            "created_at": a.created_at.isoformat(),
            "updated_at": a.updated_at.isoformat(),
            "questions": qs,
        })
    return result


@app.get("/api/assignments/{assignment_id}", response_model=schemas.AssignmentResponse)
def get_assignment(
    assignment_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    a = db.query(DBAssignment).filter(DBAssignment.id == assignment_id).first()
    if not a:
        raise HTTPException(status_code=404, detail="Assignment not found")
    assert_can_view_assignment(db, current_user, a)
    return a


@app.delete("/api/assignments/{assignment_id}")
def delete_assignment(
    assignment_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    a = db.query(DBAssignment).filter(DBAssignment.id == assignment_id).first()
    if not a:
        raise HTTPException(status_code=404, detail="Assignment not found")
    assert_can_manage_assignment(db, current_user, a)
    db.delete(a)
    db.commit()
    return {"message": "Assignment deleted"}


# ============= ASSIGNMENT-LO MAPPING ENDPOINTS =============


@app.get("/api/assignment-lo-mappings")
def list_assignment_lo_mappings(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_faculty(current_user)
    query = (
        db.query(
            AssignmentLOMapping.id,
            AssignmentLOMapping.assignment_id,
            AssignmentLOMapping.learning_outcome_id,
            LearningOutcome.code.label("learning_outcome_code"),
            LearningOutcome.description.label("learning_outcome_description"),
        )
        .outerjoin(LearningOutcome, AssignmentLOMapping.learning_outcome_id == LearningOutcome.id)
    )
    if not is_admin(current_user):
        query = query.join(DBAssignment, DBAssignment.id == AssignmentLOMapping.assignment_id).filter(
            DBAssignment.teacher_id == str(current_user.get("id"))
        )
    rows = query.all()
    return [
        {
            "id": r.id,
            "assignment_id": r.assignment_id,
            "learning_outcome_id": r.learning_outcome_id,
            "learning_outcome_code": r.learning_outcome_code,
            "learning_outcome_description": r.learning_outcome_description,
        }
        for r in rows
    ]


# ============= QUESTIONS ENDPOINTS =============


@app.get("/api/assignments/{assignment_id}/questions", response_model=list[schemas.QuestionResponse])
def list_questions(
    assignment_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assignment = db.query(DBAssignment).filter(DBAssignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    assert_can_view_assignment(db, current_user, assignment)
    return (
        db.query(DBQuestion)
        .filter(DBQuestion.assignment_id == assignment_id)
        .order_by(DBQuestion.question_number)
        .all()
    )


@app.post("/api/assignments/{assignment_id}/questions", response_model=schemas.QuestionResponse, status_code=201)
def add_question(
    assignment_id: str,
    payload: schemas.QuestionCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_faculty(current_user)
    a = db.query(DBAssignment).filter(DBAssignment.id == assignment_id).first()
    if not a:
        raise HTTPException(status_code=404, detail="Assignment not found")
    assert_can_manage_assignment(db, current_user, a)
    max_num = db.query(func.max(DBQuestion.question_number)).filter(
        DBQuestion.assignment_id == assignment_id).scalar() or 0
    q = DBQuestion(
        assignment_id=assignment_id,
        question_number=max_num + 1,
        question_text=payload.question_text,
        marks=payload.marks,
        co_id=payload.co_id,
        difficulty=payload.difficulty or "medium",
    )
    db.add(q)
    db.commit()
    db.refresh(q)
    return q


@app.delete("/api/questions/{question_id}")
def delete_question(
    question_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_faculty(current_user)
    q = db.query(DBQuestion).filter(DBQuestion.id == question_id).first()
    if not q:
        raise HTTPException(status_code=404, detail="Question not found")
    assignment = db.query(DBAssignment).filter(DBAssignment.id == q.assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    assert_can_manage_assignment(db, current_user, assignment)
    db.delete(q)
    db.commit()
    return {"message": "Question deleted"}


# ============= PAST PAPER ENDPOINTS =============


@app.post("/api/subjects/{subject_id}/past-papers/upload")
async def upload_past_paper(
    subject_id: str,
    year: str = "",
    file: UploadFile = FastAPIFile(...),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Upload a previous year question paper PDF for a subject.
    Extracts individual questions and stores them in the DB for use as
    reference material during question generation.
    """
    require_faculty(current_user)
    subject = db.query(Subject).filter(Subject.id == subject_id).first()
    if subject is None:
        raise HTTPException(status_code=404, detail="Subject not found")
    if (
        not is_admin(current_user)
        and subject.created_by
        and str(subject.created_by) != str(current_user.get("id"))
    ):
        raise HTTPException(
            status_code=403, detail="You can only upload past papers for your own subjects")

    subject = db.query(Subject).filter(Subject.id == subject_id).first()
    if not subject:
        raise HTTPException(status_code=404, detail="Subject not found")

    contents = await file.read()

    # Extract text from PDF
    raw_text = ""
    try:
        # pyrefly: ignore [missing-import]
        import fitz
        doc = fitz.open(stream=contents, filetype="pdf")
        raw_text = "\n".join(page.get_text() for page in doc)
        doc.close()
    except Exception:
        try:
            # pyrefly: ignore [missing-import]
            import pdfplumber, io
            pdf = pdfplumber.open(io.BytesIO(contents))
            raw_text = "\n".join(p.extract_text() or "" for p in pdf.pages)
            pdf.close()
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Could not extract PDF text: {e}")

    if not raw_text.strip():
        raise HTTPException(status_code=400, detail="No text could be extracted from the PDF")

    import re

    # ── Parse questions from extracted text ──
    # Heuristic: lines that start with Q/q followed by number, or "1." / "(1)" etc.
    q_pattern = re.compile(
        r"""
        (?:^|\n)                      # start of line
        (?:
            [Qq](?:uestion)?\.?\s*\d+ |  # Q1, Question 1, Q.1
            \d+[\.\)]\s+              |  # 1. or 1)
            \([a-zA-Z0-9]+\)\s+          # (a) or (1)
        )
        (.{15,})                       # question body (at least 15 chars)
        """,
        re.VERBOSE | re.MULTILINE
    )

    parsed_qs = [m.group(0).strip() for m in q_pattern.finditer(raw_text)]

    # Fallback: split on numbered lines if regex found nothing
    if not parsed_qs:
        for line in raw_text.split("\n"):
            line = line.strip()
            if re.match(r"^\d+[\.\)]\s+\S", line) and len(line) > 15:
                parsed_qs.append(line)

    if not parsed_qs:
        raise HTTPException(
            status_code=422,
            detail="Could not detect any questions in the uploaded PDF. "
                   "Ensure questions are formatted with numbers (e.g. '1.', 'Q1:')."
        )

    # ── Auto-detect difficulty from bloom's keywords ──
    easy_kw = re.compile(r"\b(define|list|state|identify|what is|name|give)\b", re.I)
    hard_kw = re.compile(r"\b(analyze|design|evaluate|implement|justify|critique|derive|prove)\b", re.I)

    def detect_difficulty(text: str) -> str:
        if hard_kw.search(text):
            return "hard"
        if easy_kw.search(text):
            return "easy"
        return "medium"

    # Remove existing past paper questions for this subject+year before re-importing
    existing = db.query(PastPaperQuestion).filter(
        PastPaperQuestion.subject_id == subject_id,
        PastPaperQuestion.year == (year or None),
    ).all()
    for q in existing:
        db.delete(q)

    saved = []
    for q_text in parsed_qs:
        clean = re.sub(r"\s+", " ", q_text).strip()
        if len(clean) < 15:
            continue
        db_q = PastPaperQuestion(
            subject_id=subject_id,
            question_text=clean,
            year=year or None,
            difficulty=detect_difficulty(clean),
            created_by=current_user["id"],
        )
        db.add(db_q)
        saved.append(clean)

    db.commit()
    return {
        "message": f"{len(saved)} questions extracted and saved from the past paper.",
        "year": year or "unspecified",
        "questions_count": len(saved),
    }


@app.get("/api/subjects/{subject_id}/past-papers")
def list_past_paper_questions(
    subject_id: str,
    difficulty: str = "",
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List all past paper questions stored for a subject."""
    query = db.query(PastPaperQuestion).filter(PastPaperQuestion.subject_id == subject_id)
    if difficulty:
        query = query.filter(PastPaperQuestion.difficulty == difficulty)
    questions = query.order_by(PastPaperQuestion.year.desc(), PastPaperQuestion.created_at).all()
    return [
        {"id": q.id, "question_text": q.question_text, "year": q.year, "difficulty": q.difficulty}
        for q in questions
    ]


@app.delete("/api/subjects/{subject_id}/past-papers")
def clear_past_papers(
    subject_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete all past paper questions for a subject."""
    require_faculty(current_user)
    subject = db.query(Subject).filter(Subject.id == subject_id).first()
    if subject is None:
        raise HTTPException(status_code=404, detail="Subject not found")
    if (
        not is_admin(current_user)
        and subject.created_by
        and str(subject.created_by) != str(current_user.get("id"))
    ):
        raise HTTPException(
            status_code=403, detail="You can only clear past papers for your own subjects")
    deleted = db.query(PastPaperQuestion).filter(PastPaperQuestion.subject_id == subject_id).delete()
    db.commit()
    return {"message": f"{deleted} past paper questions deleted."}


# ============= QUESTION GENERATION ENDPOINTS =============


@app.post("/api/generate-questions/co-based")
def generate_questions_co_based(
    payload: schemas.COBasedGenerationRequest,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Generate assignment questions based on selected Course Outcomes"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can generate questions")

    cos = db.query(CourseOutcome).filter(
        CourseOutcome.id.in_(payload.co_ids)).all()
    if not cos:
        raise HTTPException(
            status_code=404, detail="No matching Course Outcomes found")

    los = db.query(LearningOutcome).filter(
        LearningOutcome.course_outcome_id.in_(payload.co_ids)
    ).all()

    import random

    # Rich, distinct question templates per difficulty
    templates = {
        "easy": [
            "Define the term '{topic}' in your own words.",
            "List the key characteristics of {topic}.",
            "State the purpose of {topic} with a suitable example.",
            "Identify the main components involved in {topic}.",
            "What do you understand by {topic}? Explain briefly.",
            "Describe how {topic} is used in practice.",
        ],
        "medium": [
            "Explain the working principle of {topic} with a neat diagram.",
            "Compare and contrast {topic} with a related concept.",
            "Illustrate the step-by-step process involved in {topic}.",
            "Discuss the advantages and limitations of {topic}.",
            "How does {topic} differ from its alternatives? Justify your answer.",
            "With the help of an example, explain the significance of {topic}.",
        ],
        "hard": [
            "Analyze the impact of {topic} on system performance and efficiency.",
            "Design a solution that incorporates {topic}. Justify your design choices.",
            "Critically evaluate the role of {topic} in a real-world scenario.",
            "Implement an algorithm/approach for {topic} and trace it with an example.",
            "Compare competing approaches to {topic} and recommend the most suitable one.",
            "Given a problem scenario, apply the concepts of {topic} to derive a solution.",
        ],
    }

    tmpl_list = templates.get(payload.difficulty, templates["medium"])
    questions = []
    q_per_co = max(1, payload.num_questions // len(cos))
    remainder = payload.num_questions - q_per_co * len(cos)
    qnum = 0

    for i, co in enumerate(cos):
        co_los = [lo for lo in los if lo.course_outcome_id == co.id]
        count = q_per_co + (1 if i < remainder else 0)

        # Build a pool of unique topics: prefer LO descriptions, fall back to CO
        topics = [lo.description.rstrip(".") for lo in co_los] if co_los else [co.description.rstrip(".")]
        # Shuffle so different calls give different order
        random.shuffle(topics)

        used_templates = []
        for j in range(count):
            qnum += 1
            topic = topics[j % len(topics)]

            # Pick a template not used consecutively; cycle through all before repeating
            available = [t for t in tmpl_list if t not in used_templates] or tmpl_list[:]
            tmpl = random.choice(available)
            used_templates.append(tmpl)
            if len(used_templates) > len(tmpl_list) // 2:
                used_templates.pop(0)

            q_text = tmpl.format(topic=topic)
            questions.append({
                "question_number": qnum,
                "question_text": q_text,
                "marks": payload.marks_per_question,
                "co_id": co.id,
                "co_code": co.code,
                "difficulty": payload.difficulty,
                "source": "generated",
            })

    # ── Blend in past paper questions (up to 40% of total) ──
    # Get subject_id from any of the COs
    subject_id = cos[0].subject_id if cos else None
    if subject_id:
        past_qs = db.query(PastPaperQuestion).filter(
            PastPaperQuestion.subject_id == subject_id,
            PastPaperQuestion.difficulty == payload.difficulty,
        ).all()

        if past_qs:
            random.shuffle(past_qs)
            blend_count = max(1, payload.num_questions * 2 // 5)  # 40%
            selected_past = past_qs[:blend_count]

            # Insert past questions at evenly spaced slots
            step = max(1, len(questions) // (len(selected_past) + 1))
            offset = 0
            for pq in selected_past:
                insert_pos = min(offset + step, len(questions))
                questions.insert(insert_pos, {
                    "question_number": 0,  # renumbered below
                    "question_text": pq.question_text,
                    "marks": payload.marks_per_question,
                    "co_id": None,
                    "co_code": None,
                    "difficulty": pq.difficulty,
                    "source": f"past_paper_{pq.year or 'unknown'}",
                })
                offset = insert_pos + 1

            # Renumber all questions sequentially
            for idx, q in enumerate(questions):
                q["question_number"] = idx + 1

    total_marks = len(questions) * payload.marks_per_question
    return {"questions": questions, "total_marks": total_marks}


@app.post("/api/generate-questions/syllabus-based")
def generate_questions_syllabus_based(
    payload: schemas.SyllabusGenerationRequest,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Generate questions from pasted syllabus text"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can generate questions")

    text = payload.syllabus_text.strip()
    if not text:
        raise HTTPException(
            status_code=400, detail="No syllabus text provided")

    import re, random

    # Extract meaningful topic phrases (sentences/clauses > 8 chars, deduplicated)
    raw_lines = [l.strip() for l in re.split(r'[\n;]+', text) if len(l.strip()) > 8]
    # Deduplicate while preserving order
    seen = set()
    lines = []
    for l in raw_lines:
        key = l.lower()
        if key not in seen:
            seen.add(key)
            lines.append(l)
    if not lines:
        lines = [text[:300]]

    templates = {
        "easy": [
            "Define the following concept: {topic}.",
            "In brief, what is meant by '{topic}'?",
            "List the key points related to: {topic}.",
            "State and explain: {topic}.",
            "What is the significance of {topic}? Give one example.",
            "Identify the components or stages involved in: {topic}.",
        ],
        "medium": [
            "Explain with an example: {topic}.",
            "Discuss the role and importance of: {topic}.",
            "How is {topic} applied in real systems? Illustrate with a diagram.",
            "Compare the approaches used in {topic}.",
            "Elaborate on the working of: {topic}.",
            "What are the advantages and disadvantages of {topic}?",
        ],
        "hard": [
            "Critically analyze the following concept: {topic}.",
            "Design and implement a solution for: {topic}. Justify your approach.",
            "Evaluate the effectiveness of different strategies for {topic}.",
            "Given a scenario, apply the principles of {topic} to solve it.",
            "Trace through the algorithm or process described in: {topic}.",
            "Compare competing methodologies for {topic} and suggest the best fit.",
        ],
    }

    tmpl_list = templates.get(payload.difficulty, templates["medium"])
    random.shuffle(lines)  # randomize topic order each call

    questions = []
    used_templates: list = []
    for i in range(payload.num_questions):
        topic = lines[i % len(lines)].rstrip(".")

        available = [t for t in tmpl_list if t not in used_templates] or tmpl_list[:]
        tmpl = random.choice(available)
        used_templates.append(tmpl)
        if len(used_templates) > len(tmpl_list) // 2:
            used_templates.pop(0)

        questions.append({
            "question_number": i + 1,
            "question_text": tmpl.format(topic=topic),
            "marks": payload.marks_per_question,
            "co_id": None,
            "co_code": None,
            "difficulty": payload.difficulty,
        })

    return {"questions": questions, "total_marks": len(questions) * payload.marks_per_question}


@app.post("/api/extract-text/pdf")
async def extract_text_from_pdf(
    file: UploadFile = FastAPIFile(...),
    current_user: dict = Depends(get_current_user),
):
    """Extract text from an uploaded PDF file"""
    try:
        # pyrefly: ignore [missing-import]
        import fitz  # PyMuPDF
    except ImportError:
        try:
            # pyrefly: ignore [missing-import]
            import pdfplumber
        except ImportError:
            raise HTTPException(
                status_code=500, detail="No PDF parser available. Install pymupdf or pdfplumber.")

    contents = await file.read()

    import uuid as uuid_mod
    import os
    ext = os.path.splitext(file.filename or "")[1] or ".pdf"
    new_filename = f"material_{uuid_mod.uuid4().hex}{ext}"
    file_path_full = os.path.join(UPLOADS_DIR, new_filename)
    
    with open(file_path_full, "wb") as f:
        f.write(contents)

    # Try PyMuPDF first
    try:
        # pyrefly: ignore [missing-import]
        import fitz
        doc = fitz.open(stream=contents, filetype="pdf")
        text_parts = []
        for page in doc:
            text_parts.append(page.get_text())
        doc.close()
        return {"text": "\n".join(text_parts), "pages": len(text_parts), "file_path": new_filename}
    except Exception:
        pass

    # Fallback to pdfplumber
    try:
        # pyrefly: ignore [missing-import]
        import pdfplumber
        import io
        pdf = pdfplumber.open(io.BytesIO(contents))
        text_parts = []
        for page in pdf.pages:
            t = page.extract_text()
            if t:
                text_parts.append(t)
        pdf.close()
        return {"text": "\n".join(text_parts), "pages": len(text_parts), "file_path": new_filename}
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"PDF extraction failed: {str(e)}")


@app.post("/api/extract-text/image")
async def extract_text_from_image(
    file: UploadFile = FastAPIFile(...),
    current_user: dict = Depends(get_current_user),
):
    """Extract text from an uploaded image using OCR (Tesseract)"""
    try:
        # pyrefly: ignore [missing-import]
        import pytesseract
        # pyrefly: ignore [missing-import]
        from PIL import Image
        import io
    except ImportError:
        raise HTTPException(
            status_code=500, detail="OCR libraries not available. Install pytesseract and Pillow.")

    contents = await file.read()
    try:
        img = Image.open(io.BytesIO(contents))
        text = pytesseract.image_to_string(img)
        return {"text": text}
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"OCR extraction failed: {str(e)}")


# ============= MODEL SOLUTION ENDPOINTS =============


@app.post("/api/model-solutions", response_model=schemas.ModelSolutionResponse, status_code=201)
def create_model_solution(
    payload: schemas.ModelSolutionCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_faculty(current_user)
    assignment = db.query(DBAssignment).filter(
        DBAssignment.id == payload.assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    assert_can_manage_assignment(db, current_user, assignment)
    sol = DBModelSolution(
        assignment_id=payload.assignment_id,
        question_id=payload.question_id,
        solution_text=payload.solution_text or "",
        rubric=payload.rubric or "",
        created_by=current_user["id"],
    )
    db.add(sol)
    db.commit()
    db.refresh(sol)
    return sol


@app.get("/api/model-solutions", response_model=list[schemas.ModelSolutionResponse])
def list_model_solutions(
    assignment_id: str = None,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # Model solutions expose the answer key: faculty/admin only, scoped to
    # assignments the caller owns.
    require_faculty(current_user)
    q = db.query(DBModelSolution)
    if not is_admin(current_user):
        q = q.join(
            DBAssignment, DBAssignment.id == DBModelSolution.assignment_id
        ).filter(DBAssignment.teacher_id == str(current_user.get("id")))
    if assignment_id:
        q = q.filter(DBModelSolution.assignment_id == assignment_id)
    return q.all()


@app.delete("/api/model-solutions/{solution_id}")
def delete_model_solution(
    solution_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_faculty(current_user)
    sol = db.query(DBModelSolution).filter(
        DBModelSolution.id == solution_id).first()
    if not sol:
        raise HTTPException(status_code=404, detail="Model solution not found")
    assignment = db.query(DBAssignment).filter(
        DBAssignment.id == sol.assignment_id).first()
    if assignment:
        assert_can_manage_assignment(db, current_user, assignment)
    db.delete(sol)
    db.commit()
    return {"message": "Deleted"}


# ──────────────────────────────────────────────────────────────────────
# SHARED AUTO-EVALUATION HELPER
# ──────────────────────────────────────────────────────────────────────
def _score_structured_rubric(rubric: str, answer: str, max_marks: int) -> list[dict] | None:
    """Return deterministic criterion scores for valid JSON rubrics only."""
    import json
    try:
        parsed = json.loads(rubric)
    except (TypeError, ValueError):
        return None

    criteria = parsed.get("criteria") if isinstance(parsed, dict) else parsed
    if not isinstance(criteria, list):
        return None

    answer_lower = (answer or "").lower()
    results = []
    total_weight = sum(float(item.get("marks", item.get("weight", 1)) or 1)
                       for item in criteria if isinstance(item, dict)) or 1
    for index, item in enumerate(criteria, start=1):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("criterion") or f"Criterion {index}")
        raw_keywords = item.get("keywords") or item.get("terms") or item.get("evidence") or [name]
        keywords = [str(value).strip().lower() for value in raw_keywords] if isinstance(raw_keywords, list) else [str(raw_keywords).strip().lower()]
        keywords = [value for value in keywords if value]
        matched = [value for value in keywords if value in answer_lower]
        weight = float(item.get("marks", item.get("weight", 1)) or 1)
        ratio = len(matched) / len(keywords) if keywords else 0.0
        results.append({
            "criterion": name,
            "score": round(weight * ratio, 2),
            "max_score": round(weight, 2),
            "matched": bool(matched),
            "matched_keywords": matched,
            "weight": round(weight / total_weight, 4),
        })
    return results or None


def _rubric_results_for_question(solutions: list, question_id: str | None, answer: str, max_marks: int) -> list[dict] | None:
    for solution in solutions:
        if solution.question_id == question_id or solution.question_id is None:
            results = _score_structured_rubric(solution.rubric or "", answer, max_marks)
            if results is not None:
                return results
    return None


def _run_auto_evaluation(submission_id: str, db: Session) -> dict:
    """Score a student submission against model solutions and autosave.
    Returns a summary dict. Safe to call multiple times (upsert)."""
    import re as _re

    sub = db.query(DBSubmission).filter(DBSubmission.id == submission_id).first()
    if not sub:
        return {"error": "submission not found"}

    questions = (
        db.query(DBQuestion)
        .filter(DBQuestion.assignment_id == sub.assignment_id)
        .order_by(DBQuestion.question_number)
        .all()
    )

    solutions = db.query(DBModelSolution).filter(
        DBModelSolution.assignment_id == sub.assignment_id
    ).all()

    if not solutions:
        return {"skipped": "no model solutions uploaded yet"}

    # Build solution lookup
    sol_by_q: dict = {}
    general_sol = ""
    for s in solutions:
        if s.question_id:
            sol_by_q[s.question_id] = s.solution_text or ""
        else:
            general_sol += (s.solution_text or "") + "\n"

    # Try to extract text from the student's uploaded PDF
    student_pdf_text = ""
    if sub.pdf_path:
        pdf_filepath = os.path.join(UPLOADS_DIR, sub.pdf_path)
        if os.path.exists(pdf_filepath):
            try:
                # pyrefly: ignore [missing-import]
                import fitz
                doc = fitz.open(pdf_filepath)
                for page in doc:
                    student_pdf_text += page.get_text() + "\n"
                doc.close()
            except Exception:
                try:
                    # pyrefly: ignore [missing-import]
                    import pdfplumber
                    pdf = pdfplumber.open(pdf_filepath)
                    for page in pdf.pages:
                        t = page.extract_text()
                        if t:
                            student_pdf_text += t + "\n"
                    pdf.close()
                except Exception:
                    pass

    # Combine all text sources for the student answer
    student_text = (
        (student_pdf_text or "")
        + "\n" + (sub.content or "")
        + "\n" + (sub.extracted_text or "")
    ).strip()

    # ── IDENTICAL PDF / TEXT DETECTION ──────────────────────────────
    # If the student submitted the exact same PDF as the model solution
    # (byte-for-byte OR extracted text is virtually identical),
    # award full marks (100%) immediately without running AI scoring.
    pdf_is_identical = False

    # 1) Raw-bytes comparison against every uploaded solution PDF
    if sub.pdf_path and not pdf_is_identical:
        student_pdf_path = os.path.join(UPLOADS_DIR, sub.pdf_path)
        if os.path.exists(student_pdf_path):
            with open(student_pdf_path, "rb") as _sf:
                _student_bytes = _sf.read()
            for _sol in solutions:
                if getattr(_sol, "file_path", None):
                    _sol_pdf_path = os.path.join(UPLOADS_DIR, _sol.file_path)
                    if os.path.exists(_sol_pdf_path):
                        with open(_sol_pdf_path, "rb") as _tf:
                            _sol_bytes = _tf.read()
                        if _student_bytes == _sol_bytes:
                            pdf_is_identical = True
                            break

    # 2) Extracted-text near-identity check (covers scanned/re-saved PDFs)
    if not pdf_is_identical and student_text:
        _all_model_text = " ".join(
            (s.solution_text or "") for s in solutions
        ).strip()
        if _all_model_text:
            _text_sim = _compute_similarity(student_text, _all_model_text)
            if _text_sim >= 0.99:
                pdf_is_identical = True
    # ────────────────────────────────────────────────────────────────

    # Split by Q1, Q2 … markers if present
    q_pattern = _re.compile(r'(?:Q|Question)\s*(\d+)', _re.IGNORECASE)
    chunks: dict = {}
    parts = q_pattern.split(student_text)
    if len(parts) > 1:
        for i in range(1, len(parts) - 1, 2):
            try:
                qnum = int(parts[i])
                chunks[qnum] = parts[i + 1].strip()
            except (ValueError, IndexError):
                pass

    total_ai = 0.0
    total_max = 0
    results = []

    for q in questions:
        student_ans = chunks.get(q.question_number, "")
        if not student_ans and len(questions) == 1:
            student_ans = student_text

        # ── If submitted PDF is identical to model solution → 100% ──
        if pdf_is_identical:
            sim = 1.0
            ai_score = float(q.marks)
            feedback = (
                f"✅ Submitted PDF is identical to the model solution. "
                f"Full marks awarded: {ai_score}/{q.marks}."
            )
        else:
            model_ans = sol_by_q.get(q.id, general_sol).strip()
            sim = _compute_similarity(student_ans, model_ans) if model_ans else 0.0
            ai_score = round(sim * q.marks, 1)

            # Rubric keyword bonus (up to 30% extra weight)
            rubric_sols = [s for s in solutions if s.question_id == q.id or not s.question_id]
            rubric_bonus = 0.0
            for rs in rubric_sols:
                if rs.rubric:
                    keywords = [kw.strip().lower() for kw in rs.rubric.split(",") if kw.strip()]
                    if keywords:
                        matched = sum(1 for kw in keywords if kw in student_ans.lower())
                        rubric_bonus = round((matched / len(keywords)) * q.marks * 0.3, 1)

            ai_score = min(float(q.marks), round(ai_score + rubric_bonus, 1))

            feedback = (
                f"Similarity with model answer: {sim:.0%}. "
                f"AI score: {ai_score}/{q.marks}."
            )
            if sim < 0.3:
                feedback += " ⚠ Low similarity — review this question."
            elif sim > 0.7:
                feedback += " ✓ Good coverage of the model answer."

        criteria_results = _rubric_results_for_question(solutions, q.id, student_ans, q.marks)
        if criteria_results is not None and not pdf_is_identical:
            criterion_max = sum(item["max_score"] for item in criteria_results) or 1
            criterion_score = sum(item["score"] for item in criteria_results)
            ai_score = min(float(q.marks), round(criterion_score / criterion_max * q.marks, 1))

        # Upsert evaluation row
        existing_ev = db.query(DBQuestionEvaluation).filter(
            DBQuestionEvaluation.submission_id == submission_id,
            DBQuestionEvaluation.question_id == q.id,
        ).first()
        if existing_ev:
            existing_ev.student_answer_text = student_ans
            existing_ev.ai_score = ai_score
            existing_ev.final_score = ai_score
            existing_ev.similarity_score = sim
            existing_ev.evaluation_feedback = feedback
        else:
            db.add(DBQuestionEvaluation(
                submission_id=submission_id,
                question_id=q.id,
                student_answer_text=student_ans,
                ai_score=ai_score,
                final_score=ai_score,
                max_marks=q.marks,
                similarity_score=sim,
                evaluation_feedback=feedback,
            ))

        total_ai += ai_score
        total_max += q.marks
        results.append({"question_id": q.id, "q_num": q.question_number,
                "ai_score": ai_score, "max": q.marks, "sim": sim,
                "criteria_results": criteria_results})

    # ── NO-QUESTIONS FALLBACK ─────────────────────────────────────────
    # If the assignment has no questions defined, score the entire
    # student submission against the combined model solution text,
    # using assignment.total_marks as the ceiling.
    if not questions:
        assignment_obj = db.query(DBAssignment).filter(
            DBAssignment.id == sub.assignment_id
        ).first()
        total_marks_fallback = int((assignment_obj.total_marks or 100) if assignment_obj else 100)

        if pdf_is_identical:
            sim_fallback = 1.0
            earned_fallback = float(total_marks_fallback)
            fb_feedback = (
                f"\u2705 Submitted PDF is identical to the model solution. "
                f"Full marks awarded: {earned_fallback}/{total_marks_fallback}."
            )
        else:
            _all_model_fb = (general_sol.strip() or " ".join(
                (s.solution_text or "") for s in solutions if s.solution_text
            ).strip())
            sim_fallback = _compute_similarity(student_text, _all_model_fb) if _all_model_fb else 0.0

            # Rubric keyword bonus on the whole submission
            rubric_bonus_fb = 0.0
            for rs in solutions:
                if rs.rubric:
                    kws = [kw.strip().lower() for kw in rs.rubric.split(",") if kw.strip()]
                    if kws and student_text:
                        matched_fb = sum(1 for kw in kws if kw in student_text.lower())
                        rubric_bonus_fb = max(
                            rubric_bonus_fb,
                            round((matched_fb / len(kws)) * total_marks_fallback * 0.3, 1)
                        )

            earned_fallback = min(
                float(total_marks_fallback),
                round(sim_fallback * total_marks_fallback + rubric_bonus_fb, 1)
            )
            fb_feedback = (
                f"Similarity with model answer: {sim_fallback:.0%}. "
                f"AI score: {earned_fallback}/{total_marks_fallback}."
            )
            if sim_fallback < 0.3:
                fb_feedback += " \u26a0 Low similarity \u2014 review your answer."
            elif sim_fallback > 0.7:
                fb_feedback += " \u2713 Good coverage of the model answer."

        fallback_criteria = _rubric_results_for_question(solutions, None, student_text, total_marks_fallback)
        if fallback_criteria is not None and not pdf_is_identical:
            criterion_max = sum(item["max_score"] for item in fallback_criteria) or 1
            criterion_score = sum(item["score"] for item in fallback_criteria)
            earned_fallback = min(float(total_marks_fallback), round(criterion_score / criterion_max * total_marks_fallback, 1))
        total_ai = earned_fallback
        total_max = total_marks_fallback
        results.append({
            "question_id": None,
            "q_num": 0,
            "ai_score": earned_fallback,
            "max": total_marks_fallback,
            "sim": 1.0 if pdf_is_identical else sim_fallback,
            "note": "whole-submission fallback (no questions defined)",
            "criteria_results": fallback_criteria,
        })
    # ────────────────────────────────────────────────────────────────

    # Save total marks on the submission
    percentage = round((total_ai / total_max * 100) if total_max else 0, 1)
    sub.marks = int(round(total_ai))
    db.flush()

    # ── Update StudentPerformance.assignment_scores for LES engine ──
    perf = db.query(StudentPerformance).filter(
        StudentPerformance.student_id == sub.student_id
    ).first()
    if perf:
        # Blend new score with existing (rolling average)
        prev = perf.assignment_scores or 0
        perf.assignment_scores = int(round((prev + percentage) / 2))
    else:
        db.add(StudentPerformance(
            student_id=sub.student_id,
            assignment_scores=int(percentage),
        ))

    db.commit()
    return {"total_ai": total_ai, "total_max": total_max, "percentage": percentage,
            "evaluations": results}


@app.post("/api/model-solutions/upload-pdf")
async def upload_model_solution_pdf(
    assignment_id: str = Form(...),
    file: UploadFile = FastAPIFile(...),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Upload a PDF model solution and extract text from it"""
    require_faculty(current_user)
    assignment = db.query(DBAssignment).filter(
        DBAssignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    assert_can_manage_assignment(db, current_user, assignment)

    # Save file
    ext = file.filename.split(".")[-1] if file.filename else "pdf"
    filename = f"solutions/{uuid_mod.uuid4()}.{ext}"
    sol_dir = os.path.join(UPLOADS_DIR, "solutions")
    os.makedirs(sol_dir, exist_ok=True)
    filepath = os.path.join(UPLOADS_DIR, filename)
    contents = await file.read()
    with open(filepath, "wb") as f:
        f.write(contents)

    # Extract text
    extracted = ""
    try:
        # pyrefly: ignore [missing-import]
        import fitz
        doc = fitz.open(filepath)
        for page in doc:
            extracted += page.get_text() + "\n"
        doc.close()
    except Exception:
        try:
            # pyrefly: ignore [missing-import]
            import pdfplumber
            pdf = pdfplumber.open(filepath)
            for page in pdf.pages:
                t = page.extract_text()
                if t:
                    extracted += t + "\n"
            pdf.close()
        except Exception:
            pass

    sol = DBModelSolution(
        assignment_id=assignment_id,
        solution_text=extracted.strip(),
        file_path=filename,
        created_by=current_user["id"],
    )
    db.add(sol)
    db.commit()
    db.refresh(sol)

    # ── AUTO-EVALUATE all existing submissions for this assignment ──
    existing_submissions = db.query(DBSubmission).filter(
        DBSubmission.assignment_id == assignment_id
    ).all()
    auto_results = []
    for sub in existing_submissions:
        result = _run_auto_evaluation(sub.id, db)
        auto_results.append({"submission_id": sub.id, "student_id": sub.student_id, "result": result})

    return {
        "id": sol.id,
        "assignment_id": sol.assignment_id,
        "file_path": filename,
        "extracted_text": extracted.strip()[:500],
        "solution_text": sol.solution_text,
        "auto_evaluated": len(auto_results),
        "evaluation_results": auto_results,
    }


# ============= STUDENT SUBMISSION ENDPOINT =============


@app.post("/api/submit-assignment")
async def submit_assignment_pdf(
    assignment_id: str = Form(...),
    student_id: str = Form(None),
    file: UploadFile = FastAPIFile(...),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Student submits a PDF solution for an assignment"""
    # Verify assignment exists
    assignment = db.query(DBAssignment).filter(
        DBAssignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")

    # Save file to uploads dir
    ext = (file.filename or "upload").split(".")[-1]
    filename = f"submissions/{uuid_mod.uuid4()}.{ext}"
    sub_dir = os.path.join(UPLOADS_DIR, "submissions")
    os.makedirs(sub_dir, exist_ok=True)
    filepath = os.path.join(UPLOADS_DIR, filename)
    contents = await file.read()
    with open(filepath, "wb") as f:
        f.write(contents)

    # Check for existing submission (upsert)
    sid = student_id or current_user["id"]
    existing = db.query(DBSubmission).filter(
        DBSubmission.assignment_id == assignment_id,
        DBSubmission.student_id == sid,
    ).first()

    if existing:
        existing.pdf_path = filename
        existing.content = f"Submitted file: {file.filename}"
        db.commit()
        db.refresh(existing)
        sid = existing.id
    else:
        submission = DBSubmission(
            assignment_id=assignment_id,
            student_id=sid,
            content=f"Submitted file: {file.filename}",
            pdf_path=filename,
        )
        db.add(submission)
        db.commit()
        db.refresh(submission)
        sid = submission.id

    # ── AUTO-EVALUATE immediately if model solution exists ──
    auto_result = _run_auto_evaluation(sid, db)

    return {
        "id": sid,
        "assignment_id": assignment_id,
        "file_path": filename,
        "status": "updated" if existing else "submitted",
        "auto_evaluation": auto_result,
    }


# ============= RE-EVALUATE ENDPOINT =============


@app.post("/api/re-evaluate/{submission_id}")
def re_evaluate_submission(
    submission_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Re-run auto-evaluation for any existing submission.

    Useful when:
    - Submission was made BEFORE the model solution was uploaded.
    - Marks were stuck at 0 due to no questions being defined at the time.
    - Teacher uploads a new/corrected model solution and wants to re-score all.

    Re-evaluation WRITES marks, so only the assignment's faculty owner (or
    an administrator) may trigger it.  Students must never be able to
    trigger a grade change on their own or anyone else's submission.
    """
    sub = db.query(DBSubmission).filter(DBSubmission.id == submission_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Submission not found")

    assert_can_grade_submission(db, current_user, sub)

    result = _run_auto_evaluation(submission_id, db)

    # Refresh to get updated marks
    db.refresh(sub)

    return {
        "submission_id": submission_id,
        "student_id": sub.student_id,
        "marks": sub.marks,
        "evaluation_result": result,
    }


@app.post("/api/re-evaluate-assignment/{assignment_id}")
def re_evaluate_all_submissions(
    assignment_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Re-run auto-evaluation for ALL submissions of an assignment.

    Use this after uploading a new model solution so all existing
    submissions are scored immediately. Teacher only.
    """
    require_faculty(current_user)

    assignment = db.query(DBAssignment).filter(DBAssignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    assert_can_manage_assignment(db, current_user, assignment)

    submissions = db.query(DBSubmission).filter(
        DBSubmission.assignment_id == assignment_id
    ).all()

    if not submissions:
        return {"message": "No submissions found for this assignment", "evaluated": 0}

    results = []
    for sub in submissions:
        res = _run_auto_evaluation(sub.id, db)
        db.refresh(sub)
        results.append({
            "submission_id": sub.id,
            "student_id": sub.student_id,
            "marks": sub.marks,
            "result": res,
        })

    return {
        "assignment_id": assignment_id,
        "evaluated": len(results),
        "results": results,
    }


# ============= STUDENT ASSIGNMENTS ENDPOINT =============


@app.get("/api/student/assignments")
def get_student_assignments(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return all published assignments with submission status for the logged-in student.

    Includes per-question data and submission status for this student.
    """
    # Scope: admin sees all; faculty see their own; students only see
    # published assignments they are entitled to (classroom membership).
    assignments = (
        visible_assignment_query(db, current_user)
        .filter(DBAssignment.status == "published")
        .order_by(DBAssignment.created_at.desc())
        .all()
    )
    if is_student(current_user):
        assignments = [
            a for a in assignments
            if authz.student_can_view_assignment(db, str(current_user["id"]), a)
        ]

    result = []
    for a in assignments:
        # Questions
        questions = (
            db.query(DBQuestion)
            .filter(DBQuestion.assignment_id == a.id)
            .order_by(DBQuestion.question_number)
            .all()
        )
        qs = []
        for q in questions:
            co_code = None
            if q.co_id:
                co = db.query(CourseOutcome).filter(CourseOutcome.id == q.co_id).first()
                co_code = co.code if co else None
            qs.append({
                "id": q.id,
                "question_number": q.question_number,
                "question_text": q.question_text,
                "marks": q.marks,
                "difficulty": q.difficulty,
                "co_id": q.co_id,
                "co_code": co_code,
            })

        # Submission status for this student
        submission = db.query(DBSubmission).filter(
            DBSubmission.assignment_id == a.id,
            DBSubmission.student_id == current_user["id"],
        ).first()

        submission_status = "pending"
        submission_id = None
        submission_pdf_path = None
        score = None
        submitted_at = None
        if submission:
            submission_status = "graded" if submission.marks is not None else "submitted"
            submission_id = submission.id
            submission_pdf_path = submission.pdf_path
            score = submission.marks
            submitted_at = submission.submitted_at.isoformat() if submission.submitted_at else None

        result.append({
            "id": str(a.id),
            "title": a.title,
            "description": a.description or "",
            "due_date": a.due_date.isoformat() if a.due_date else None,
            "total_marks": a.total_marks,
            "status": a.status,
            "questions_count": len(qs),
            "questions": qs,
            "subject_id": a.subject_id,
            "created_at": a.created_at.isoformat(),
            "classroom_id": str(a.classroom_id) if a.classroom_id else None,
            "teacher_id": a.teacher_id,
            "generation_method": a.generation_method,
            "submission_status": submission_status,
            "submission_id": submission_id,
            "submission_pdf_path": submission_pdf_path,
            "score": score,
            "submitted_at": submitted_at,
        })
    return result


# ============= SUBMISSIONS LIST ENDPOINT =============


@app.get("/api/submissions")
def list_submissions_api(
    assignment_id: str = None,
    student_id: str = None,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List submissions, optionally filtered by assignment_id or student_id.

    Teachers can view all submissions.
    Students can only view their own submissions.
    """
    if is_student(current_user):
        # Students can only see their own submissions
        student_id = current_user["id"]
        query = db.query(DBSubmission).filter(
            DBSubmission.student_id == current_user["id"])
    else:
        query = db.query(DBSubmission)
        # Faculty only see submissions for assignments they own.
        if not is_admin(current_user):
            query = query.join(
                DBAssignment, DBAssignment.id == DBSubmission.assignment_id
            ).filter(DBAssignment.teacher_id == str(current_user.get("id")))
        if student_id:
            assert_can_access_student(db, current_user, student_id)
    if assignment_id:
        query = query.filter(DBSubmission.assignment_id == assignment_id)
    if student_id:
        query = query.filter(DBSubmission.student_id == student_id)

    submissions = query.order_by(DBSubmission.submitted_at.desc()).all()

    result = []
    for s in submissions:
        student = db.query(User).filter(User.id == s.student_id).first()
        result.append({
            "id": s.id,
            "assignment_id": s.assignment_id,
            "student_id": s.student_id,
            "student_name": student.name if student else s.student_id[:8],
            "student_email": student.email if student else "",
            "content": s.content or "",
            "marks": s.marks,
            "grade": s.grade,
            "feedback": s.feedback,
            "image_path": s.image_path,
            "pdf_path": s.pdf_path,
            "extracted_text": s.extracted_text,
            "submitted_at": s.submitted_at.isoformat() if s.submitted_at else None,
        })
    return result


def _compute_similarity(text_a: str, text_b: str) -> float:
    """Compute text similarity using TF-IDF + cosine similarity (scikit-learn)"""
    if not text_a.strip() or not text_b.strip():
        return 0.0
    try:
        # pyrefly: ignore [missing-import]
        from sklearn.feature_extraction.text import TfidfVectorizer
        # pyrefly: ignore [missing-import]
        from sklearn.metrics.pairwise import cosine_similarity
        vectorizer = TfidfVectorizer(stop_words="english")
        tfidf = vectorizer.fit_transform([text_a, text_b])
        sim = cosine_similarity(tfidf[0:1], tfidf[1:2])[0][0]
        return float(round(sim, 4))
    except Exception:
        # Fallback: simple keyword overlap
        words_a = set(text_a.lower().split())
        words_b = set(text_b.lower().split())
        if not words_a or not words_b:
            return 0.0
        overlap = words_a & words_b
        return round(len(overlap) / max(len(words_a), len(words_b)), 4)


@app.post("/api/evaluate-submission/{submission_id}")
def evaluate_submission(
    submission_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """AI-evaluate a student submission against model solutions"""
    sub = db.query(DBSubmission).filter(
        DBSubmission.id == submission_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Submission not found")
    # Evaluation writes marks: only the owning faculty member or an admin.
    assert_can_grade_submission(db, current_user, sub)

    # Get the assignment and its questions
    questions = (
        db.query(DBQuestion)
        .filter(DBQuestion.assignment_id == sub.assignment_id)
        .order_by(DBQuestion.question_number)
        .all()
    )

    # Get model solutions for this assignment
    solutions = db.query(DBModelSolution).filter(
        DBModelSolution.assignment_id == sub.assignment_id
    ).all()

    # Build solution text lookup by question_id, plus a general solution
    sol_by_q = {}
    general_sol = ""
    for s in solutions:
        if s.question_id:
            sol_by_q[s.question_id] = s.solution_text or ""
        else:
            general_sol += (s.solution_text or "") + "\n"

    # Student answer text (from submitted PDF + content + extracted_text)
    student_pdf_text_ev = ""
    if sub.pdf_path:
        _pdf_fp = os.path.join(UPLOADS_DIR, sub.pdf_path)
        if os.path.exists(_pdf_fp):
            try:
                # pyrefly: ignore [missing-import]
                import fitz as _fitz_ev
                _doc = _fitz_ev.open(_pdf_fp)
                for _pg in _doc:
                    student_pdf_text_ev += _pg.get_text() + "\n"
                _doc.close()
            except Exception:
                try:
                    # pyrefly: ignore [missing-import]
                    import pdfplumber as _plumb_ev
                    _pdf = _plumb_ev.open(_pdf_fp)
                    for _pg in _pdf.pages:
                        _t = _pg.extract_text()
                        if _t:
                            student_pdf_text_ev += _t + "\n"
                    _pdf.close()
                except Exception:
                    pass

    student_text = (
        (student_pdf_text_ev or "")
        + "\n" + (sub.content or "")
        + "\n" + (sub.extracted_text or "")
    ).strip()

    # ── IDENTICAL PDF / TEXT DETECTION ──────────────────────────────
    pdf_is_identical_ev = False

    # 1) Raw-bytes comparison
    if sub.pdf_path:
        _student_pdf_path = os.path.join(UPLOADS_DIR, sub.pdf_path)
        if os.path.exists(_student_pdf_path):
            with open(_student_pdf_path, "rb") as _sf:
                _sb = _sf.read()
            for _sol in solutions:
                if getattr(_sol, "file_path", None):
                    _sp = os.path.join(UPLOADS_DIR, _sol.file_path)
                    if os.path.exists(_sp):
                        with open(_sp, "rb") as _tf:
                            _tb = _tf.read()
                        if _sb == _tb:
                            pdf_is_identical_ev = True
                            break

    # 2) Extracted-text near-identity check
    if not pdf_is_identical_ev and student_text:
        _all_model = " ".join((s.solution_text or "") for s in solutions).strip()
        if _all_model and _compute_similarity(student_text, _all_model) >= 0.99:
            pdf_is_identical_ev = True
    # ────────────────────────────────────────────────────────────────

    # Split student text into per-question chunks if possible
    import re
    q_pattern = re.compile(r'(?:Q|Question)\s*(\d+)', re.IGNORECASE)
    chunks = {}
    parts = q_pattern.split(student_text)
    if len(parts) > 1:
        for i in range(1, len(parts) - 1, 2):
            try:
                qnum = int(parts[i])
                chunks[qnum] = parts[i + 1].strip()
            except (ValueError, IndexError):
                pass

    results = []
    total_ai = 0
    total_max = 0

    for q in questions:
        # Get student answer for this question
        student_ans = chunks.get(q.question_number, "")
        if not student_ans and not questions[0:1]:
            student_ans = student_text
        if not student_ans and len(questions) == 1:
            student_ans = student_text

        # ── If submitted PDF is identical to model solution → 100% ──
        if pdf_is_identical_ev:
            sim = 1.0
            ai_score = float(q.marks)
        else:
            # Get model answer
            model_ans = sol_by_q.get(q.id, general_sol).strip()

            # Compute similarity
            sim = _compute_similarity(student_ans, model_ans) if model_ans else 0.0
            ai_score = round(sim * q.marks, 1)

            # Check for rubric keywords
            rubric_sols = [s for s in solutions if s.question_id ==
                           q.id or not s.question_id]
            rubric_bonus = 0
            for rs in rubric_sols:
                if rs.rubric:
                    keywords = [kw.strip().lower()
                                for kw in rs.rubric.split(",") if kw.strip()]
                    if keywords:
                        matched = sum(
                            1 for kw in keywords if kw in student_ans.lower())
                        rubric_bonus = round(
                            (matched / len(keywords)) * q.marks * 0.3, 1)

            ai_score = min(q.marks, round(ai_score + rubric_bonus, 1))

        criteria_results = _rubric_results_for_question(solutions, q.id, student_ans, q.marks)
        if criteria_results is not None and not pdf_is_identical_ev:
            criterion_max = sum(item["max_score"] for item in criteria_results) or 1
            criterion_score = sum(item["score"] for item in criteria_results)
            ai_score = min(float(q.marks), round(criterion_score / criterion_max * q.marks, 1))

        # Check if evaluation already exists
        existing = db.query(DBQuestionEvaluation).filter(
            DBQuestionEvaluation.submission_id == submission_id,
            DBQuestionEvaluation.question_id == q.id,
        ).first()

        _ev_feedback = (
            f"\u2705 Submitted PDF is identical to the model solution. Full marks awarded: {ai_score}/{q.marks}."
            if pdf_is_identical_ev
            else f"Similarity: {sim:.2%}. AI assigned {ai_score}/{q.marks}."
        )

        if existing:
            existing.student_answer_text = student_ans
            existing.ai_score = ai_score
            existing.final_score = ai_score
            existing.similarity_score = sim
            existing.evaluation_feedback = _ev_feedback
            eval_obj = existing
        else:
            eval_obj = DBQuestionEvaluation(
                submission_id=submission_id,
                question_id=q.id,
                student_answer_text=student_ans,
                ai_score=ai_score,
                final_score=ai_score,
                max_marks=q.marks,
                similarity_score=sim,
                evaluation_feedback=_ev_feedback,
            )
            db.add(eval_obj)

        total_ai += ai_score
        total_max += q.marks
        results.append({
            "question_id": q.id,
            "question_number": q.question_number,
            "ai_score": ai_score,
            "max_marks": q.marks,
            "similarity": sim,
            "criteria_results": criteria_results,
        })

    # ── NO-QUESTIONS FALLBACK ─────────────────────────────────────────
    if not questions:
        assignment_obj = db.query(DBAssignment).filter(
            DBAssignment.id == sub.assignment_id
        ).first()
        total_marks_fallback = int((assignment_obj.total_marks or 100) if assignment_obj else 100)

        if pdf_is_identical_ev:
            sim_fallback = 1.0
            earned_fallback = float(total_marks_fallback)
            _ev_feedback = (
                f"\u2705 Submitted PDF is identical to the model solution. "
                f"Full marks awarded: {earned_fallback}/{total_marks_fallback}."
            )
        else:
            _all_model_fb = (general_sol.strip() or " ".join(
                (s.solution_text or "") for s in solutions if s.solution_text
            ).strip())
            sim_fallback = _compute_similarity(student_text, _all_model_fb) if _all_model_fb else 0.0

            rubric_bonus_fb = 0.0
            for rs in solutions:
                if rs.rubric:
                    kws = [kw.strip().lower() for kw in rs.rubric.split(",") if kw.strip()]
                    if kws and student_text:
                        matched_fb = sum(1 for kw in kws if kw in student_text.lower())
                        rubric_bonus_fb = max(
                            rubric_bonus_fb,
                            round((matched_fb / len(kws)) * total_marks_fallback * 0.3, 1)
                        )

            earned_fallback = min(
                float(total_marks_fallback),
                round(sim_fallback * total_marks_fallback + rubric_bonus_fb, 1)
            )
            _ev_feedback = (
                f"Similarity with model answer: {sim_fallback:.0%}. "
                f"AI score: {earned_fallback}/{total_marks_fallback}."
            )
            if sim_fallback < 0.3:
                _ev_feedback += " \u26a0 Low similarity \u2014 review your answer."
            elif sim_fallback > 0.7:
                _ev_feedback += " \u2713 Good coverage of the model answer."

        fallback_criteria = _rubric_results_for_question(solutions, None, student_text, total_marks_fallback)
        if fallback_criteria is not None and not pdf_is_identical_ev:
            criterion_max = sum(item["max_score"] for item in fallback_criteria) or 1
            criterion_score = sum(item["score"] for item in fallback_criteria)
            earned_fallback = min(float(total_marks_fallback), round(criterion_score / criterion_max * total_marks_fallback, 1))
        total_ai = earned_fallback
        total_max = total_marks_fallback
        
        # We can either create a dummy DBQuestionEvaluation here, or just not create one since question_id is required.
        # But wait, DBQuestionEvaluation requires question_id in its schema definition usually (nullable=True, actually!).
        existing_fb = db.query(DBQuestionEvaluation).filter(
            DBQuestionEvaluation.submission_id == submission_id,
            DBQuestionEvaluation.question_id == None
        ).first()
        
        if existing_fb:
            existing_fb.student_answer_text = student_text
            existing_fb.ai_score = earned_fallback
            existing_fb.final_score = earned_fallback
            existing_fb.similarity_score = sim_fallback
            existing_fb.max_marks = total_marks_fallback
            existing_fb.evaluation_feedback = _ev_feedback
        else:
            eval_obj = DBQuestionEvaluation(
                submission_id=submission_id,
                question_id=None,
                student_answer_text=student_text,
                ai_score=earned_fallback,
                final_score=earned_fallback,
                max_marks=total_marks_fallback,
                similarity_score=sim_fallback,
                evaluation_feedback=_ev_feedback,
            )
            db.add(eval_obj)

        results.append({
            "question_id": None,
            "question_number": 0,
            "ai_score": earned_fallback,
            "max_marks": total_marks_fallback,
            "similarity": sim_fallback,
            "criteria_results": fallback_criteria,
        })
    # ────────────────────────────────────────────────────────────────

    # Update submission total marks
    sub.marks = int(round(total_ai))
    db.commit()

    return {
        "submission_id": submission_id,
        "evaluations": results,
        "total_ai_score": total_ai,
        "total_max_marks": total_max,
        "identical_pdf": pdf_is_identical_ev,
    }


@app.get("/api/evaluations/{submission_id}", response_model=list[schemas.QuestionEvaluationResponse])
def get_evaluations(
    submission_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    submission = db.query(DBSubmission).filter(DBSubmission.id == submission_id).first()
    if not submission:
        raise HTTPException(status_code=404, detail="Submission not found")
    # Evaluations embed solution text and AI scores: ownership enforced.
    assert_can_view_submission(db, current_user, submission)
    evaluations = db.query(DBQuestionEvaluation).filter(
        DBQuestionEvaluation.submission_id == submission_id
    ).all()
    solutions = db.query(DBModelSolution).filter(
        DBModelSolution.assignment_id == submission.assignment_id
    ).all() if submission else []
    questions = {q.id: q for q in db.query(DBQuestion).filter(
        DBQuestion.assignment_id == submission.assignment_id
    ).all()} if submission else {}
    return [
        {
            "id": evaluation.id,
            "submission_id": evaluation.submission_id,
            "question_id": evaluation.question_id,
            "student_answer_text": evaluation.student_answer_text,
            "ai_score": evaluation.ai_score,
            "final_score": evaluation.final_score,
            "max_marks": evaluation.max_marks,
            "similarity_score": evaluation.similarity_score,
            "teacher_override": evaluation.teacher_override,
            "evaluation_feedback": evaluation.evaluation_feedback,
            "evaluated_at": evaluation.evaluated_at,
            "question_number": questions.get(evaluation.question_id).question_number if evaluation.question_id in questions else 0,
            "question_text": questions.get(evaluation.question_id).question_text if evaluation.question_id in questions else None,
            "criteria_results": _rubric_results_for_question(
                solutions, evaluation.question_id, evaluation.student_answer_text or "", evaluation.max_marks
            ),
        }
        for evaluation in evaluations
    ]


def _research_trend_response(trend: ResearchTrend) -> dict:
    return {
        "id": trend.id,
        "title": trend.title,
        "summary": trend.summary,
        "source": trend.source,
        "url": trend.url,
        "tags": [tag for tag in (trend.tags or "").split(",") if tag],
        "trend_date": trend.trend_date,
        "created_by": trend.created_by,
        "created_at": trend.created_at,
        "updated_at": trend.updated_at,
    }


@app.post("/api/research-trends", response_model=schemas.ResearchTrendResponse, status_code=201)
def create_research_trend(
    payload: schemas.ResearchTrendCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    trend = ResearchTrend(
        title=payload.title.strip(),
        summary=payload.summary.strip(),
        source=payload.source.strip() if payload.source else None,
        url=payload.url.strip() if payload.url else None,
        tags=",".join(tag.strip() for tag in payload.tags if tag.strip()),
        trend_date=payload.trend_date,
        created_by=current_user["id"],
    )
    db.add(trend)
    db.commit()
    db.refresh(trend)
    return _research_trend_response(trend)


@app.get("/api/research-trends", response_model=list[schemas.ResearchTrendResponse])
def list_research_trends(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    trends = db.query(ResearchTrend).order_by(ResearchTrend.created_at.desc()).all()
    return [_research_trend_response(trend) for trend in trends]


@app.get("/api/research-trends/search/crossref", response_model=list[schemas.ResearchTrendResponse])
def search_crossref_research_trends(
    q: str,
    rows: int = 10,
    current_user: dict = Depends(get_current_user),
):
    """Search Crossref without persisting results; import uses the normal CRUD endpoint."""
    query = q.strip()
    if not query:
        raise HTTPException(status_code=422, detail="Search query is required")
    rows = max(1, min(rows, 25))
    request_url = "https://api.crossref.org/works?" + urlencode({"query": query, "rows": rows, "select": "DOI,title,abstract,URL,published,author,container-title"})
    try:
        request = Request(request_url, headers={"User-Agent": "Smart-Learn/1.0 (research trends)"})
        with urlopen(request, timeout=10) as response:
            payload = __import__("json").load(response)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Crossref search failed: {exc}") from exc

    now = datetime.now(timezone.utc)
    results = []
    for item in payload.get("message", {}).get("items", []):
        title = (item.get("title") or [item.get("DOI") or "Untitled"])[0].strip()
        abstract = item.get("abstract") or ""
        abstract = __import__("re").sub(r"<[^>]+>", "", abstract).strip()
        published = item.get("published", {}).get("date-parts", [[]])[0]
        trend_date = "-".join(str(part) for part in published) if published else None
        authors = [author.get("family") or author.get("literal") for author in item.get("author", [])]
        tags = [tag for tag in authors[:3] if tag]
        results.append({
            "id": f"crossref:{item.get('DOI') or title}",
            "title": title,
            "summary": abstract[:5000],
            "source": (item.get("container-title") or ["Crossref"])[0],
            "url": item.get("URL") or (f"https://doi.org/{item['DOI']}" if item.get("DOI") else None),
            "tags": tags,
            "trend_date": trend_date,
            "created_by": "crossref",
            "created_at": now,
            "updated_at": now,
        })
    return results


@app.get("/api/research-trends/{trend_id}", response_model=schemas.ResearchTrendResponse)
def get_research_trend(
    trend_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    trend = db.query(ResearchTrend).filter(ResearchTrend.id == trend_id).first()
    if not trend:
        raise HTTPException(status_code=404, detail="Research trend not found")
    return _research_trend_response(trend)


@app.put("/api/research-trends/{trend_id}", response_model=schemas.ResearchTrendResponse)
def update_research_trend(
    trend_id: str,
    payload: schemas.ResearchTrendCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    trend = db.query(ResearchTrend).filter(ResearchTrend.id == trend_id).first()
    if not trend:
        raise HTTPException(status_code=404, detail="Research trend not found")
    authz.require_owner_or_admin(current_user, trend.created_by)
    trend.title = payload.title.strip()
    trend.summary = payload.summary.strip()
    trend.source = payload.source.strip() if payload.source else None
    trend.url = payload.url.strip() if payload.url else None
    trend.tags = ",".join(tag.strip() for tag in payload.tags if tag.strip())
    trend.trend_date = payload.trend_date
    db.commit()
    db.refresh(trend)
    return _research_trend_response(trend)


@app.delete("/api/research-trends/{trend_id}")
def delete_research_trend(
    trend_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    trend = db.query(ResearchTrend).filter(ResearchTrend.id == trend_id).first()
    if not trend:
        raise HTTPException(status_code=404, detail="Research trend not found")
    authz.require_owner_or_admin(current_user, trend.created_by)
    db.delete(trend)
    db.commit()
    return {"message": "Research trend deleted"}


@app.put("/api/evaluations/{evaluation_id}/override")
def override_evaluation(
    evaluation_id: str,
    payload: schemas.TeacherOverrideRequest,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Teacher overrides the AI score for a question evaluation"""
    # Grading actions are faculty-only, and assert_can_grade_submission below
    # additionally scopes faculty to the assignments they actually own.
    require_faculty(current_user)
    ev = db.query(DBQuestionEvaluation).filter(
        DBQuestionEvaluation.id == evaluation_id).first()
    if not ev:
        raise HTTPException(status_code=404, detail="Evaluation not found")
    parent = db.query(DBSubmission).filter(
        DBSubmission.id == ev.submission_id).first()
    if not parent:
        raise HTTPException(status_code=404, detail="Submission not found")
    # Score override is a grading action: owning faculty or admin only.
    assert_can_grade_submission(db, current_user, parent)
    ev.teacher_override = payload.final_score
    ev.final_score = payload.final_score
    if payload.feedback:
        ev.evaluation_feedback = payload.feedback
    db.commit()
    db.refresh(ev)

    # Recalculate submission total
    all_evals = db.query(DBQuestionEvaluation).filter(
        DBQuestionEvaluation.submission_id == ev.submission_id
    ).all()
    total = sum(e.final_score or 0 for e in all_evals)
    sub = db.query(DBSubmission).filter(
        DBSubmission.id == ev.submission_id).first()
    if sub:
        sub.marks = int(round(total))
        db.commit()

    return {"message": "Override applied", "final_score": ev.final_score, "submission_total": int(round(total))}


# ============= API SUBMISSIONS ENDPOINTS =============


@app.post("/api/submissions", response_model=schemas.APISubmissionResponse)
def create_submission(
    payload: schemas.APISubmissionCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assignment = db.query(DBAssignment).filter(
        DBAssignment.id == payload.assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")

    # Teachers may only create submissions for assignments they own and
    # students inside their authorized scope.  Students may only submit to
    # assignments they can actually view (published + enrolled classroom).
    if is_faculty(current_user) and not is_student(current_user):
        if not is_admin(current_user):
            assert_can_manage_assignment(db, current_user, assignment)
        if not payload.student_id:
            raise HTTPException(
                status_code=400,
                detail="student_id is required when creating a submission on behalf of a student",
            )
        assert_can_access_student(db, current_user, payload.student_id)
        target_student_id = payload.student_id
    else:
        assert_can_view_assignment(db, current_user, assignment)
        target_student_id = str(current_user["id"])

    # Check for existing submission (unique constraint)
    existing = db.query(DBSubmission).filter(
        DBSubmission.assignment_id == payload.assignment_id,
        DBSubmission.student_id == target_student_id,
    ).first()
    if existing:
        raise HTTPException(
            status_code=400,
            detail="Submission already exists for this student and assignment"
        )

    sub = DBSubmission(
        assignment_id=payload.assignment_id,
        student_id=target_student_id,
        content=payload.content,
        image_path=payload.image_path,
        pdf_path=payload.pdf_path,
        extracted_text=payload.extracted_text,
    )
    db.add(sub)
    db.commit()
    db.refresh(sub)
    return sub


# NOTE: a duplicate `GET /api/submissions` (list_submissions) used to be
# defined here.  FastAPI serves the FIRST registration (list_submissions_api
# above), so the unreachable duplicate was removed — guarded by
# test_sprint1_remainder.py::test_no_duplicate_routes.


@app.put("/api/submissions/{submission_id}", response_model=schemas.APISubmissionResponse)
def update_submission(
    submission_id: str,
    payload: schemas.APISubmissionUpdate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    sub = db.query(DBSubmission).filter(
        DBSubmission.id == submission_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Submission not found")
    # Only the owning faculty member (or an administrator) may change marks,
    # grade or feedback.  Students must never be able to write these fields,
    # even via a generic update request.
    assert_can_grade_submission(db, current_user, sub)
    if payload.marks is not None:
        sub.marks = payload.marks
    if payload.grade is not None:
        sub.grade = payload.grade
    if payload.feedback is not None:
        sub.feedback = payload.feedback
    db.commit()

    # ── AUTO-SAVE LES SNAPSHOT AFTER GRADING ──────────────────
    if LES_AVAILABLE and payload.marks is not None:
        try:
            from database import LESSnapshot, Assignment

            # Get assignment to find max_marks and subject_id
            assignment = db.query(Assignment).filter(
                Assignment.id == sub.assignment_id
            ).first()

            if assignment:
                max_marks = assignment.total_marks or 100
                score_percentage = (
                    payload.marks / max_marks * 100) if max_marks > 0 else 0

                student_data = {
                    # Default values (should come from StudentPerformance table)
                    "attendance": 75.0,
                    "assignment_scores": score_percentage,
                    "internal_assessment": 70.0,
                    "lab_performance": 70.0,
                    "study_hours": 2.0,
                    "concept_mastery": score_percentage * 0.8,
                }

                save_les_snapshot(
                    db=db,
                    student_id=sub.student_id,
                    post_score=score_percentage,
                    student_data=student_data,
                    subject_id=assignment.subject_id,
                    submission_id=submission_id,
                    snapshot_type="auto",
                    LESSnapshot=LESSnapshot,
                )
        except Exception as e:
            print(f"⚠ Warning: Could not save LES snapshot: {e}")
            # Don't fail the grade request if LES fails
    # ────────────────────────────────────────────────────────────

    db.refresh(sub)
    return sub


# ============= FILE UPLOAD ENDPOINT =============


@app.post("/api/upload-image")
async def upload_submission_image(
    file: UploadFile = FastAPIFile(...),
    current_user: dict = Depends(get_current_user),
):
    ext = file.filename.split(".")[-1] if file.filename else "png"
    filename = f"{current_user['id']}/{uuid_mod.uuid4()}.{ext}"
    user_dir = os.path.join(UPLOADS_DIR, current_user["id"])
    os.makedirs(user_dir, exist_ok=True)
    filepath = os.path.join(UPLOADS_DIR, filename)
    contents = await file.read()
    with open(filepath, "wb") as f:
        f.write(contents)
    return {"path": filename, "url": f"/uploads/{filename}"}


@app.post("/api/upload-submission-pdf")
async def upload_submission_pdf(
    file: UploadFile = FastAPIFile(...),
    current_user: dict = Depends(get_current_user),
):
    """Upload a student answer PDF and extract text from it"""
    ext = file.filename.split(".")[-1] if file.filename else "pdf"
    filename = f"submissions/{current_user['id']}/{uuid_mod.uuid4()}.{ext}"
    sub_dir = os.path.join(UPLOADS_DIR, "submissions", current_user["id"])
    os.makedirs(sub_dir, exist_ok=True)
    filepath = os.path.join(UPLOADS_DIR, filename)
    contents = await file.read()
    with open(filepath, "wb") as f:
        f.write(contents)

    # Extract text from PDF
    extracted = ""
    try:
        # pyrefly: ignore [missing-import]
        import fitz
        doc = fitz.open(filepath)
        for page in doc:
            extracted += page.get_text() + "\n"
        doc.close()
    except Exception:
        try:
            # pyrefly: ignore [missing-import]
            import pdfplumber
            pdf = pdfplumber.open(filepath)
            for page in pdf.pages:
                text = page.extract_text()
                if text:
                    extracted += text + "\n"
            pdf.close()
        except Exception:
            pass

    return {
        "path": filename,
        "url": f"/uploads/{filename}",
        "extracted_text": extracted.strip(),
    }


# ============= AUTHORIZED FILE DOWNLOADS =============
# The static app.mount("/uploads", StaticFiles(...)) was removed — files on
# disk are never served directly.  Every download goes through this
# authenticated endpoint instead.


_UPLOAD_KINDS = {"submission", "solution", "material"}


def _resolve_upload_path(rel_path: Optional[str]) -> Optional[str]:
    """Resolve a stored DB ``file_path`` value inside UPLOADS_DIR.

    Existing values keep working (``submissions/<uuid>.pdf``,
    ``submissions/<user>/<uuid>.ext``, ``solutions/<uuid>.pdf``,
    ``<user>/<uuid>.png``, ``material_<hex>.pdf``); anything that resolves
    outside the uploads directory is rejected (path-traversal guard).
    """
    if not rel_path:
        return None
    base = os.path.realpath(UPLOADS_DIR)
    full = os.path.realpath(os.path.join(base, str(rel_path)))
    if full != base and not full.startswith(base + os.sep):
        return None
    if not os.path.isfile(full):
        return None
    return full


def _is_classroom_affiliate(db: Session, current_user: dict) -> bool:
    """Admins, teachers who own a classroom, and students who joined one."""
    if is_admin(current_user):
        return True
    uid = str(current_user["id"])
    if db.query(database_classroom.Classroom.id).filter(
            database_classroom.Classroom.teacher_id == uid).first():
        return True
    return (
        db.query(database_classroom.ClassroomMember.id)
        .filter(database_classroom.ClassroomMember.student_id == uid)
        .first() is not None
    )


@app.get("/api/files/{kind}/{file_id}")
def download_file(
    kind: str,
    file_id: str,
    field: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Serve an uploaded file after authorizing the caller.

    Authorization per kind:
      * ``submissions`` — a student only their own submission; faculty only
        submissions of assignments they own (admin sees all);
      * ``solutions``   — faculty only, scoped to their own assignments;
      * ``materials``   — classroom affiliates only (owning teacher, member,
        admin).

    ``file_id`` is the DB row id for submissions/solutions and the stored
    filename for materials; the stored ``file_path`` value in the DB is used
    verbatim, so existing rows keep working.
    """
    kind_key = kind.strip().lower().rstrip("s")
    if kind_key not in _UPLOAD_KINDS:
        raise HTTPException(status_code=404, detail="Unknown file kind")

    rel_path: Optional[str] = None

    if kind_key == "submission":
        sub = db.query(DBSubmission).filter(DBSubmission.id == file_id).first()
        if not sub:
            raise HTTPException(status_code=404, detail="File not found")
        # student = own submission only; teacher = own assignments only
        assert_can_view_submission(db, current_user, sub)
        if field == "image":
            rel_path = sub.image_path
        elif field == "pdf":
            rel_path = sub.pdf_path
        else:
            rel_path = sub.pdf_path or sub.image_path
    elif kind_key == "solution":
        # Model solutions are teacher-only material.
        require_faculty(current_user)
        sol = db.query(DBModelSolution).filter(
            DBModelSolution.id == file_id).first()
        if not sol:
            raise HTTPException(status_code=404, detail="File not found")
        assignment = db.query(DBAssignment).filter(
            DBAssignment.id == sol.assignment_id).first()
        if not assignment:
            raise HTTPException(status_code=404, detail="File not found")
        assert_can_manage_assignment(db, current_user, assignment)
        rel_path = sol.file_path
    else:  # material — classroom members only
        if not _is_classroom_affiliate(db, current_user):
            raise HTTPException(
                status_code=403,
                detail="Only classroom members can access course materials",
            )
        rel_path = file_id

    full_path = _resolve_upload_path(rel_path)
    if not full_path:
        raise HTTPException(status_code=404, detail="File not found")
    media_type = mimetypes.guess_type(full_path)[0] or "application/octet-stream"
    return FileResponse(full_path, media_type=media_type)


# ============= CO-PO MAPPING ENDPOINTS (Active) =============


@app.get("/api/co-po-mappings", response_model=list[schemas.COPOMappingActiveResponse])
def list_co_po_mappings(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List all CO-PO correlation mappings (faculty/admin)."""
    require_faculty(current_user)
    return db.query(COPOMappingActive).all()


@app.post("/api/co-po-mappings", response_model=schemas.COPOMappingActiveResponse, status_code=status.HTTP_201_CREATED)
def create_co_po_mapping(
    payload: schemas.COPOMappingActiveCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create or update a CO-PO mapping with correlation level 1/2/3"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can manage CO-PO mappings")
    if payload.correlation_level not in (1, 2, 3):
        raise HTTPException(
            status_code=400, detail="Correlation level must be 1, 2, or 3")

    # Upsert logic: update if already exists
    existing = db.query(COPOMappingActive).filter(
        COPOMappingActive.course_outcome_id == payload.course_outcome_id,
        COPOMappingActive.program_outcome_id == payload.program_outcome_id,
    ).first()
    if existing:
        existing.correlation_level = payload.correlation_level
        db.commit()
        db.refresh(existing)
        return existing

    mapping = COPOMappingActive(
        course_outcome_id=payload.course_outcome_id,
        program_outcome_id=payload.program_outcome_id,
        correlation_level=payload.correlation_level,
        created_by=current_user["id"],
    )
    db.add(mapping)
    db.commit()
    db.refresh(mapping)
    return mapping


@app.delete("/api/co-po-mappings/{mapping_id}")
def delete_co_po_mapping(
    mapping_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Remove a CO-PO mapping"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can manage CO-PO mappings")
    mapping = db.query(COPOMappingActive).filter(
        COPOMappingActive.id == mapping_id).first()
    if not mapping:
        raise HTTPException(status_code=404, detail="Mapping not found")
    db.delete(mapping)
    db.commit()
    return {"message": "Mapping deleted"}


# ============= REPORT / EXPORT ENDPOINTS =============


def _assert_can_manage_attendance_session(db: Session, current_user: dict, session) -> None:
    """Only the session creator, the owning class teacher or an admin may edit."""
    if is_admin(current_user):
        return
    if str(getattr(session, "created_by", "")) == str(current_user.get("id")):
        return
    classroom_id = getattr(session, "classroom_id", None)
    if classroom_id:
        from database_classroom import Classroom as _Classroom
        classroom = db.query(_Classroom).filter(_Classroom.id == classroom_id).first()
        if classroom is not None and authz.can_manage_classroom(db, current_user, classroom):
            return
    raise HTTPException(
        status_code=403,
        detail="Only the session owner or an administrator may perform this action",
    )


def _assert_attendance_scope(db: Session, current_user: dict, student_id: str) -> None:
    """Enforce student scope for attendance writes.

    Legacy/localStorage student ids are not present in the users table; those
    are allowed so existing classroom workflows keep working.  Any real user
    record is subject to full ownership/faculty-scope checks.
    """
    from database import User

    if db.query(User.id).filter(User.id == student_id).first() is None:
        return
    assert_can_access_student(db, current_user, student_id)


def _attendance_summary(student_id: str, db: Session) -> dict:
    records = db.query(AttendanceRecord).filter(AttendanceRecord.student_id == student_id).all()
    present = sum(record.status == "present" for record in records)
    late = sum(record.status == "late" for record in records)
    absent = sum(record.status == "absent" for record in records)
    total = len(records)
    percentage = round(((present + late * 0.5) / total) * 100, 2) if total else 0.0
    return {
        "student_id": student_id,
        "total_sessions": total,
        "present": present,
        "absent": absent,
        "late": late,
        "attendance_percentage": percentage,
    }


def _upsert_attendance_record(session_id: str, payload: schemas.AttendanceRecordCreate, db: Session):
    record = db.query(AttendanceRecord).filter(
        AttendanceRecord.session_id == session_id,
        AttendanceRecord.student_id == payload.student_id,
    ).first()
    if record:
        record.status = payload.status
        record.note = payload.note
    else:
        record = AttendanceRecord(session_id=session_id, **payload.model_dump())
        db.add(record)
    return record


def _refresh_student_attendance(student_id: str, db: Session):
    summary = _attendance_summary(student_id, db)
    performance = db.query(StudentPerformance).filter(StudentPerformance.student_id == student_id).first()
    if performance:
        performance.attendance = round(summary["attendance_percentage"])


@app.post("/api/attendance/sessions", status_code=201)
def create_attendance_session(
    payload: schemas.AttendanceSessionCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_faculty(current_user)
    if payload.classroom_id and not is_admin(current_user):
        from database_classroom import Classroom as _Classroom
        classroom = db.query(_Classroom).filter(
            _Classroom.id == payload.classroom_id).first()
        if classroom is not None:
            assert_can_manage_classroom(db, current_user, classroom)
    session = AttendanceSession(**payload.model_dump(), created_by=current_user["id"])
    db.add(session)
    db.commit()
    db.refresh(session)
    return {"id": session.id, **payload.model_dump(), "created_by": session.created_by}


@app.post("/api/attendance/sessions/{session_id}/records", response_model=schemas.AttendanceRecordResponse)
def record_attendance(
    session_id: str,
    payload: schemas.AttendanceRecordCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_faculty(current_user)
    session = db.query(AttendanceSession).filter(AttendanceSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Attendance session not found")
    _assert_can_manage_attendance_session(db, current_user, session)
    _assert_attendance_scope(db, current_user, payload.student_id)
    record = _upsert_attendance_record(session_id, payload, db)
    db.commit()
    db.refresh(record)
    _refresh_student_attendance(payload.student_id, db)
    db.commit()
    return record


@app.post("/api/attendance/sessions/{session_id}/records/bulk")
def record_attendance_bulk(
    session_id: str,
    payload: schemas.AttendanceBulkRecordCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_faculty(current_user)
    session = db.query(AttendanceSession).filter(AttendanceSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Attendance session not found")
    _assert_can_manage_attendance_session(db, current_user, session)
    for record in payload.records:
        _assert_attendance_scope(db, current_user, record.student_id)
    records = [_upsert_attendance_record(session_id, record, db) for record in payload.records]
    db.commit()
    for record in records:
        db.refresh(record)
        _refresh_student_attendance(record.student_id, db)
    db.commit()
    return {"session_id": session_id, "updated": len(records), "records": records}


@app.get("/api/attendance/sessions/{session_id}/summary", response_model=schemas.AttendanceSessionSummaryResponse)
def get_attendance_session_summary(
    session_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_faculty(current_user)
    session = db.query(AttendanceSession).filter(AttendanceSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Attendance session not found")
    _assert_can_manage_attendance_session(db, current_user, session)
    records = db.query(AttendanceRecord).filter(AttendanceRecord.session_id == session_id).all()
    present = sum(record.status == "present" for record in records)
    late = sum(record.status == "late" for record in records)
    absent = sum(record.status == "absent" for record in records)
    total = len(records)
    return {"session_id": session.id, "title": session.title, "session_date": session.session_date,
            "total_records": total, "present": present, "absent": absent, "late": late,
            "attendance_percentage": round(((present + late * 0.5) / total) * 100, 2) if total else 0.0}


@app.get("/api/attendance/classrooms/{classroom_id}/summary", response_model=schemas.AttendanceClassroomSummaryResponse)
def get_attendance_classroom_summary(
    classroom_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_faculty(current_user)
    if not is_admin(current_user):
        from database_classroom import Classroom as _Classroom
        classroom = db.query(_Classroom).filter(_Classroom.id == classroom_id).first()
        if classroom is None or not authz.can_manage_classroom(db, current_user, classroom):
            raise HTTPException(
                status_code=403,
                detail="Only the class owner or an administrator may view this summary",
            )
    sessions = db.query(AttendanceSession).filter(AttendanceSession.classroom_id == classroom_id).all()
    records = db.query(AttendanceRecord).filter(AttendanceRecord.session_id.in_([session.id for session in sessions])).all() if sessions else []
    present = sum(record.status == "present" for record in records)
    late = sum(record.status == "late" for record in records)
    absent = sum(record.status == "absent" for record in records)
    total = len(records)
    return {"classroom_id": classroom_id, "total_sessions": len(sessions), "total_records": total,
            "present": present, "absent": absent, "late": late,
            "attendance_percentage": round(((present + late * 0.5) / total) * 100, 2) if total else 0.0}


@app.get("/api/engagement/summary", response_model=schemas.EngagementSummaryResponse)
def get_engagement_summary(
    student_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    target_id = student_id or current_user["id"]
    assert_can_access_student(db, current_user, target_id)
    submissions = db.query(DBSubmission).filter(DBSubmission.student_id == target_id).all()
    graded = [submission for submission in submissions if submission.marks is not None]
    average_score = round(sum(submission.marks for submission in graded) / len(graded), 2) if graded else None
    attendance = _attendance_summary(target_id, db)
    return {"student_id": target_id, "submissions": len(submissions), "graded_submissions": len(graded),
            "average_score": average_score, "attendance_percentage": attendance["attendance_percentage"],
            "chatbot_activity": None, "chatbot_activity_status": "unavailable: chatbot conversations are not persisted"}


@app.get("/api/attendance/summary/{student_id}", response_model=schemas.AttendanceSummaryResponse)
def get_attendance_summary(
    student_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    assert_can_access_student(db, current_user, student_id)
    return _attendance_summary(student_id, db)


@app.get("/api/reports/co-attainment")
def report_co_attainment(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """CO attainment report — average LO scores for each CO across students."""
    require_faculty(current_user)
    from collections import defaultdict
    students = db.query(User).filter(User.role == "student").all()
    allowed_students = scoped_student_ids(db, current_user)
    if allowed_students is not None:
        students = [s for s in students if str(s.id) in allowed_students]
    cos = db.query(CourseOutcome).all()
    los = db.query(LearningOutcome).all()

    co_lo_map = defaultdict(list)
    for lo in los:
        if lo.course_outcome_id:
            co_lo_map[lo.course_outcome_id].append(lo.id)

    # For each student, compute LO scores from graded submissions
    all_lo_scores = defaultdict(list)

    for student in students:
        subs = db.query(DBSubmission).filter(
            DBSubmission.student_id == student.id,
            DBSubmission.marks.isnot(None)
        ).all()
        if not subs:
            continue
        assignment_ids = list(set(s.assignment_id for s in subs))
        mappings = db.query(AssignmentLOMapping).filter(
            AssignmentLOMapping.assignment_id.in_(assignment_ids)
        ).all()

        assignment_marks = defaultdict(list)
        for s in subs:
            assignment_marks[s.assignment_id].append(s.marks)
        assignment_avg = {aid: sum(ms) / len(ms)
                          for aid, ms in assignment_marks.items()}

        lo_marks = defaultdict(list)
        for m in mappings:
            if m.assignment_id in assignment_avg:
                lo_marks[m.learning_outcome_id].append(
                    assignment_avg[m.assignment_id])

        for lo_id, marks in lo_marks.items():
            all_lo_scores[lo_id].append(sum(marks) / len(marks))

    # Aggregate into CO scores
    result = []
    for co in cos:
        lo_ids = co_lo_map.get(co.id, [])
        co_scores_list = []
        for lo_id in lo_ids:
            if lo_id in all_lo_scores:
                co_scores_list.extend(all_lo_scores[lo_id])
        avg_score = round(sum(co_scores_list) /
                          len(co_scores_list), 2) if co_scores_list else 0
        result.append({
            "co_id": co.id,
            "co_code": co.code,
            "co_description": co.description,
            "avg_score": avg_score,
            "student_count": len(students),
            "lo_count": len(lo_ids),
        })
    return result


@app.get("/api/reports/po-attainment")
def report_po_attainment(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """PO attainment report — average CO scores for each PO, optionally weighted by CO-PO correlation."""
    require_faculty(current_user)
    from collections import defaultdict
    # Get CO attainment first (reuse logic)
    co_report = report_co_attainment(current_user=current_user, db=db)
    co_score_map = {r["co_id"]: r["avg_score"] for r in co_report}

    cos = db.query(CourseOutcome).all()
    pos = db.query(ProgramOutcome).all()

    # Get CO-PO mappings for weighted calculation
    co_po_maps = db.query(COPOMappingActive).all()
    # Build PO -> [(co_score, weight)]
    po_weighted = defaultdict(list)
    mapped_co_ids = set()
    for m in co_po_maps:
        co_score = co_score_map.get(m.course_outcome_id, 0)
        po_weighted[m.program_outcome_id].append(
            (co_score, m.correlation_level))
        mapped_co_ids.add(m.course_outcome_id)

    # Also include COs linked by FK but not in mapping table
    for co in cos:
        if co.program_outcome_id and co.id not in mapped_co_ids:
            co_score = co_score_map.get(co.id, 0)
            po_weighted[co.program_outcome_id].append(
                (co_score, 2))  # default medium

    result = []
    for po in pos:
        items = po_weighted.get(po.id, [])
        if items:
            total_weight = sum(w for _, w in items)
            weighted_avg = round(
                sum(s * w for s, w in items) / total_weight, 2) if total_weight else 0
        else:
            weighted_avg = 0
        result.append({
            "po_id": po.id,
            "po_code": po.code,
            "po_description": po.description,
            "weighted_avg_score": weighted_avg,
            "co_count": len(items),
        })
    return result


@app.get("/api/reports/student-performance-csv")
def export_student_performance_csv(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Export student performance data as CSV (scoped to the caller's students)."""
    require_faculty(current_user)

    # pyrefly: ignore [missing-import]
    from fastapi.responses import StreamingResponse
    import csv
    import io

    students = db.query(User).filter(User.role == "student").all()
    allowed_students = scoped_student_ids(db, current_user)
    if allowed_students is not None:
        students = [s for s in students if str(s.id) in allowed_students]
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Student Name", "Email", "Marks", "Attendance", "Internals",
                    "Lab", "Assignment Scores", "Study Hours", "Concept Mastery", "Remarks"])

    for s in students:
        perf = db.query(StudentPerformance).filter(
            StudentPerformance.student_id == s.id).first()
        if perf:
            writer.writerow([s.name, s.email, perf.student_marks, perf.attendance, perf.internal_assessments,
                             perf.lab_performance, perf.assignment_scores, perf.study_hours, perf.concept_mastery, perf.teacher_remarks])
        else:
            writer.writerow([s.name, s.email, "", "", "", "", "", "", "", ""])

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": "attachment; filename=student_performance_report.csv"}
    )


@app.get("/api/reports/co-attainment-csv")
def export_co_attainment_csv(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Export CO attainment as CSV."""
    require_faculty(current_user)

    # pyrefly: ignore [missing-import]
    from fastapi.responses import StreamingResponse
    import csv
    import io

    co_report = report_co_attainment(current_user=current_user, db=db)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["CO Code", "Description",
                    "Avg Score", "Students", "LO Count"])
    for r in co_report:
        writer.writerow([r["co_code"], r["co_description"],
                        r["avg_score"], r["student_count"], r["lo_count"]])
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": "attachment; filename=co_attainment_report.csv"}
    )


@app.get("/api/reports/po-attainment-csv")
def export_po_attainment_csv(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Export PO attainment as CSV."""
    require_faculty(current_user)

    # pyrefly: ignore [missing-import]
    from fastapi.responses import StreamingResponse
    import csv
    import io

    po_report = report_po_attainment(current_user=current_user, db=db)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["PO Code", "Description",
                    "Weighted Avg Score", "CO Count"])
    for r in po_report:
        writer.writerow([r["po_code"], r["po_description"],
                        r["weighted_avg_score"], r["co_count"]])
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": "attachment; filename=po_attainment_report.csv"}
    )


@app.get("/api/reports/accreditation-package")
def export_accreditation_package(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Download a reproducible accreditation evidence package."""
    require_faculty(current_user)

    import csv
    import io
    import json
    import zipfile
    from datetime import datetime, timezone
    # pyrefly: ignore [missing-import]
    from fastapi.responses import StreamingResponse

    co_report = report_co_attainment(current_user=current_user, db=db)
    po_report = report_po_attainment(current_user=current_user, db=db)
    students = db.query(User).filter(User.role == "student").all()
    allowed_students = scoped_student_ids(db, current_user)
    if allowed_students is not None:
        students = [s for s in students if str(s.id) in allowed_students]

    def csv_text(headers, rows):
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerows(rows)
        return output.getvalue()

    student_rows = []
    for student in students:
        performance = db.query(StudentPerformance).filter(StudentPerformance.student_id == student.id).first()
        summary = _attendance_summary(student.id, db)
        student_rows.append([
            student.id, student.name, student.email,
            performance.student_marks if performance else "",
            performance.attendance if performance else summary["attendance_percentage"],
            summary["total_sessions"], summary["present"], summary["absent"], summary["late"],
        ])

    generated_at = datetime.now(timezone.utc).isoformat()
    manifest = {
        "package": "Smart Learn accreditation evidence",
        "generated_at": generated_at,
        "generated_by": current_user.get("id"),
        "sources": ["co_attainment_report", "po_attainment_report", "student_performance_and_attendance"],
        "files": ["manifest.json", "co_attainment.csv", "po_attainment.csv", "student_evidence.csv"],
    }
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("manifest.json", json.dumps(manifest, indent=2))
        bundle.writestr("co_attainment.csv", csv_text(
            ["CO Code", "Description", "Avg Score", "Students", "LO Count"],
            [[r["co_code"], r["co_description"], r["avg_score"], r["student_count"], r["lo_count"]] for r in co_report],
        ))
        bundle.writestr("po_attainment.csv", csv_text(
            ["PO Code", "Description", "Weighted Avg Score", "CO Count"],
            [[r["po_code"], r["po_description"], r["weighted_avg_score"], r["co_count"]] for r in po_report],
        ))
        bundle.writestr("student_evidence.csv", csv_text(
            ["Student ID", "Name", "Email", "Marks", "Attendance %", "Sessions", "Present", "Absent", "Late"],
            student_rows,
        ))
    archive.seek(0)
    return StreamingResponse(
        archive,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=accreditation_evidence_package.zip"},
    )


@app.get("/api/reports/accreditation-html")
def export_accreditation_html(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Download a print-friendly accreditation report assembled from current report data."""
    require_faculty(current_user)
    # pyrefly: ignore [missing-import]
    from fastapi.responses import HTMLResponse
    from html import escape

    co_report = report_co_attainment(current_user=current_user, db=db)
    po_report = report_po_attainment(current_user=current_user, db=db)
    students = db.query(User).filter(User.role == "student").all()
    allowed_students = scoped_student_ids(db, current_user)
    if allowed_students is not None:
        students = [s for s in students if str(s.id) in allowed_students]
    generated_at = datetime.now(timezone.utc).isoformat()
    co_rows = "".join(f"<tr><td>{escape(str(row['co_code']))}</td><td>{escape(str(row['co_description']))}</td><td>{row['avg_score']:.2f}</td><td>{row['student_count']}</td></tr>" for row in co_report)
    po_rows = "".join(f"<tr><td>{escape(str(row['po_code']))}</td><td>{escape(str(row['po_description']))}</td><td>{row['weighted_avg_score']:.2f}</td><td>{row['co_count']}</td></tr>" for row in po_report)
    student_rows = []
    for student in students:
        performance = db.query(StudentPerformance).filter(StudentPerformance.student_id == student.id).first()
        attendance = _attendance_summary(student.id, db)
        student_rows.append(f"<tr><td>{escape(student.name)}</td><td>{escape(student.email)}</td><td>{performance.student_marks if performance else 'N/A'}</td><td>{attendance['attendance_percentage']:.2f}%</td><td>{attendance['total_sessions']}</td></tr>")
    html = f"""<!doctype html><html><head><meta charset='utf-8'><title>Smart Learn Accreditation Report</title>
<style>body{{font-family:Arial,sans-serif;color:#172033;max-width:1000px;margin:0 auto;padding:32px}}h1{{margin-bottom:4px}}h2{{border-bottom:2px solid #334155;padding-bottom:6px;margin-top:32px}}.meta{{color:#475569;margin-bottom:24px}}table{{border-collapse:collapse;width:100%;margin:12px 0 24px}}th,td{{border:1px solid #cbd5e1;padding:8px;text-align:left}}th{{background:#e2e8f0}}@media print{{body{{padding:0}}.no-print{{display:none}}h2{{break-after:avoid}}table{{font-size:10pt}}}}</style></head><body>
<p class='no-print'>Use your browser's Print command to save this report as PDF.</p><h1>Smart Learn Accreditation Report</h1>
<p class='meta'>Generated at {escape(generated_at)} UTC<br>Generated by {escape(str(current_user.get('email') or current_user.get('id')))}<br>Sources: current CO attainment, PO attainment, student performance, and attendance records.</p>
<h2>Course Outcome Attainment</h2><table><thead><tr><th>CO</th><th>Description</th><th>Average score</th><th>Students</th></tr></thead><tbody>{co_rows or '<tr><td colspan="4">No CO data available.</td></tr>'}</tbody></table>
<h2>Program Outcome Attainment</h2><table><thead><tr><th>PO</th><th>Description</th><th>Weighted average</th><th>CO count</th></tr></thead><tbody>{po_rows or '<tr><td colspan="4">No PO data available.</td></tr>'}</tbody></table>
<h2>Student Evidence</h2><table><thead><tr><th>Student</th><th>Email</th><th>Marks</th><th>Attendance</th><th>Sessions</th></tr></thead><tbody>{''.join(student_rows) or '<tr><td colspan="5">No students available.</td></tr>'}</tbody></table>
</body></html>"""
    return HTMLResponse(content=html, headers={"Content-Disposition": "attachment; filename=accreditation_report.html"})


# ============= STUDENT SCORES ENDPOINT =============


@app.get("/api/student-scores/{student_id}")
def get_student_scores(
    student_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Compute PO/CO/LO attainment scores for a student based on graded submissions."""
    assert_can_access_student(db, current_user, student_id)
    # Get all submissions with marks for the student
    subs = (
        db.query(DBSubmission)
        .filter(DBSubmission.student_id == student_id, DBSubmission.marks.isnot(None))
        .all()
    )

    if not subs:
        return []

    # Get assignment IDs
    assignment_ids = list(set(s.assignment_id for s in subs))

    # Get LO mappings for these assignments
    mappings = (
        db.query(AssignmentLOMapping)
        .filter(AssignmentLOMapping.assignment_id.in_(assignment_ids))
        .all()
    )

    if not mappings:
        return []

    # Build assignment -> marks map (average if multiple subs per assignment)
    from collections import defaultdict
    assignment_marks = defaultdict(list)
    for s in subs:
        assignment_marks[s.assignment_id].append(s.marks)
    assignment_avg = {aid: sum(ms) / len(ms)
                      for aid, ms in assignment_marks.items()}

    # Build LO -> marks using mappings
    lo_marks = defaultdict(list)
    for m in mappings:
        if m.assignment_id in assignment_avg:
            lo_marks[m.learning_outcome_id].append(
                assignment_avg[m.assignment_id])

    lo_ids = list(lo_marks.keys())
    if not lo_ids:
        return []

    # Get LOs with their COs
    los = db.query(LearningOutcome).filter(
        LearningOutcome.id.in_(lo_ids)).all()
    co_ids = list(
        set(lo.course_outcome_id for lo in los if lo.course_outcome_id))
    cos = db.query(CourseOutcome).filter(
        CourseOutcome.id.in_(co_ids)).all() if co_ids else []
    po_ids = list(
        set(co.program_outcome_id for co in cos if co.program_outcome_id))
    pos = db.query(ProgramOutcome).filter(
        ProgramOutcome.id.in_(po_ids)).all() if po_ids else []

    co_map = {co.id: co for co in cos}
    po_map = {po.id: po for po in pos}

    # Compute LO scores
    lo_scores = {}
    for lo in los:
        marks = lo_marks.get(lo.id, [])
        lo_scores[lo.id] = {
            "lo_id": lo.id, "lo_code": lo.code,
            "lo_score": sum(marks) / len(marks) if marks else 0,
            "co_id": lo.course_outcome_id,
        }

    # Compute CO scores (avg of their LOs)
    co_scores = defaultdict(list)
    for ls in lo_scores.values():
        if ls["co_id"]:
            co_scores[ls["co_id"]].append(ls["lo_score"])

    # Compute PO scores (avg of their COs)
    po_scores_map = defaultdict(list)
    for co_id, scores_list in co_scores.items():
        co = co_map.get(co_id)
        if co and co.program_outcome_id:
            po_scores_map[co.program_outcome_id].append(
                sum(scores_list) / len(scores_list) if scores_list else 0
            )

    # Build result rows
    result = []
    for lo in los:
        co = co_map.get(lo.course_outcome_id) if lo.course_outcome_id else None
        po = po_map.get(
            co.program_outcome_id) if co and co.program_outcome_id else None
        co_id = co.id if co else ""
        co_code = co.code if co else ""
        co_score_vals = co_scores.get(co_id, [])
        co_score = sum(co_score_vals) / \
            len(co_score_vals) if co_score_vals else 0
        po_id = po.id if po else ""
        po_code = po.code if po else ""
        po_score_vals = po_scores_map.get(po_id, [])
        po_score = sum(po_score_vals) / \
            len(po_score_vals) if po_score_vals else 0

        result.append({
            "po_id": po_id, "po_code": po_code, "po_score": round(po_score, 1),
            "co_id": co_id, "co_code": co_code, "co_score": round(co_score, 1),
            "lo_id": lo.id, "lo_code": lo.code, "lo_score": round(lo_scores[lo.id]["lo_score"], 1),
        })

    return result


@app.get("/analytics/health")
def analytics_health():
    """Check analytics service health"""
    return {
        "status": "healthy",
        "ml_pipeline_trained": False,  # Temporarily disabled due to NumPy issues
        "layers": {
            "data_preprocessing": "active",
            "predictive_analytics": "active",
            "generative_ai": "active",
        },
    }


@app.get("/health")
def health_check():
    """Health check endpoint"""
    return {"status": "healthy", "service": "Academic Automation API"}


# ── Register LES Engine & Statistical Validation Endpoints ──
# ─── Add analytics students endpoint ──────────────────────────────

@app.get("/api/analytics/students")
def get_analytics_students(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get students with LES data for the analytics dashboard (scoped faculty)."""
    require_faculty(current_user)

    try:
        students = db.query(User).filter(User.role == "student").all()
        allowed_students = scoped_student_ids(db, current_user)
        if allowed_students is not None:
            students = [s for s in students if str(s.id) in allowed_students]
        result = []

        for student in students:
            # Get latest LES snapshot for this student
            if LES_AVAILABLE:
                from database import LESSnapshot
                latest_les = (
                    db.query(LESSnapshot)
                    .filter(LESSnapshot.student_id == student.id)
                    .order_by(LESSnapshot.created_at.desc())
                    .first()
                )
            else:
                latest_les = None

            result.append({
                "id": student.id,
                "email": student.email,
                "name": student.name,
                "latest_les": round(latest_les.les, 2) if latest_les else None,
                "risk_level": latest_les.risk_level if latest_les else None,
                "updated_at": latest_les.created_at.isoformat() if latest_les else None,
            })

        return {"students": result, "count": len(result)}
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error fetching students: {str(e)}")


# ============= ANNOUNCEMENTS ENDPOINTS =============

@app.get("/api/announcements/", response_model=schemas.AnnouncementsListResponse)
def get_announcements(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
    skip: int = 0,
    limit: int = 50,
):
    """Get all announcements (pinned first, then by date) with pagination to prevent N+1 queries"""
    try:
        # Validate pagination params
        skip = max(0, skip)
        limit = min(100, max(1, limit))

        # Use joinedload to avoid N+1 queries on teacher/subject relationships
        # pyrefly: ignore [missing-import]
        from sqlalchemy.orm import joinedload
        announcements = db.query(Announcement)\
            .options(
                joinedload(Announcement.teacher),
                joinedload(Announcement.subject)
        )\
            .order_by(
                Announcement.pinned.desc(),
                Announcement.created_at.desc()
        )\
            .offset(skip)\
            .limit(limit)\
            .all()

        result = []
        for ann in announcements:
            result.append({
                "id": ann.id,
                "teacher_id": ann.teacher_id,
                "teacher_name": ann.teacher.name if ann.teacher else "Unknown",
                "subject_id": ann.subject_id,
                "subject_name": ann.subject.name if ann.subject else None,
                "title": ann.title,
                "message": ann.message,
                "pinned": ann.pinned,
                "created_at": ann.created_at.isoformat(),
                "updated_at": ann.updated_at.isoformat() if ann.updated_at else None,
            })

        return {"announcements": result}
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Failed to fetch announcements: {str(e)}")


@app.post("/api/announcements/", response_model=schemas.AnnouncementResponse)
def create_announcement(
    ann_data: schemas.AnnouncementCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a new announcement (teachers only)"""
    if current_user.get("role") != "teacher":
        raise HTTPException(
            status_code=403, detail="Only teachers can create announcements")

    try:
        new_ann = Announcement(
            teacher_id=current_user["id"],
            subject_id=ann_data.subject_id,
            title=ann_data.title or "",
            message=ann_data.message,
            pinned=ann_data.pinned or False,
        )
        db.add(new_ann)
        db.commit()
        db.refresh(new_ann)

        return {
            "id": new_ann.id,
            "teacher_id": new_ann.teacher_id,
            "teacher_name": new_ann.teacher.name if new_ann.teacher else "Unknown",
            "subject_id": new_ann.subject_id,
            "subject_name": new_ann.subject.name if new_ann.subject else None,
            "title": new_ann.title,
            "message": new_ann.message,
            "pinned": new_ann.pinned,
            "created_at": new_ann.created_at.isoformat(),
            "updated_at": new_ann.updated_at.isoformat() if new_ann.updated_at else None,
        }
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500, detail=f"Failed to create announcement: {str(e)}")


@app.put("/api/announcements/{ann_id}", response_model=schemas.AnnouncementResponse)
def update_announcement(
    ann_id: str,
    ann_data: schemas.AnnouncementUpdate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update an announcement (owner only)"""
    try:
        ann = db.query(Announcement).filter(
            Announcement.id == ann_id).first()
        if not ann:
            raise HTTPException(
                status_code=404, detail="Announcement not found")

        if ann.teacher_id != current_user["id"] and current_user.get("role") != "admin":
            raise HTTPException(
                status_code=403, detail="Can only edit own announcements")

        if ann_data.title is not None:
            ann.title = ann_data.title
        if ann_data.message is not None:
            ann.message = ann_data.message
        if ann_data.pinned is not None:
            ann.pinned = ann_data.pinned

        db.commit()
        db.refresh(ann)

        return {
            "id": ann.id,
            "teacher_id": ann.teacher_id,
            "teacher_name": ann.teacher.name if ann.teacher else "Unknown",
            "subject_id": ann.subject_id,
            "subject_name": ann.subject.name if ann.subject else None,
            "title": ann.title,
            "message": ann.message,
            "pinned": ann.pinned,
            "created_at": ann.created_at.isoformat(),
            "updated_at": ann.updated_at.isoformat() if ann.updated_at else None,
        }
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500, detail=f"Failed to update announcement: {str(e)}")


@app.delete("/api/announcements/{ann_id}")
def delete_announcement(
    ann_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete an announcement (owner only) - transaction-safe with row-level locking"""
    try:
        # Lock row during transaction to prevent race condition
        ann = db.query(Announcement).filter(
            Announcement.id == ann_id).with_for_update().first()
        if not ann:
            raise HTTPException(
                status_code=404, detail="Announcement not found")

        if ann.teacher_id != current_user["id"] and current_user.get("role") != "admin":
            raise HTTPException(
                status_code=403, detail="Can only delete own announcements")

        db.delete(ann)
        db.commit()

        return {"message": "Announcement deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500, detail=f"Failed to delete announcement: {str(e)}")


# ─────────────────────────────────────────────────────────────


if LES_AVAILABLE:
    try:
        create_les_snapshot_endpoint(app, get_db, get_current_user)
        get_les_history_endpoint(app, get_db, get_current_user)
        log_intervention_endpoint(app, get_db, get_current_user)
        retrain_endpoint(app, get_db, get_current_user)
        statistical_validation_endpoint(app, get_db, get_current_user)
        model_status_endpoint(app, get_db, get_current_user)
        # NOTE: GET /api/analytics/students is defined directly in main.py
        # (registered first, so it is the served route); the duplicate
        # new_endpoints.get_analytics_students_endpoint was removed.
        print("OK: LES Engine endpoints registered successfully")
    except Exception as e:
        print(f"WARNING: Could not register LES Engine endpoints: {e}")
# ─────────────────────────────────────────────────────────────



# NOTE: a duplicate `GET /api/student/assignments` used to be defined here.
# FastAPI serves the FIRST registration (the richer handler near the STUDENT
# ASSIGNMENTS ENDPOINTS section), so the unreachable duplicate was removed —
# guarded by test_sprint1_remainder.py::test_no_duplicate_routes.


# ─── GET /api/teacher/classrooms ──────────────────────────────────────────────
# Used by AssignmentCreator dropdown.
# Classrooms are stored in localStorage on the frontend so we return a
# denormalised list by reading teacher's assignments' classroom_ids.
# For a true DB-backed list, wire up the Classroom_routes.py router.

@app.get("/api/teacher/classrooms")
def get_teacher_classrooms_simple(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Return distinct classrooms that the teacher has already sent assignments to.
    The AssignmentCreator also reads from localStorage classrooms directly for
    a richer list — this endpoint is a fallback.
    """
    rows = (
        db.query(DBAssignment.classroom_id)
        .filter(
            DBAssignment.teacher_id == current_user["id"],
            DBAssignment.classroom_id.isnot(None),
        )
        .distinct()
        .all()
    )
    return [{"id": r.classroom_id, "name": r.classroom_id, "code": ""} for r in rows]


if __name__ == "__main__":

    # pyrefly: ignore [missing-import]
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8002)
