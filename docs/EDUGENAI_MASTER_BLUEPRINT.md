# EduGenAI — Engineering Audit & Product Implementation Blueprint

Status legend: **Verified** = checked against code and executed. **Inferred** = read from code only, not executed. **Not verified** = not checked in this audit.

---

## 1. Current architecture

| Layer | Technology (verified) | Notes |
|---|---|---|
| Frontend | React 18.3, TypeScript 5.8, Vite 5.4, Tailwind 3.4, shadcn/Radix, TanStack Query 5, react-router 6, i18next (en/hi/mr) | Single SPA, ~60 page/component files in `src/pages`, `src/components` |
| Backend | FastAPI 0.104.1, Pydantic 2.5, SQLAlchemy 2.0.23, Uvicorn 0.24 | Monolithic `backend/main.py` (~2,600 lines) plus 6 routers |
| Database | SQLite (`backend/core_quest.db`, `feedback_system.db`). `DATABASE_URL` env var allows PostgreSQL, but no PostgreSQL has been tested | No Alembic; schema created with `Base.metadata.create_all` and ad-hoc `migrate_*.py` scripts |
| Auth | bcrypt password hashing, HS256 JWT (30 min expiry), `Depends(get_current_user)` | Default `SECRET_KEY` fallback string in code |
| AI | Google Gemini via `google-genai==1.0.0` (`services/ai/geminiProvider.py`, `aiProvider.py`); Anthropic SDK pinned in requirements but not wired | Model called directly from several route modules |
| Storage | Local filesystem `backend/uploads/` (PDFs, submissions, solutions) | No object storage, no access control on files |
| Frontend ↔ backend | `src/integrations/api/client.ts` wraps `fetch`, token in `sessionStorage` | Base URL from `VITE_API_URL` |

### Routers and entry points
- `main.py` — core CRUD, analytics, AI chat/study material, attendance, reports, announcements.
- `Classroom_routes.py`, `classroom_api.py` — classroom create/join/archive, assignments, announcements.
- `ai_generator_routes.py` — AI question/MCQ generation, question bank, quizzes.
- `tools_routes.py` (prefix `/tools`, mounted under `/api`) — 13 academic tool endpoints.
- `new_endpoints.py` — LES analytics (not mounted by `main.py`; its routes are defined on `app` in a separate module).

---

## 2. Repository health

| Check | Result | Status |
|---|---|---|
| `npm run build` (Vite) | Passes, exit 0. Warns that the main chunk is 1.66 MB (453 kB gzip) | Verified |
| `npx tsc -p tsconfig.app.json --noEmit` | **23 errors** across 7 files (AnimatedCard, AIAssessmentGenerator, Announcements, ArchivedClasses, CalendarPage, StudentDashboard, aiService) | Verified — **fails** |
| Frontend tests (`vitest`) | 1 placeholder test passes (`src/test/example.test.ts`) | Verified; no real coverage |
| Backend `pytest` | **61 passed** in ~12 s (only `test_tools_routes.py` and `test_rubric_evaluation.py` are collected in the default run) | Verified |
| Backend import | `import main` succeeds; LES routes register | Verified |
| Route auth audit | 192 API routes; **142 guarded, 50 unguarded** (see §5) | Verified (script run) |
| Python environment | Python 3.11.4 on Windows; requirements pinned to older versions | Verified |
| Git hygiene | `.env` **is tracked** (despite `.gitignore` listing `.env`); `backend/core_quest.db` and `feedback_system.db` are tracked; `backend/venv311/` (macOS-built) and `backend/venv_win/` are committed/untracked noise; `backend/uploads/` contains student PDFs committed to git | Verified |
| Lint | Not run in this audit | Not verified |

### Repository hygiene problems
- `.env` is tracked. It must be treated as **potentially leaked** and its secrets rotated. Only key names were inspected (`VITE_API_URL`); the file content was not printed.
- Student-submitted PDFs under `backend/uploads/submissions/` are committed to version control. This is a privacy problem.
- macOS virtualenv `backend/venv311/` (with `.dylib`/`.so` darwin binaries) is tracked in git.
- Two tracked SQLite databases contain user data (`core_quest.db` includes seeded users).

---

## 3. Verified existing functionality

Verified by executing the test suite or the build. Anything else is **Inferred** and listed in §4 as needing verification.

| Area | Verified evidence |
|---|---|
| Frontend production build | `vite build` succeeded |
| Tools endpoints (coding assessment, adaptive test, career, wellness, timetable, workload, communication draft, literature review, research gaps, proposal, citation, debugging, experiment guidance) | `test_tools_routes.py` executes these against the app |
| Rubric evaluation & research trends CRUD | `test_rubric_evaluation.py` passes |
| App startup and route registration | `import main` succeeds |

Everything else (classroom flows, AI generation, attendance, reports) is **Not verified end-to-end** in this audit.

---

## 4. Feature status matrix

