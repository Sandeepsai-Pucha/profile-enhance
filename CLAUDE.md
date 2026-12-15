# Skillify — Claude Code Reference

AI-powered resume matching platform. Candidates are **never stored in the DB** — all resume processing is ephemeral (in-memory per pipeline run).

---

## Project Structure

```
skillify/
├── backend/               FastAPI backend (run from here: uvicorn main:app --reload --port 8000)
│   ├── main.py            App, CORS, router mounting, startup, /home endpoint
│   ├── db/                session.py (engine, Base, get_db) · models.py (every table) · migrations.py (startup migrations)
│   ├── shared/            schemas.py (API contracts) · bm25.py · resume_text.py · resume_chunking.py
│   ├── flows/             ★ Matching flow policies: candidate pool + default weights (INTERNAL today)
│   ├── integrations/      Thin clients: ai/ (claude, groq, ollama, gemini + provider.py), google_drive.py, local_storage.py
│   ├── modules/           One folder per business area: models.py, router.py and its logic
│   │   ├── auth/          Google OAuth2, JWT, /auth/*; User table
│   │   ├── jobs/          JD CRUD + AI parsing, near-duplicate check, weights; JobDescription
│   │   ├── talent/        Candidate, CandidateProfile, FailedParse; candidate identity (multi-profile)
│   │   ├── indexing/      Indexing Pipeline (Drive/local → PageIndex) + background auto-indexer
│   │   ├── matching/      POST /pipeline/run (service.py), scoring.py, profile_selection.py, match runs
│   │   ├── resume_format/ Resume formatter + DOCX generator
│   │   ├── interviews/    Interview scheduling
│   │   └── email/         Email match reports
│   └── legacy/            Old routers not mounted by main.py (they import a removed MatchResult model)
└── frontend/              React 18 + TypeScript + Vite + Tailwind CSS
    ├── src/
    │   ├── App.tsx          Routes: /app/home, /app/dashboard, /app/jobs, /app/pipeline
    │   ├── pages/
    │   │   ├── LoginPage.tsx        Google OAuth sign-in landing
    │   │   ├── AuthCallbackPage.tsx Handles ?token= redirect from backend
    │   │   ├── HomePage.tsx         JD upload (file/text) + recent JDs
    │   │   ├── DashboardPage.tsx    Stats + quick actions
    │   │   ├── JobsPage.tsx         JD list with expandable cards
    │   │   └── PipelinePage.tsx     Pipeline config, progress, and results
    │   ├── components/
    │   │   ├── Layout.tsx              Sidebar nav + idle-timeout wrapper
    │   │   ├── BackButton.tsx          Reusable back-arrow navigation
    │   │   ├── CandidateResultCard.tsx Full candidate result: score, skills, questions
    │   │   └── IdleWarningModal.tsx    Auto sign-out warning (13 min idle → 2 min countdown)
    │   ├── hooks/
    │   │   └── useIdleTimeout.ts   Tracks mouse/key/scroll activity
    │   ├── services/api.ts         Axios client + all API calls
    │   ├── context/AuthContext.tsx JWT storage, user state, login/logout
    │   └── types.ts                TypeScript types mirroring backend schemas
    └── .env                        VITE_API_URL, VITE_GOOGLE_CLIENT_ID, VITE_DEFAULT_DRIVE_FOLDER_ID
```

---

## Tech Stack

| Layer | Technology |
|---|---|
| Backend | Python 3.11+, FastAPI, SQLAlchemy, Pydantic v2 |
| AI | Google Gemini (`gemini-1.5-flash`) — free tier, no credit card |
| Auth | Google OAuth 2.0 → JWT (HS256) |
| Drive | Google Drive API v3 (reads PDF/DOCX/TXT resumes) |
| DB | PostgreSQL (prod) / SQLite (dev) — auto-migrated on startup |
| Frontend | React 18, TypeScript, Vite 5, Tailwind CSS 3.4 |
| State | TanStack React Query v5 |
| Color Palette | Deep Tech Blue + Neon Cyan: `#1E3A8A` primary, `#0EA5E9` secondary, `#22D3EE` accent, `#0F172A` dark sidebar |

