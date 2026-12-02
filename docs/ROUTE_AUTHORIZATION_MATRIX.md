# Route Authorization Matrix (Sprint 1 — implemented)

Authoritative policy for server-side authorization. Implemented in
`backend/authz.py` (shared helpers) and enforced in `backend/main.py`,
`backend/new_endpoints.py`, `backend/tools_routes.py`, `backend/ai_generator_routes.py`.
Regression tests: `backend/test_authorization.py` (23 tests).

## Rules

- Every protected route depends on `get_current_user`; identity and role come
  from the verified JWT, never from the request body or query string.
- Authorization is **resource-level**: ownership / course / student scope is
  checked against the database before data is returned or mutated.
- Client-supplied IDs are never trusted on their own (`assert_can_access_student`,
  `assert_can_manage_assignment`, `assert_can_grade_submission`, …).
- Role aliases are normalized case-insensitively:
  faculty = `teacher|faculty|instructor|hod`, admin = `admin|institution_admin|super_admin`.
  Admin passes every role check.
- Students can never write grades, grading status, faculty fields, or another
  student's record.

## Matrix

| Resource / route group | Anonymous | Student | Faculty | Admin | Scope enforcement |
|---|---|---|---|---|---|
| `POST /auth/signup`, `POST /auth/login` | ✅ public (rate-limited) | — | — | — | Signup restricted to `student`/`teacher`; admin must be provisioned out-of-band |
| `GET /health`, `GET /analytics/health` | ✅ public | ✅ | ✅ | ✅ | Liveness only, no data |
| Legacy `/students/`, `/courses/`, `/results/`, `/assessments/` | ❌ 401 | ❌ 403 | ✅ (`/students/`, `/courses/` admin-only) | ✅ | Role-gated institutional records |
| Legacy `/submissions/` (CRUD) | ❌ 401 | ❌ 403 write | ✅ | ✅ | Students cannot create/modify submissions via generic API |
| Legacy `/program-outcomes/`, `/course-outcomes/`, `/co-po-mappings/`, `/assessments/` | ❌ 401 | ❌ 403 | ✅ | ✅ | Academic (institutional) scope |
| `/api/program-outcomes`, `/api/course-outcomes`, `/api/learning-outcomes` (+ `/{id}`, `+/bulk`) | ❌ 401 | ❌ 403 | ✅ (writes scoped to subject owner) | ✅ | `require_owner_or_admin` on update/delete; bulk import limited to owned subjects |
| `/api/parse-outcomes` | ❌ 401 | ❌ 403 | ✅ | ✅ | Faculty only + rate limit (10 / 60 s) |
| `/api/assignments` (create/list/get/delete, questions, LO mappings) | ❌ 401 | list: enrolled/visible only; no writes | ✅ own classroom/assignment | ✅ | `can_manage/view_assignment`, `visible_assignment_query` |
| `/api/submissions` (create/list/PUT) | ❌ 401 | create: own + visible assignment; list: own rows only; PUT: ❌ 403 | list: own assignments only; PUT: own submissions | ✅ all | `assert_can_grade_submission` blocks all student grade writes |
| `/api/evaluate-submission/{id}`, `/api/re-evaluate*`, `/api/evaluations/{id}/override` | ❌ 401 | ❌ 403 | ✅ owning faculty | ✅ | Grade-changing actions are faculty/admin only |
| `GET /api/evaluations/{submission_id}` | ❌ 401 | own submissions only | own assignments | ✅ | `assert_can_view_submission` |
| `/api/model-solutions` (create/list/delete/upload-pdf) | ❌ 401 | ❌ 403 | ✅ own assignments | ✅ | Answer keys never exposed to students |
| `/api/student-analytics*`, `/api/student-scores/{id}`, `/api/student-performance*`, `/api/students-list`, `/analytics/my-analytics` | ❌ 401 | own record only | scoped student set | ✅ | `assert_can_access_student` (DB-backed) |
| `/api/analytics/students`, LES snapshot/history, interventions | ❌ 401 | ❌ 403 (list) | ✅ scoped | ✅ | `scoped_student_ids` |
| `/analytics/co-attainment`, `/analytics/student/{id}/performance`, `/analytics/program/{id}/po-attainment` | ❌ 401 | ❌ 403 | ✅ | ✅ | Institutional/academic scope |
| `/api/reports/*` (JSON, CSV, accreditation package/HTML) | ❌ 401 | ❌ 403 | ✅ | ✅ | Faculty + student rows filtered by `scoped_student_ids` |
| `/api/attendance/*` (sessions, records, bulk, summaries) | ❌ 401 | ❌ 403 writes; own summary only | ✅ classroom owner | ✅ | `_assert_can_manage_attendance_session`, `_assert_attendance_scope` |
| `/api/announcements/` create | ❌ 401 | ❌ 403 | ✅ | ✅ | update/delete: owner or admin |
| `/api/subjects/*` update/delete, past-paper upload/clear | ❌ 401 | ❌ 403 | ✅ own subject | ✅ | `require_owner_or_admin` / subject `created_by` check |
| `/api/research-trends` update/delete | ❌ 401 | ❌ 403 | owner or faculty | ✅ | `require_owner_or_admin` |
| `/api/tools/*` — student-purpose (coding-assessment, adaptive-test, career-guidance, wellness-support, …) | ❌ 401 | ✅ | ✅ | ✅ | Access by tool purpose, authentication required |
| `/api/tools/workload`, `/api/tools/communication-draft` | ❌ 401 | ❌ 403 | ✅ | ✅ | `_faculty_user` dependency |
| `/api/ai/*` (question/MCQ generation, bank CRUD) | ❌ 401 | role-gated per route | ✅ | ✅ | Existing `_require_teacher` checks preserved |
| `/api/extract-text/*`, `/api/upload-*` | ❌ 401 | per-route | per-route | ✅ | Authenticated; upload routes additionally validate scope |

Legend: ✅ allowed, ❌ denied (401 = no/invalid token, 403 = authenticated but not permitted).

## Verification (actual results, 2026-12-01)

- Route audit: **192 routes total, 4 unguarded** — `POST /auth/signup`,
  `POST /auth/login`, `GET /analytics/health`, `GET /health` (all intentionally public).
- `cd backend && python -m pytest -q` → **84 passed** (61 pre-existing + 23 new
  authorization/static-safety tests).
- `npx tsc -p tsconfig.app.json --noEmit` → **0 errors** (was 23).
- `npm run build` → **✓ built in 9.52s**.

## Known limitations

- Legacy `Course` has no owner column, so institution-wide reports/CO-PO
  aggregates are faculty/admin-only with student rows scoped where possible;
  true per-course scoping needs a schema change (requires approval).
- Duplicate route definitions (`/api/student/assignments`, `/api/submissions`)
  exist in `main.py`; both copies were hardened because FastAPI serves the first.
- Frontend role gating is a usability layer only; the server enforces everything
  above regardless of what the client sends.