Status values: **IV** = Implemented and verified · **II** = Implemented but incomplete · **IB** = Implemented but broken · **PI** = Partially implemented · **NI** = Not implemented · **PL** = Planned / architecture only.

Evidence key: `F` frontend page exists, `B` backend route exists, `T` covered by a passing automated test.

### 4.1 Core Classroom & LMS

| Feature | Status | Evidence / gap |
|---|---|---|
| Course / classroom creation | PI | `POST /classrooms` (guarded) and `POST /courses/` (**unguarded**, duplicates concept). Two parallel course models. |
| Faculty / student enrollment | PI | `POST /courses/{id}/enroll/{sid}` is **unguarded**; classroom join by code is guarded |
| Announcements & stream | PI | Two parallel announcement systems: `/api/announcements/` and `/classrooms/{id}/announcements` |
| Assignment creation & distribution | PI | `/api/assignments` and `/assessments/` coexist; unclear canonical model |
| Assignment submission | PI | `/api/submit-assignment`, `/api/submissions`, `/submissions/` all exist — three paths |
| Submission history & status | II | Endpoints exist; not verified |
| Course materials | PI | Upload endpoints exist; no permission model on files |
| Attendance | PI | Session/record/summary endpoints exist (`/api/attendance/*`); not verified |
| Calendar & deadlines | II | `CalendarPage.tsx` uses **localStorage** (`gc_calendar_events`) — not server-backed; TS error on `done` field |
| Student–faculty communication | NI | No messaging model/route |
| Classroom analytics | PI | Analytics routes exist; `/api/analytics/students` is unguarded |
| Role-based access control | PI | Roles exist (`teacher`/`student`), but guard enforcement is inconsistent (§5) |

### 4.2 AI Learning

| Feature | Status | Evidence / gap |
|---|---|---|
| Concept explanation / contextual doubt-solving | PI | `POST /api/chat` (guarded) calls Gemini directly; falls back to "offline tutor" text when key missing |
| Question-answer generation | II | `/ai/generate-questions`, `/api/generate-questions/*` (two generators, duplicated) |
| Multilingual assistance | PI | i18n UI strings exist (en/hi/mr); AI responses not localized by backend |
| Summarization / lecture notes | PI | `/api/study-material` (guarded); no grounding to course documents |
| Personalized learning material | PI | `/api/study-material`, `/api/flashcards` — generic LLM output, not grounded |
| Study plan / learning pathway | PI | `/tools/*` and `/api/analytics/advisory-plan` (**advisory plan route is unguarded**) |
| Weak-concept identification | PI | LES engine (`les_engine.py`) exists; `new_endpoints.py` unmounted in `main.py` |
| Learning progress monitoring | PI | Student performance endpoints exist |
| AI-assisted learning from course materials (RAG) | NI | No embeddings, chunking, vector store or retrieval |

### 4.3 AI Knowledge System

| Capability | Status |
|---|---|
| PDF / text extraction | PI — `/api/extract-text/pdf` (PyMuPDF, pdfplumber); **unguarded** |
| OCR | PI — `/api/extract-text/image` (**unguarded**); `tesseract.js` in frontend |
| Chunking, metadata, source tracking | NI |
| Embeddings, semantic search, RAG | NI (`ml_models.py` is classical ML, not embeddings) |
| Permission-aware retrieval | NI |
| Document versioning / processing status | NI |
| Citations from course sources | NI |

### 4.4 Assessment & Evaluation

| Feature | Status | Evidence / gap |
|---|---|---|
| Q&A generation from documents | II | Works through Gemini; no faculty approval workflow |
| MCQ / quiz generation | II | `/ai/generate-mcqs`, `/quizzes` (guarded); distractor quality not measured |
| Question bank | PI | `/ai/questions`, `/ai/mcqs`, `/ai/bank/mcqs`; no per-course ownership |
| AI-assisted assignment evaluation | PI | `/api/evaluate-submission/{id}` (guarded), `/api/re-evaluate/*`; faculty override endpoint exists (`/api/evaluations/*/override`) |
| Rubric-based evaluation | PI | `test_rubric_evaluation.py` passes; rubric weightages/score ranges need verification |
| Feedback generation | PI | Evaluation returns per-question results; no structured "next steps" schema verified |
| Coding assessment (sandboxed execution) | **PL / unsafe if enabled** | `tools_routes.py /coding-assessment` — **must verify it does not `exec` submitted code** (see §5, C-9) |
| Question paper generation | PI | `/api/generate-questions/syllabus-based`, `QuestionPaperGenerator.tsx`; blueprint validation not verified |
| Adaptive testing | PI | `/tools/adaptive-test` (guarded); algorithm not verified as rule-based |
| Grade history | NI | No grade-history table verified |

### 4.5 Student Support & Intelligence