---

## Key Architecture Decisions

### Ephemeral Pipeline (No Candidate Storage)
Resumes are fetched from Google Drive, parsed in-memory, matched, and the results returned — **nothing is written to the DB**. Only `User` and `JobDescription` rows are persisted.

### Pipeline Flow (`POST /pipeline/run`)
1. Load JD from DB
2. Fetch resume files from user's Google Drive (PDF/DOCX/TXT)
3. Parse each resume with Claude AI → `ParsedResume`
4. Match each resume against JD → `match_score` (0–100)
5. Filter by `min_score` threshold (default 40%)
6. Safety fallback: if 0 pass threshold, return best available with a warning
7. Generate improvement suggestions for top-N candidates
8. Generate interview questions (8 per candidate: 3 Technical, 2 Gap, 2 Behavioural, 1 Situational)
9. Generate executive summary → return `PipelineResponse`

Parallel processing: `ThreadPoolExecutor(max_workers=5)` for steps 3–4.

### Matching Logic (`ai_service.py → match_resume_to_jd`)
Weighted scoring sent to Claude:
- 40% required skills coverage
- 25% responsibilities / domain alignment
- 20% experience years fit
- 15% education + overall profile

**Semantic matching is explicit in the prompt**: React = React.js = ReactJS, Node = Node.js, JS = JavaScript, etc.

Scoring guide enforced in prompt:
- 80–100: Excellent fit (meets 80%+ skills)
- 60–79: Good fit (meets 60–79%)
- 40–59: Partial fit (~50%)
- 20–39: Weak fit (significant gaps)
- 0–19: Poor fit

`jd_raw_text` is passed as fallback context if the structured `required_skills` list is thin.

### Google OAuth Flow
1. Frontend → `GET /auth/google` → Google consent
2. Google → `GET /auth/callback?code=...` (backend)
3. Backend exchanges code, upserts User, issues JWT
4. Backend → `RedirectResponse` to `{FRONTEND_URL}/auth/callback?token={jwt}`
5. Frontend stores JWT, navigates to `/app/home`

### Idle Timeout
- Warn after 13 minutes of inactivity (`IdleWarningModal` with 2-min countdown)
- Auto sign-out at 15 minutes
- Activity events tracked: `mousemove`, `mousedown`, `keydown`, `touchstart`, `scroll`, `click`

### Vite Dev Config (Windows)
- `watch: { usePolling: true, interval: 100 }` — required for Windows HMR
- All proxy targets use `127.0.0.1` not `localhost` (IPv6 ECONNREFUSED fix)
- `/auth/callback` is a **frontend route** — NOT proxied to backend
- Backend `/auth/google` and `/auth/me` ARE proxied

---

## Environment Variables

### Backend (`.env`)
```
DATABASE_URL=postgresql://user:pass@localhost/skillify
GEMINI_API_KEY=AIza...          # https://aistudio.google.com/ → Get API key (free)
GOOGLE_CLIENT_ID=...apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=...
SECRET_KEY=random-jwt-secret-32-chars
FRONTEND_URL=http://localhost:5173
```

### Frontend (`.env`)
```
VITE_API_URL=http://localhost:8000
VITE_GOOGLE_CLIENT_ID=...apps.googleusercontent.com
VITE_DEFAULT_DRIVE_FOLDER_ID=1_E6X-vfQ3DDWCIGMrex9XxNntJ8v9y3E
```

---

## Running Locally

```bash
# Backend
cd backend
pip install -r requirements.txt
uvicorn main:app --reload --port 8000

# Frontend
cd frontend
npm install
npm run dev          # runs: vite --force
```

---

## Database Migration
`db/migrations.py::run_startup_migrations()` runs on startup: `create_all()` for new tables (e.g. `match_runs`), then idempotent `ALTER TABLE ... ADD COLUMN` steps for columns added to existing tables. No migration tool required for additive changes.

---

## Common Issues & Fixes

