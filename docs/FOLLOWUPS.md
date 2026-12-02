# Sprint Follow-ups (deferred work)

Items below were **deliberately left out of Sprint 1**. They need product
decisions or user approval and are tracked here so nothing is silently lost.

## 1. Frontend `/uploads/` → `/api/files/{kind}/{file_id}` migration

The backend no longer serves files statically: `app.mount("/uploads",
StaticFiles(...))` was removed in favour of the authenticated endpoint

```
GET /api/files/{kind}/{file_id}[?field=image|pdf]
```

(`backend/main.py`, section *AUTHORIZED FILE DOWNLOADS*). Until the frontend
migrates, the 5 call sites below will 404:

| File | Line | Kind | `file_id` to pass |
| --- | --- | --- | --- |
| `src/pages/TeacherDashboard.tsx` | 704 | `materials` | `mat.filePath` (stored filename) |
| `src/pages/TeacherDashboard.tsx` | 900 | `submissions` | `s.id` + `?field=pdf` |
| `src/pages/TeacherDashboard.tsx` | 934 | `submissions` | `s.id` + `?field=image` |
| `src/pages/StudentDashboard.tsx` | 701 | `materials` | `mat.filePath` (stored filename) |
| `src/pages/StudentDashboard.tsx` | 739 | `submissions` | `a.submission_id` + `?field=pdf` |

Why it was not done now:

* Three of the five use `window.open(...)` / plain `<img src=...>`, which
  **cannot send an `Authorization: Bearer` header**. They need either
  short-lived signed download URLs (backend) or a blob fetch with the token
  then `URL.createObjectURL` (frontend).
* Two call sites reference fields (`mat.filePath`, `a.submission_pdf_path`)
  whose shapes must be confirmed against the current API responses first.

Suggested approach (small, no new deps):

1. Add a `fetchFile(url) → blob` helper next to the existing API client
   (`src/integrations/api/client.ts`) that attaches the Bearer token and
   returns `URL.createObjectURL(blob)`.
2. Replace each `<img src="/uploads/...">` with an `objectUrl` computed in
   an effect; replace `window.open("/uploads/...")` with
   `window.open(await fetchFile(...))`.
3. Materials: `GET /api/files/materials/<filePath>` — allowed for classroom
   affiliates (owning teacher, member, admin). Submissions: `GET
   /api/files/submissions/<id>?field=pdf|image` — student own / faculty owner.

## 2. Index-only removal of `backend/venv311/` and `backend/feedback_system.db`

`backend/venv311/` (9,650 tracked files) and `backend/feedback_system.db`
are tracked in git but should not be. Removal requires
`git rm -r --cached` + a commit (and the DB/venv stay on disk). **Awaiting
explicit approval** — not done in this sprint.

## 3. History rewrite / credential rotation

Local history still contains `GEMINI_API_KEY` and Supabase keys
(commit `1d3515b` and earlier). Rotation is a manual user action;
`git filter-repo` needs approval (2 public forks affected). See the exposure
audit for details.