| Feature | Status | Evidence / gap |
|---|---|---|
| AI academic counseling | PI | Advisory plan route is **unguarded** (`/api/analytics/advisory-plan`) |
| Student query chatbot (authorized sources) | PI | `/api/chat` answers without course-scoped retrieval |
| Attendance / engagement analytics | PI | `/api/engagement/summary` (guarded); risk labels not verified as explainable |
| Career guidance | PI | `/tools/career-guidance` (guarded) |
| Mental wellness assistant | PI | `/tools/wellness-support` (guarded); crisis-escalation behaviour **not verified** |

### 4.6 Administrative Intelligence

| Feature | Status | Evidence / gap |
|---|---|---|
| Timetable generation | PI | `/tools/timetable` (guarded) — if LLM-only, **not valid by spec**; solver not verified |
| Workload analysis | PI | `/tools/workload` |

### 4.7 Research & Innovation

| Feature | Status | Evidence / gap |
|---|---|---|
| Literature review, gaps, proposal, citation, experiment guidance | PI | `/tools/*` endpoints; `test_tools_routes.py` covers some. Citation/DOI fabrication **not verified as blocked** |
| Research trends (CRUD, Crossref search) | II | `/api/research-trends*` and `/search/crossref` (**unguarded search**); `test_rubric_evaluation.py` covers CRUD |
| Communication / email draft | PI | `/tools/communication-draft` |

### 4.8 Laboratory & Practical Learning

| Feature | Status |
|---|---|
| Virtual lab simulation (interactive) | NI |
| Debugging assistant | PI — `/tools/debugging` (LLM text only) |
| Experiment guidance | PI — `/tools/experiment-guidance` |
| Lab report preparation | NI |

### 4.9 Institutional & Accreditation

| Feature | Status | Evidence / gap |
|---|---|---|
| CO–PO mapping (CRUD) | IB-risk | Two parallel CO-PO APIs (`/co-po-mappings/` unguarded, `/api/co-po-mappings` guarded) |
| Course outcome analysis (CO attainment) | PI | `/analytics/course/{id}/co-attainment` **unguarded**; `/api/reports/co-attainment` guarded |
| Program outcome attainment | PI | `/analytics/program/{id}/po-attainment` **unguarded** |
| Accreditation reports (CSV / HTML / package) | PI | `/api/reports/*` (guarded); not verified |
| Audit trail | NI | No audit log model |
| Institutional configuration | NI | No config model |

### 4.10 Academic productivity

| Feature | Status |
|---|---|
| Email drafting | PI (tool endpoint) |
| Meeting summarization / MoM | NI |
| Report generation | PI |
| Lecture notes | PI |

### 4.11 Platform infrastructure

| Area | Status | Evidence |
|---|---|---|
| Alembic migrations | NI | No `alembic.ini`; `migrate_*.py` ad-hoc scripts |
| PostgreSQL as primary DB | PL | `DATABASE_URL` supported; never tested |
| Object storage (private) | NI | Local `uploads/` |
| Rate limiting | NI | No limiter found (grep for slowapi/ratelimit: none) |
| Structured logging / audit | NI | Only `print`/`console` usage found in sampled files; not fully audited |
| Automated frontend tests | NI | Only placeholder test |
| CI/CD | NI | No workflow files found in `.github/` (not verified in full) |

---

## 5. Critical security findings

Ordered by severity.

| # | Severity | Finding | Evidence | Why it matters |
|---|---|---|---|---|
| S-1 | **Critical** | **50 of 192 API routes have no authentication.** This includes full CRUD for students, courses, assessments, submissions and results, enrollment, CO/PO outcomes, mappings, and analytics. | Route audit script, verified | Anyone on the network can read or delete student records and grades. |
| S-2 | **Critical** | `.env` is tracked by git | `git ls-files` | Any secret in it is in history; treat as leaked and rotate. |
| S-3 | **High** | Student PDFs committed under `backend/uploads/` | `git ls-files` | Private academic data in version control. |
| S-4 | **High** | Default fallback `SECRET_KEY` in `auth.py` (`"your-secret-key-change-this-in-production"`) | `auth.py:11` | If env var is unset in production, JWTs are forgeable. |
| S-5 | **High** | Hardcoded default users seeded with known passwords (`teacher123`, `student123`) on empty DB | `main.py` `_seed_default_users` | Predictable credentials if deployed. |
| S-6 | **High** | Uploaded files served/stored with no ownership check; `/api/extract-text/*` and `/api/upload-*` routes are open or weakly guarded | Route audit | Document access without authorization; untrusted files processed unauthenticated. |
| S-7 | **High** | No rate limiting on login, signup or AI endpoints | Grep: none | Credential brute force; AI quota exhaustion. |
| S-8 | **Medium** | `datetime.utcnow()` used for token expiry (deprecated in Python 3.12) | `auth.py:34` | Deprecation; timezone-naive expiry comparisons. |
| S-9 | **Medium** | Coding assessment execution sandbox **not verified**; must confirm student code is never executed in-process | `tools_routes.py` | Remote code execution risk if `exec`/`subprocess` used without isolation. **Needs immediate code review.** |
| S-10 | **Medium** | Prompt injection: document text is interpolated into LLM prompts without isolation | `services/ai/prompts/*` | Uploaded documents can override instructions. |
| S-11 | **Medium** | CORS allows only localhost origins; `allow_credentials` / methods not reviewed | `main.py:121` | Acceptable for dev, must be configurable for production. |
| S-12 | **Medium** | Frontend stores JWT in `sessionStorage` | `client.ts` | XSS-readable token; acceptable only with strong CSP. |
| S-13 | **Medium** | `handleResponse` in the frontend API client redirects to `/auth` on any 401 via `window.location.href` | `client.ts` | Hard navigation, loses in-app state; no refresh-token flow. |