| Problem | Cause | Fix |
|---|---|---|
| Pipeline returns 0 candidates | AI scoring too strict / semantic mismatch | Fixed: calibrated scoring guide + semantic rules + raw JD fallback + safety fallback showing best results |
| OAuth redirect loop | `/auth/callback` being proxied to backend | Fixed: split proxy — only `/auth/google` and `/auth/me` are proxied |
| ECONNREFUSED `::1:8000` | Vite resolved `localhost` to IPv6 | Fixed: all proxy targets use `127.0.0.1` |
| HMR not refreshing on Windows | Node file watcher misses saves | Fixed: `usePolling: true, interval: 100` in vite.config.ts |
| Backend returns JSON instead of redirecting after OAuth | Old code returned `{access_token, token_type}` | Fixed: now `RedirectResponse` to frontend callback URL |

---

## Adding New Features

### New Backend Endpoint
1. Add the route to the owning module's `modules/<area>/router.py`; keep logic in a service file next to it
2. Add Pydantic schema in `shared/schemas.py`
3. If new DB columns needed, add to the module's `models.py` AND add an `ALTER` step in `db/migrations.py`
4. Add proxy entry in `frontend/vite.config.ts` if needed

### New Module
1. Create `modules/<area>/` with `__init__.py`, `models.py` (if it has tables), `router.py`
2. Import its models in `db/models.py` and mount its router in `main.py`
3. Dependencies point one way: `main → modules → flows / integrations / shared → db`. A module never imports another module's router.

### New Matching Flow (e.g. EXTERNAL for HR)
1. Write a `FlowPolicy` in `flows/` (`candidate_query()` = which profiles a JD is matched against)
2. Register it in `flows/registry.py` (`get_policy`, `AVAILABLE_FLOWS`)
3. Clients pick it with `"flow": "<NAME>"` in `POST /pipeline/run`. Nothing else changes.

### New Frontend Page
1. Create `src/pages/NewPage.tsx`
2. Add route in `App.tsx` under the `<Layout>` route
3. Add nav item in `Layout.tsx` `NAV_ITEMS` array
4. Add `<BackButton to="/app/..." label="Back to ..." />` at the top of the page
5. Use color palette: primary buttons `bg-blue-900 hover:bg-blue-950`, accents `cyan-400`, secondary text `sky-500`

### New AI Function
1. Add the function to every provider in `integrations/ai/` (`claude_provider.py`, `groq_provider.py`, `ollama_provider.py`, `gemini_provider.py`) with the same signature
2. Follow pattern: `_call_claude(prompt)` → `_parse_json(raw, fallback)` → validate/default fields
3. Always include a `try/except` that returns the fallback value
4. Get it through `integrations/ai/provider.py` (`resume_ai().your_function`), e.g. in `modules/matching/service.py`

### Match Runs
Every `POST /pipeline/run` is recorded in `match_runs`: JD, flow, options (streams / top_n / min_score), weights used, AI provider, counts, top profile IDs + scores, errors, duration, status (`RUNNING` → `COMPLETED` / `FAILED`). Candidate details are **not** stored — results stay ephemeral. Read them with `GET /pipeline/runs?jd_id=` and `GET /pipeline/runs/{id}`; the run response carries `run_id`.

### Per-flow Default Weights
`INTERNAL_SCORING_WEIGHTS={"skills": 60, "experience": 20, "nice_to_have": 15, "education": 5}` in `backend/.env` (must sum to 100) sets the weights new JDs start with. Unset = 55 / 25 / 15 / 5.

---

## Google Drive Resume Fetching
- Fetches files with mimeType `application/pdf`, `application/vnd.openxmlformats...docx`, `text/plain`
- Searches within `drive_folder_id` if provided, else entire Drive
- Default folder ID is set via `VITE_DEFAULT_DRIVE_FOLDER_ID` env var
- After JD upload, the pipeline page is pre-filled with the default folder

## File Size / Type Limits (JD Upload)
- Max size: 10 MB
- Accepted: `.pdf`, `.docx`, `.txt`
- Error codes: 413 (too large), 415 (unsupported type), 422 (empty), 502 (AI parse fail)
