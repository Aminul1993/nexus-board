# Nexus Board

Task management with AI workforce allocation. Managers upload a Business Requirements Document (BRD); Groq's `openai/gpt-oss-120b` (configurable) splits it into categorised, star-rated sub-tasks; an assignment engine hands each task to the right person by skill and workload. Teams work the tasks on a drag-and-drop Kanban board with threaded comments and live workload analytics.

**Stack:** FastAPI · SQLAlchemy 2.0 · Alembic · PostgreSQL · Jinja2 · Bootstrap 5 · HTMX · SortableJS · Chart.js · Groq

---

## Quick start

### Everything in Docker

Requires Docker only.

```bash
cp .env.example .env                # optional; Windows: copy .env.example .env
# set GROQ_API_KEY to enable BRD parsing, and SECRET_KEY so sessions survive restarts
docker compose up -d --build
```

Open http://localhost:8000. On every start the app container applies migrations and, while `SEED_DEMO_DATA` is `true` (the default), loads the [demo data](#demo-accounts) if it isn't there yet. Compose sets `DATABASE_URL` to the `db` container itself, so the value in `.env` doesn't apply here. Run `docker compose up -d --build` again after code changes. Logs: `docker compose logs -f app`. Fresh demo data: `docker compose exec app python seed.py --reset`.

Both ports listen on 127.0.0.1 only. Change them with `APP_PORT` (default 8000) and `POSTGRES_PORT` (default 5432) in `.env`. Set `SEED_DEMO_DATA=false` for any deployment that must not have the demo accounts.

### Local Python, database in Docker

Requires Python 3.11+ and Docker (for PostgreSQL).

```bash
# 1. Database
docker compose up -d db             # PostgreSQL 16 on 127.0.0.1:5432 only (set POSTGRES_PORT to change)

# 2. Python environment
python -m venv .venv
source .venv/bin/activate           # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 3. Configuration
cp .env.example .env                # Windows: copy .env.example .env
# then set SECRET_KEY, APP_TIMEZONE, and GROQ_API_KEY to enable BRD parsing

# 4. Schema + demo data (runs `alembic upgrade head` for you)
python seed.py

# 5. Run
uvicorn app.main:app --reload
```

Open http://localhost:8000.

### Demo accounts

| Role | Email | Password |
|---|---|---|
| Admin | `admin@example.com` | `admin123` |
| Manager | `manager@example.com` | `manager123` |
| Workforce | `user1@example.com` … `user4@example.com` | `user123` |

The seed creates the project **E-Commerce Platform Revamp**, managed by Maya Thompson, with four workforce members and six tasks across all three columns. One task is overdue, one is due tomorrow, one DevOps task is unassigned (nobody on the team does DevOps), and there are a few comments. Run `python seed.py --reset` to wipe every row and start again.

---

## Roles

| Capability | Admin | Manager | Workforce |
|---|:-:|:-:|:-:|
| Skill categories (`/settings`): create, edit, deactivate, delete | ✓ | | |
| Create manager accounts, activate/deactivate anyone (`/admin/people`) | ✓ | | |
| Create, edit and delete projects; assign managers | ✓ | | |
| See projects | all | assigned | member of |
| Add workforce members, set category and ★ rating | ✓ | own projects | |
| Upload BRDs, re-assign, create/edit/delete tasks, override assignees | ✓ | own projects | |
| Analytics (dashboard + project tab, `/api/projects/{id}/analytics`) | ✓ | own projects | |
| See tasks | all | all in project | **only their own** |
| Move a task (drag or status buttons) | ✓ | ✓ | own tasks |
| Comment | ✓ | ✓ | own tasks |