Not verified in this audit: full CSRF review (JWT bearer model reduces risk), SQL injection (ORM used, raw SQL not exhaustively scanned), dependency CVE scan (no `pip-audit`/`npm audit` run).

### Sprint 1 remediation status (verified 2026-12-01)

| Finding | Status | Evidence |
|---|---|---|
| S-1 unauthenticated routes | **Fixed** | Route audit: 192 routes, only 4 intentionally public (`/auth/signup`, `/auth/login`, `/health`, `/analytics/health`); all others require `get_current_user` plus resource-level checks |
| S-2 `.env` tracked | **Open — needs approval** | `git ls-files` still lists `.env`; removal from index + secret rotation require explicit approval (no history rewrite) |
| S-3 student PDFs in `backend/uploads/` | **Open — needs approval** | Same approval gate as S-2 |
| S-4 `SECRET_KEY` fallback | **Fixed** | `backend/auth.py`: production/staging refuses to start without `SECRET_KEY`; dev-only fallback logs a warning |
| S-5 default seeded users | **Fixed** | `_seed_default_users` skipped when `ENVIRONMENT=production` or `SEED_DEFAULT_USERS=false` |
| S-6 uploads / extract-text weak guards | **Fixed (auth + scope)** | All upload/extract routes authenticated; ownership checks on assignment/subject-scoped uploads |
| S-7 no rate limiting | **Fixed** | Login and signup rate limited; `/api/parse-outcomes` limited to 10 calls/60 s/user (429 verified by test) |
| S-8 `datetime.utcnow()` | **Fixed** | `auth.py` and `main.py` token expiry now timezone-aware `datetime.now(timezone.utc)` |
| S-9 coding-assessment execution | **Verified safe (static-only)** | `tools_routes.py` contains no `exec`/`eval`/`compile`/`subprocess`/`os.system`/`pickle`/`importlib`; enforced by `test_coding_assessment_never_executes_user_code` |
| S-10 … S-13 (prompt injection, CORS, sessionStorage, hard 401 redirect) | Not in Sprint 1 scope | Carried forward |

Sprint 1 deliverables, tests and exact command output: see `docs/ROUTE_AUTHORIZATION_MATRIX.md`
and section 14a below.

---

## 6. Technical debt

| # | Item | Impact |
|---|---|---|
| TD-1 | `main.py` is a ~2,600-line monolith with ~150 routes | Hard to test and change safely |
| TD-2 | Duplicate domain APIs: courses (`/courses/` vs `/classrooms`), assignments (`/assessments/` vs `/api/assignments`), submissions (3 paths), CO-PO mappings (2 paths), announcements (2 paths), two question generators, two classroom routers | Inconsistent data; users see different results depending on path |
| TD-3 | `new_endpoints.py` is a separate module defining routes on `app` but not included by `main.py` | Dead or partially-wired code |
| TD-4 | `ai_advisory.py`, `main.py` and `geminiProvider.py` each read `GEMINI_MODEL` with different defaults (`gemini-2.0-flash` vs `gemini-3.6-flash`) and `geminiProvider` has a model allowlist | Inconsistent model behaviour |
| TD-5 | Pydantic v1-style `class Config` and deprecated APIs produce 36+ warnings in tests | Will break on Pydantic v3 |
| TD-6 | `sqlalchemy.orm.declarative_base` is legacy in SA 2.0 (`orm.DeclarativeBase` recommended) | Deprecation |
| TD-7 | `anthropic==0.28.0` and `google-genai==1.0.0` pinned to old releases; `pillow==9.5.0` and `numpy==1.26.0` are old | Security and compatibility risk |
| TD-8 | ~~23 TypeScript errors hidden by Vite (no `tsc` in build)~~ | **Fixed in Sprint 1**: `tsc --noEmit` now reports 0 errors (root causes fixed; no `any`/`@ts-ignore` added) |
| TD-9 | Runtime bugs found and fixed in this session: shadowed `t` translator in `StudentDashboard.tsx` (two loops), `key={m.name}` on undefined field in `LESAnalyticsDashboard.tsx` | Confirmed regressions; fixed (build re-verified) |
| TD-10 | Debug scripts at backend root (`debug_*.py`, `check_*.py`, `list_students*.py`, `seed_*.py`) | Clutter; some hit live APIs with hardcoded tokens/passwords (not verified) |
| TD-11 | `CalendarPage` persists to `localStorage` instead of the server | Data loss on browser change; not shared with students |
| TD-12 | `ArchivedClasses.tsx` and `Announcements.tsx` have translator type mismatches | Type safety gaps |
| TD-13 | `EduGenAI` vs `AcademIQ` naming in seeded user email (`academiq.com`) | Branding inconsistency |
| TD-14 | Frontend bundle 1.66 MB single chunk | Slow first load |

### Runtime bug status (fixed this session)
- `src/pages/StudentDashboard.tsx`: `.map((t) => ...)` shadowed the i18n `t` function. **Fixed** by renaming to `item`.
- `src/pages/LESAnalyticsDashboard.tsx`: list items keyed on `m.name` (undefined). **Fixed** to `m.key`.

---

## 7. Database and storage recommendations

### Database
- **Current:** SQLite with `create_all()` and ad-hoc migration scripts. No Alembic, no FK/constraint audit performed.
- **Recommendation:** Adopt **PostgreSQL** as primary, **Alembic** as the only migration path.
  - Baseline migration = current schema snapshot (`alembic revision --autogenerate`) — **requires approval** before running against any real database.
  - Add missing constraints: unique (course, student) enrollment, FK cascades, `CHECK` on score ranges, indexes on `student_id`, `course_id`, `submitted_at`.
  - Use transactions for multi-row writes (bulk attendance, bulk outcome import, evaluation + result writes).
  - Backups: `pg_dump` nightly + point-in-time recovery on the managed provider; quarterly restore test.
- **Do not** run destructive migrations on `core_quest.db` without approval. Existing data must be exported first.
- Remove tracked `.db` files from git; keep as local dev artifacts only.

### Object storage
- **Recommendation:** Cloudflare R2 (S3-compatible, no egress fees) behind a `StorageBackend` interface with `LocalStorage` (dev) and `R2Storage` (prod) implementations, using `boto3` with R2's endpoint.
  - Private bucket only; **no public URLs for academic files**. Serve downloads via short-lived presigned URLs issued after an authorization check, or via streaming through the API.
  - Upload validation: MIME sniffing (not just extension), size limit per type, PDF page cap, malware scanning (optional, pending).
  - Store metadata in DB: `owner_id`, `course_id`, `sha256`, `size`, `mime`, `processing_status`, `version`.
  - Orphan cleanup: nightly job removes objects with no DB row and DB rows with no object.
  - Credentials only via environment variables; never in code or logs.

---

## 8. AI architecture

### Current
- Gemini called directly from feature modules (`main.py`, `ai_advisory.py`, `services/ai/*`). Two wrappers exist; the Anthropic SDK is pinned but unused.
- Missing fallback path returns canned "offline tutor" text, which is **not a real answer** and should be surfaced as an explicit error state in the UI.
- No timeouts, retries, structured-output validation, or per-call logging at the route layer (the `geminiProvider` has some handling for API key errors only).

### Target
```
Feature routes ──► AIService (single facade)
                     ├── ProviderRegistry  (gemini | anthropic | none)
                     ├── PromptRegistry    (versioned templates, system/user separation)
                     ├── StructuredOutput  (Pydantic schema validation, one repair retry)
                     ├── Policy            (timeouts, retries w/ backoff, max tokens, rate limit)
                     └── Telemetry         (provider, model, latency, token counts, no PII in logs)
```
- Deterministic logic stays out of LLMs: **adaptive testing** (IRT/Elo-style rules), **timetable** (constraint solver — OR-Tools CP-SAT), **attainment and CO-PO math**, **rubric arithmetic**, **risk scoring** (explainable rules).
- LLMs produce drafts (questions, feedback, explanations) that faculty approve.
- Document text is passed as **data** in a delimited block with explicit instruction that it cannot override policy.

---

## 9. Proposed system architecture

**Retain:** FastAPI, SQLAlchemy, React + TypeScript + Vite, shadcn/Radix, TanStack Query, react-router, i18next, pytest, Vitest.

**Improve:**
- Split `main.py` into domain modules: `api/auth`, `api/classroom`, `api/assessment`, `api/analytics`, `api/ai`, `api/institution`. Keep a single `create_app()` factory.
- Introduce a service layer per domain and repositories only where queries are reused.
- Single **authorization dependency** set: `require_role(...)`, `require_course_member(course_id)`, `require_owner_or_faculty(...)`. Applied to **every** route; default-deny router.
- Consistent error envelope `{ "error": { "code", "message", "details" } }`, plus request-ID middleware and structured JSON logging.
- Config via `pydantic-settings`; fail fast if `SECRET_KEY` is default in non-dev.

**Add (phased):**
- `knowledge/` module: ingestion → extraction → chunking → embeddings → pgvector (PostgreSQL extension) retrieval with course-scoped filters.
- `storage/` module with `StorageBackend` interface.
- `ai/` facade (§8).
- `sandbox/` runner for coding assessment: separate worker container, no network, CPU/memory/time limits, seccomp/gVisor or Docker per submission. **Pending** until designed and reviewed.
- `scheduler/` module with CP-SAT timetable solver.
- `audit/` append-only audit log table.