Admins hold every manager capability on every project. A workforce member's skill category and rating are stored **per project** (`ProjectMember`), so the same person can be a 5★ Backend engineer on one project and a 3★ DevOps engineer on another. Every rating is also added to the person's [account rating history](#account-rating-averages).

Authentication uses a signed session cookie (Starlette `SessionMiddleware`, `SameSite=Lax`). Every state-changing request also needs a CSRF token, sent as the `X-CSRF-Token` header by HTMX or as a hidden form field. Unauthenticated page requests redirect to `/login?next=…`. HTMX requests get an `HX-Redirect` instead. Errors become a flash message on full pages, or a toast for HTMX requests (`HX-Reswap: none` plus a `showToast` trigger), so an error never replaces page content. Failed logins are limited per client IP and email, and per client IP across all emails, which stops one password being tried against many accounts.

---

## How it works

### BRD → tasks (`app/services/brd_parser.py`, `app/services/groq_service.py`)

1. Text is extracted from `.pdf` (PyMuPDF), `.docx` (python-docx, including tables) or `.txt`. Scanned or encrypted PDFs, empty files and unsupported types are rejected with a readable reason.
2. The text (truncated to `BRD_MAX_CHARS`) is sent to Groq in **JSON mode**. The system prompt lists the **currently active** skill categories with their descriptions from Settings, so the model knows what work belongs where (design vs build vs test). It asks for one kind of work per task, so a feature that needs design, build and testing becomes three tasks in three categories. Category descriptions therefore steer the split: keep them specific.
3. Every returned task is validated with Pydantic (`GeneratedTask`): category must match an active category (case-insensitive), complexity is clamped to 1–5, hours to 0.5–400, days to 1–365. Typographic hyphens and no-break spaces some models emit are turned into plain `-` and spaces, so search matches what people type. If anything is invalid, the errors are sent back to the model and it retries (`GROQ_MAX_ATTEMPTS`, default 3). If attempts run out, the valid tasks are kept and the rest reported as skipped.
4. Each task gets `due_date = upload date + suggested_days_to_complete`, which managers can edit. Unless the manager unticks the option, the new tasks go straight to the assignment engine.
5. The upload is recorded as a `Document` and committed as **processing** before the AI call, which then runs with no database connection held. The same file can't be uploaded again while it is processing, so a browser retry can't create the tasks twice.
6. The whole AI job, retries included, stops after `GROQ_TOTAL_SECONDS` (default 100). Network errors and 5xx replies are retried within that budget. A reply cut off at `GROQ_MAX_COMPLETION_TOKENS` fails at once, asking the user to split the document.
7. Failures (no API key, rate limit, bad output, time limit) keep the extracted text, so the document can be retried with one click. So can a run interrupted by a crash or restart: a document still "processing" after the time budget plus 2 minutes counts as failed.

### Assignment engine (`app/services/assigner.py`)

For each task, hardest first:

1. **Candidates**: active workforce members on the project whose skill category matches the task's. A member's rating is their project rating or, if this project hasn't rated them yet, their [account average](#account-rating-averages) for that category, rounded half up. Members with neither are skipped.
2. **Skill**: keep those rated **≥** the task's complexity. If nobody qualifies, fall back to the highest-rated member(s) in that category (counted as a *stretch* assignment).
3. **Workload**: pick the candidate with the fewest estimated hours in To Do + In Progress, **across all projects**.
4. **Ties**: smallest rating surplus (keeps experts free for hard work), then lowest user id.

Workload is updated as each task is placed, so a batch spreads out. **Re-assign tasks** re-runs the engine on unassigned tasks and on auto-assigned To Do tasks. Manual overrides and work in progress are never moved.

### Account rating averages (`app/services/skills.py`)

Each account keeps a rating history, so a person's track record follows them to new projects:

- **Stored:** `SkillRatingRecord` holds one row per person per project, with the latest category and ★ rating that project gave them. It is written whenever a manager sets or changes a project rating. If the category changes, the project's single row moves with it. Clearing the rating ("Account avg" in the Team table) removes that project's row.
- **Kept after they leave:** removing someone from a project keeps the row. Deleting the project keeps it too; `project_id` becomes empty.
- **Averages:** the account average per category is the mean of those rows. It shows in the project Team table ("Account avg 4.5★ · 2") and on the admin People page.
- **Joining a new project:** typing an existing email in **Add a workforce member** shows that person's averages. If they have history in the chosen category, the rating defaults to **Account avg**. That leaves the project rating empty, and the person is matched on the live average until a manager picks a star rating. Only real project ratings are added to the history, so an average never feeds back into itself. With no history in the category, a rating is required.
- **Auto-assignment fallback:** members without a project rating are matched on the rounded account average (4.5 → 5★). The re-assign summary counts these matches, and the task window, cards, task form and workload chart mark them "account avg". The analytics skill-match rate uses the same effective rating.

Migration `0002` creates the table and backfills it from existing project ratings. A category with rating history can't be deleted (deactivate it instead), so averages are never lost by accident.

### Board and comments

- Dragging a card fires `PATCH /tasks/{id}/status` (via `htmx.ajax`) with the new status and column order. The server re-renders the card (so the due badge updates, e.g. Overdue → Done) and fires `analyticsRefresh`. If the move is rejected, the board reloads to its true state.
- Due badges: **red Overdue** (past due, not done), **amber Due soon** (within 48 h), muted otherwise, green once done.
- Filters: All Tasks / My Tasks / Overdue Only. Workforce members only ever see their own tasks.
- A posted comment is appended to the thread. Out-of-band swaps update the card's comment badge and the modal counter. The open thread also polls every 10 s.
- Edits from the modal, BRD uploads and re-assignments fire a `taskChanged` event; the board, "My tasks" list and charts each listen for it and refresh themselves.

### Analytics (`GET /api/projects/{id}/analytics`)

Returns the `ProjectAnalytics` schema (`app/schemas.py`):

- **KPIs**: total, open and done hours; overdue and due-soon counts; unassigned count; skill-match rate (share of assigned tasks whose assignee's ★ ≥ the task's complexity; project rating, else account average).
- **Workload**: hours per member, split by To Do / In Progress / Done, with rating and category. Drawn as a horizontal stacked bar.
- **Categories**: task count and hours per skill category. Drawn as a doughnut with a Hours/Tasks toggle and a labelled legend.

Status colours form a single ordinal blue ramp. Category colours come from a categorical palette checked for colour-blind separation. Every chart has text labels or a table view, so no meaning depends on colour alone.

---

## Configuration

All settings are environment variables (or `.env`). See [.env.example](.env.example).

| Variable | Default | Notes |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg://nexus:nexus@localhost:5432/nexus_board` | Any SQLAlchemy URL; SQLite also works for quick local runs |
| `SECRET_KEY` | — | **Required in production** (≥ 32 chars; the app refuses to start otherwise). Empty, a placeholder or too short elsewhere: a random key is used, so cookies can't be forged but everyone is signed out on restart |
| `ENVIRONMENT` | `development` | `production` disables `/docs` and hides the demo-account hint |
| `APP_TIMEZONE` | `UTC` | The team's IANA time zone (e.g. `Asia/Dhaka`). Decides when "today" starts for due dates, overdue and due-soon |
| `SESSION_HTTPS_ONLY` | `false` | Set `true` behind HTTPS |
| `GROQ_API_KEY` | — | BRD parsing shows a clear error until set |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | Any chat model your key can use that supports JSON mode. Groq retires models; if uploads fail with "no model", pick a current one in the Groq console |
| `GROQ_MAX_ATTEMPTS` | `3` | Attempts per BRD (invalid output, network errors) |
| `GROQ_TOTAL_SECONDS` | `100` | Hard limit for one BRD, retries included. Keep your proxy's read timeout above it |
| `GROQ_MAX_COMPLETION_TOKENS` | `16384` | Longest AI reply; bigger task lists fail with a "split the document" message |
| `BRD_MAX_CHARS` | `20000` | Keeps requests within Groq token-per-minute limits |
| `MAX_UPLOAD_MB` | `10` | |
| `LOGIN_MAX_ATTEMPTS` / `LOGIN_MAX_ATTEMPTS_PER_IP` / `LOGIN_WINDOW_SECONDS` | `10` / `50` / `900` | Failed logins allowed per IP + email, and per IP across all emails, within the window |

---

## Project layout

```
app/
  main.py               FastAPI app, middleware, 401/403/404/422/500 handlers, /healthz
  config.py             Settings (pydantic-settings)
  database.py           Engine, session, Base (with constraint naming convention)
  models.py             User, Project, ProjectMember, SkillCategory, Document, Task, TaskComment
  auth.py               bcrypt hashing, sessions, CSRF, login throttle, RBAC dependencies
  schemas.py            Groq output, analytics payload and form models
  templating.py         Jinja2 environment, filters, render helper
  services/
    brd_parser.py       PDF / DOCX / TXT extraction
    groq_service.py     Groq call, category injection, validation and retries
    assigner.py         Skill + workload assignment engine
    skills.py           Account rating history and per-category averages
    analytics.py        Analytics aggregation
    board.py            Kanban queries and filters
  routers/              auth, admin, projects, tasks, analytics
  templates/            base, login, dashboard, project_board, settings, people, error
    partials/           task_card, task_modal, task_form, comment_list, workforce_list, kanban_board, ...
  static/               css/app.css, js/app.js
alembic/                Migrations (0001 schema + default categories, 0002 account rating history, 0003 document processing status)
tests/                  pytest suite
seed.py                 Migrate + demo data
```

---

## Tests

```bash
pip install -r requirements-dev.txt
pytest                                   # SQLite, ~35 s
TEST_DATABASE_URL=postgresql+psycopg://nexus:nexus@localhost:5432/nexus_test pytest   # against PostgreSQL
```

101 tests cover the assignment rules, account rating averages and suggestions, the Groq retry and validation loop (with a fake client), PDF/DOCX/TXT parsing, RBAC for every role, CSRF, login throttling (including password spraying), session-secret handling, open-redirect protection, the team time zone, the AI time budget and token cap, duplicate-upload protection, Kanban moves, comments and their counters, task CRUD, analytics numbers, BRD upload success and failure paths, and that every page renders for every role. The PostgreSQL target needs an empty database: tests drop and recreate all tables.

## Migrations

```bash
alembic upgrade head                         # apply
alembic revision --autogenerate -m "..."     # after changing app/models.py
alembic check                                # fails if models and migrations have drifted
```

---

## Production notes

- Set a strong `SECRET_KEY`, `ENVIRONMENT=production`, `SESSION_HTTPS_ONLY=true` and `APP_TIMEZONE`, and run behind a TLS-terminating proxy, e.g. `uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --workers 4`.
- Set the proxy's read timeout above `GROQ_TOTAL_SECONDS`, e.g. `proxy_read_timeout 130s;` in nginx, so a BRD upload isn't cut off while the AI works.
- The failed-login throttle is in-process. With several workers, each keeps its own counter; move it to a shared store (e.g. Redis) if that matters to you.
- BRD generation runs inside the request (usually 5–30 s, never more than `GROQ_TOTAL_SECONDS`) on FastAPI's threadpool, without holding a database connection. For heavy use, move it to a job queue and poll the document status.
- Front-end libraries load from jsDelivr with pinned versions. If your policy requires it, add SRI hashes or vendor them under `app/static/`.
- Passwords are hashed with `bcrypt` directly (cost 12). Hashes made earlier through passlib are standard bcrypt and keep working.
- Charts use light mode only.