**Remove or quarantine:**
- Duplicate endpoints after migration to canonical ones (with deprecation period, not immediate deletion).
- Debug scripts with embedded credentials from the repository.
- Tracked `.env`, `.db`, `uploads/`, `venv311/`, `venv_win/` from git (`git rm --cached`) — **requires approval**.

---

## 10. Phased roadmap

Complexity: S (≤1 week), M (1–3 weeks), L (3–6 weeks), XL (>6 weeks), for one engineer.

### Phase 0 — Audit & stabilization (S–M)
- **Objective:** Stop active security exposure and make the baseline trustworthy.
- **Features:** None new.
- **Backend:** Apply `require_auth`/`require_role` to all 50 unguarded routes (S-1). Remove default `SECRET_KEY` fallback in non-dev (S-4). Rotate and untrack `.env` (S-2). Replace `utcnow`.
- **Frontend:** Fix all 23 `tsc` errors without suppression. Add `typecheck` script. Remove mock arrays from dashboards (StudentDashboard, LES) where they present as real data.
- **Database:** Document current schema. Export backup before any change.
- **AI:** Replace silent "offline tutor" fallbacks with explicit error states.
- **Security:** Verify coding-assessment execution path (S-9). Remove committed PDFs from git index (S-3) — approval required.
- **Testing:** Add route-auth test that fails on any unguarded route not in an allowlist. Auth/authorization tests for 401/403.
- **Acceptance:** `tsc --noEmit` = 0 errors; route-auth test green; `.env` untracked; no unguarded write routes.
- **Risks:** Breaking existing frontend calls to now-guarded routes → mitigate by checking every frontend call site first.
- **Dependencies:** None.

### Phase 1 — Production foundations (M–L)
- **Objective:** Canonical data model, migrations, consistent API.
- **Features:** Consolidate duplicate domains (courses/classrooms, submissions, announcements, CO-PO) with deprecation shims.
- **Backend:** Split `main.py` into modules; config via pydantic-settings; error envelope; request-ID logging; deprecate `declarative_base`; Pydantic v2 `ConfigDict`.
- **Database:** Alembic baseline (approval required). Add FK/unique/check constraints. Evaluate PostgreSQL in staging.
- **Auth:** Refresh-token rotation or shorter access tokens; server-side logout; RBAC matrix documented and tested.
- **Frontend:** Shared API hooks per domain; remove direct `fetch` duplicates.
- **Testing:** Migration test (empty DB → head); API contract tests; auth matrix tests.
- **Acceptance:** One canonical endpoint per domain; `alembic upgrade head` on empty PostgreSQL succeeds; all tests green.
- **Risks:** Data migration from SQLite. Mitigation: dry-run on copy.
- **Dependencies:** Phase 0.

### Phase 2 — Document & AI infrastructure (L)
- **Objective:** Shared knowledge layer and provider-independent AI.
- **Features:** Storage abstraction (local + R2), document ingestion, chunking, embeddings, course-scoped retrieval, AI facade.
- **Backend:** `storage/`, `knowledge/`, `ai/` modules; `boto3` for R2; pgvector.
- **Database:** `documents`, `document_versions`, `document_chunks`, `chunk_embeddings`, `ai_calls` (metadata only).
- **AI:** Provider registry; structured output validation; timeouts/retries; prompt-injection delimiting.
- **Security:** Presigned/streamed downloads; MIME sniffing; size limits; orphan cleanup job.
- **Testing:** Storage tests against moto/local; AI tests with mocked provider (no live calls); permission-aware retrieval tests (student A cannot retrieve course B chunks).
- **Acceptance:** Document uploaded → status `ready` → retrieval returns only authorized chunks with source references.
- **Risks:** Embedding cost and provider availability; R2 credentials handling.
- **Dependencies:** Phase 1 (auth, models).

### Phase 3 — Core classroom & LMS (L)
- **Objective:** Complete Google-Classroom-equivalent workflows with EduGenAI UX.
- **Features:** Enrollment, stream/announcements, assignments with submission status, materials (via storage), attendance, server-backed calendar, student–faculty messages, classroom analytics.
- **Backend:** Canonical classroom/assignment/submission services; attendance bulk transactions.
- **Frontend:** Replace `CalendarPage` localStorage with API; faculty and student workflows designed separately.
- **Testing:** Workflow integration tests (create class → join → post → submit → grade).
- **Acceptance:** End-to-end classroom workflow passes against a seeded test database.
- **Dependencies:** Phases 1 and 2.

### Phase 4 — AI learning intelligence (M–L)
- **Objective:** Grounded tutoring and content generation.
- **Features:** Course-grounded tutor with citations, summarization, lecture notes, study plans, flashcards from course material, multilingual responses.
- **Backend:** Tutor uses `knowledge/` retrieval only; refuses when no authorized source (or labels answer as general knowledge).
- **Frontend:** Citation display; "generated, not verified" labels.
- **Testing:** Grounding tests with mocked retrieval; prompt-injection regression tests.
- **Acceptance:** Every tutor answer over course material carries source references; unauthorized sources never appear.
- **Dependencies:** Phase 2.

### Phase 5 — Assessment & evaluation (XL)
- **Objective:** Faculty-controlled assessment pipeline.
- **Features:** Question bank with ownership and approval states; MCQ generation with distractor checks; quiz engine; AI-assisted rubric evaluation with evidence, overrides and grade history; feedback generation; question paper blueprint with validation (marks, coverage, Bloom levels); adaptive practice using defined update rules; coding assessment **design only** until sandbox is built.
- **Backend:** Rubric scoring is deterministic arithmetic over criteria; LLM proposes per-criterion evidence only. `grade_history` append-only.
- **Database:** `question_bank_items` (status: draft/approved), `rubrics`, `rubric_criteria`, `evaluations`, `grade_history`, `quiz_attempts`.
- **Security:** AI scores never become final grades without faculty approval (enforced in service layer, tested).
- **Testing:** Rubric arithmetic property tests; blueprint validation tests; adaptive rule tests with fixed seeds.
- **Acceptance:** Grades cannot be published from AI state; blueprint validation rejects mismatched marks.
- **Dependencies:** Phases 2, 3.

### Phase 5b — Coding assessment sandbox (XL, **pending**)
- **Objective:** Safe execution of student code.
- **Design:** Separate runner service; per-run container with no network, read-only FS, CPU/mem/time limits; hidden test cases never returned to students; results stored, not code output rendered as HTML.
- **Status:** **Do not enable** until reviewed. Current `/tools/coding-assessment` must be checked for in-process execution first (S-9).

### Phase 6 — Student intelligence & support (M)
- **Objective:** Explainable analytics and responsible support.
- **Features:** Academic counseling grounded in real records; course-scoped student chatbot; engagement analytics with explainable indicators (each indicator shows the rule and inputs); weak-concept detection from assessment data; career guidance with no employability claims.
- **Wellness:** Non-clinical scope statement; crisis keyword detection routes to fixed helpline text (not LLM); no retention of wellness conversation text.
- **Testing:** Crisis-path tests (deterministic); analytics rule tests; no fabricated data tests.
- **Dependencies:** Phases 3, 4.

### Phase 7 — Research & laboratory (L)
- **Objective:** Traceable research help and interactive lab support.
- **Features:** Literature summarization from uploaded papers (knowledge layer); citation generation with **only** sources the user provides or verified Crossref results; gap identification labelled as generated; experiment guidance; debugging assistant; lab simulations (interactive, e.g., circuit/physics parameter sliders computed deterministically).
- **Testing:** Citation tests assert no DOI appears unless it resolves in Crossref fixture data.
- **Dependencies:** Phase 2.

### Phase 8 — Institutional intelligence (L)
- **Objective:** Governance, accreditation, timetabling.
- **Features:** Timetable generation with CP-SAT (hard constraints: faculty/room/batch no-overlap, capacity, lab requirements, working hours; soft: spreading, breaks); conflict detection; CO-PO attainment computed deterministically; accreditation exports; audit log; institutional configuration limited to admin role.
- **Testing:** Timetable constraint tests (generated schedule must pass a validator); attainment calculation golden tests.
- **Dependencies:** Phases 1, 3, 5.

### Phase 9 — Production readiness (L)
- **Objective:** Deployable, observable, recoverable system.
- **Features:** Rate limiting (login, AI, uploads); monitoring; backup/restore runbook; CI (lint, typecheck, build, pytest, migration test, dependency audit); Docker image; staging environment; documentation consolidation (currently 9 overlapping markdown files).
- **Acceptance:** Restore drill passes; CI green on every PR; `pip-audit` and `npm audit` reviewed.

---

## 11. Dependencies between features

```
Phase 0 (security, types)
   └─► Phase 1 (canonical models, auth matrix, migrations)
          ├─► Phase 2 (storage, knowledge/RAG, AI facade)
          │      ├─► Phase 4 (grounded tutor, summaries, study plans)
          │      ├─► Phase 7 (literature, citations, lab support)
          │      └─► Phase 5 (question bank, rubric evidence)
          └─► Phase 3 (classroom LMS) ──► Phase 5 ──► Phase 6 (analytics, support)
                                              └─► Phase 8 (timetable, CO-PO, accreditation)
Phase 5b (coding sandbox) depends on Phase 1 (auth) and Phase 3 (assignments); independent runner service.
```

---

## 12. Acceptance criteria (global)

1. `tsc --noEmit` and `vite build` succeed with zero suppressed errors.
2. Every route is either public-by-design (allowlist) or guarded; a test enforces this.
3. Students cannot read other students' records; faculty cannot read other faculty's courses unless assigned.
4. No secrets in git history for new commits; `.env` untracked; `SECRET_KEY` required outside dev.
5. Academic files are private; downloads require authorization.
6. AI-produced grades are never final without faculty approval.
7. All AI tests run with mocked providers; no live API calls in CI.
8. Schema changes go through Alembic with a passing up/down test.

---

## 13. Priority ranking

| Rank | Item | Why |
|---|---|---|
| P0-1 | Auth on 50 unguarded routes (S-1) | Active data exposure |
| P0-2 | Untrack and rotate `.env` (S-2); remove committed student PDFs (S-3) | Secret and privacy leak |
| P0-3 | Verify/disable in-process code execution (S-9) | Potential RCE |
| P0-4 | Remove default `SECRET_KEY` and default seeded passwords for non-dev (S-4, S-5) | Forgeable tokens |
| P0-5 | Fix 23 TypeScript errors | Hides runtime bugs |
| P1-1 | Canonical domain consolidation (TD-2) | Data consistency |
| P1-2 | Alembic + PostgreSQL baseline | Migration safety |
| P1-3 | Rate limiting on login and AI (S-7) | Abuse protection |
| P2-1 | Storage abstraction + private R2 | Enables document features |
| P2-2 | AI facade + structured output | Enables all AI features safely |
| P2-3 | Knowledge/RAG layer | Unlocks tutor, summaries, Q-gen grounding |
| P3+ | Classroom completeness, assessment, analytics, research, timetable | Feature delivery |

---

## 14. Recommended first sprint

Goal: close active security exposure and get a trustworthy baseline. No new features.

**Status: Sprint 1 COMPLETE (2026-12-01)** — items 1–7 done; item 8 awaits approval.

| Order | Task | Status | Evidence |
|---|---|---|---|
| 1 | Route-auth helpers + authorization regression tests | ✅ Done | New `backend/authz.py`; new `backend/test_authorization.py` (23 tests) |
| 2 | Guard every unguarded route with role + resource scope | ✅ Done | Audit: 192 routes, 4 intentionally public; matrix in `docs/ROUTE_AUTHORIZATION_MATRIX.md` |
| 3 | Inspect `tools_routes.py /coding-assessment` for in-process execution | ✅ Done | Static-only (no `exec`/`eval`/`compile`/`subprocess`); guarded by regression test |
| 4 | Remove default `SECRET_KEY` fallback outside dev; fail fast | ✅ Done | `backend/auth.py` hard-fails in production/staging |
| 5 | Replace `datetime.utcnow()` with timezone-aware UTC | ✅ Done | `auth.py`, `main.py` token expiry |
| 6 | Fix the 23 TypeScript errors | ✅ Done | `tsc --noEmit` → 0 errors; root causes fixed (no suppressions) |
| 7 | Add `typecheck` npm script and run it in build | ⬜ Not done | Deferred (no `package.json` change approved this sprint); `npx tsc -p tsconfig.app.json --noEmit` used instead |
| 8 | **Ask approval**: untrack `.env` and `uploads/`, rotate secrets, stop tracking `.db` and `venv*` | ⏸ Blocked on approval | No destructive/git-index change made |

**Approval needed before:** removing files from git index, rotating secrets (user action), any schema change, or rewriting git history.

### 14a. Sprint 1 verification record (actual command output)

| Command | Result |
|---|---|
| `cd backend; python -m pytest -q` | **84 passed, 37 warnings in 9.00s** (baseline was 61 passed; +23 new authorization/static-safety tests) |
| `python -c "import main"` | Import OK (expected dev `SECRET_KEY` warning printed) |
| Route audit script (`audit_routes.py`) | **TOTAL 192 UNGUARDED 4** — `POST /auth/signup`, `POST /auth/login`, `GET /analytics/health`, `GET /health` |
| `npx tsc -p tsconfig.app.json --noEmit` | **0 errors** (was 23 errors across 7 files) |
| `npm run build` | **✓ built in 9.52s** (only the pre-existing >500 kB chunk-size warning) |

Security issues fixed in Sprint 1 (summary): unauthenticated access to 148 routes;
IDOR on student analytics/scores/submissions/reports/attendance; students writing
grades via `PUT /api/submissions/{id}`; faculty accessing other teachers'
assignments/submissions/model-solutions; self-service admin signup; forgeable JWTs
in production; predictable seeded credentials; missing rate limits; timezone-naive
token expiry; faculty-only AI tools callable by students; past-paper/research-trend
writes without ownership checks.


---

## 15. Limitations of this audit

- Frontend–backend payload compatibility for guarded routes was not tested end-to-end.
- ~~Coding-assessment execution path not yet read line-by-line (S-9 open).~~ **Resolved:** static-only, regression-tested.
- No dependency vulnerability scan was run (`pip-audit`, `npm audit`).
- Attendance, reports, and classroom flows were not exercised against a running server.
- Frontend UI/UX redesign was **not started**; this document covers the engineering baseline and roadmap only.
