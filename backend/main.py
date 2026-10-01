"""
main.py
────────
FastAPI application entry point.

Run with:
  uvicorn main:app --reload --port 8000
"""

from dotenv import load_dotenv
load_dotenv()  # must run before any module that reads os.getenv() at import time

from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text, inspect
from sqlalchemy.orm import Session
import os

from database import engine, Base, get_db
from routers.auth import router as auth_router
from routers import jobs
from routers import pipeline
from routers import email
from routers import indexing
from routers import interviews
from routers import resume_format
from routers.auth import get_current_user

FRONTEND_URL  = os.getenv("FRONTEND_URL", "http://localhost:5173")
IS_PRODUCTION = os.getenv("APP_ENV", "development").lower() == "production"

# ── FastAPI app ───────────────────────────────────────────────
# Interactive API docs are disabled in production (they map every endpoint
# for anyone who finds the URL).
app = FastAPI(
    title       = "Skillify API",
    description = "AI-Based JD Parsing & Resume Matching Pipeline",
    version     = "2.0.0",
    docs_url    = None if IS_PRODUCTION else "/docs",
    redoc_url   = None if IS_PRODUCTION else "/redoc",
    openapi_url = None if IS_PRODUCTION else "/openapi.json",
)

# ── CORS ─────────────────────────────────────────────────────
_cors_origins = [FRONTEND_URL] if IS_PRODUCTION else [
    FRONTEND_URL, "http://localhost:5173", "http://localhost:3000",
]
app.add_middleware(
    CORSMiddleware,
    allow_origins     = _cors_origins,
    allow_credentials = True,
    allow_methods     = ["*"],
    allow_headers     = ["*"],
)


app.include_router(auth_router)        # /auth/*
app.include_router(jobs.router)        # /jobs/*
app.include_router(pipeline.router)    # /pipeline/*
app.include_router(email.router)       # /email/*
app.include_router(indexing.router)    # /indexing/*
app.include_router(interviews.router)  # /interviews/*
app.include_router(resume_format.router)  # /resume-format/*



def _migrate_jd_columns():
    """
    Add new columns to job_descriptions if they don't exist yet.
    Safe to run on every startup (idempotent).
    Works for both SQLite (dev) and PostgreSQL (prod).
    """
    new_columns = [
        ("nice_to_have_skills", "TEXT"),
        ("education_required",  "VARCHAR(512)"),
        ("employment_type",     "VARCHAR(64)"),
        ("location",            "VARCHAR(256)"),
        ("responsibilities",    "TEXT"),
        ("benefits",            "TEXT"),
        ("salary_range",        "VARCHAR(128)"),
        ("jd_summary",          "TEXT"),
        ("weight_skills",       "FLOAT DEFAULT 55.0"),
        ("weight_experience",   "FLOAT DEFAULT 25.0"),
        ("weight_nice_to_have", "FLOAT DEFAULT 15.0"),
        ("weight_education",    "FLOAT DEFAULT 5.0"),
    ]
    inspector     = inspect(engine)
    existing_cols = {c["name"] for c in inspector.get_columns("job_descriptions")}

    with engine.connect() as conn:
        for col_name, col_type in new_columns:
            if col_name not in existing_cols:
                conn.execute(text(
                    f"ALTER TABLE job_descriptions ADD COLUMN {col_name} {col_type}"
                ))
                conn.commit()
                print(f"  [Migrate] Added column: job_descriptions.{col_name}")


def _migrate_candidate_profiles():
    """
    Add candidate_profiles table columns if they don't exist.
    Safe to run on every startup (idempotent).
    """
    inspector = inspect(engine)
    tables = inspector.get_table_names()

    if "candidate_profiles" not in tables:
        # Table will be created by create_all — nothing to migrate
        return

    existing_cols = {c["name"] for c in inspector.get_columns("candidate_profiles")}
    new_columns = [
        ("source_file_id",   "VARCHAR(256)"),
        ("file_name",        "VARCHAR(512)"),
        ("user_id",          "INTEGER"),
        ("page_index",       "TEXT"),
        ("bm25_corpus",      "TEXT"),
        ("candidate_name",   "VARCHAR(256)"),
        ("current_role",     "VARCHAR(256)"),
        ("experience_years", "FLOAT"),
        ("skills",           "TEXT"),
        ("indexed_at",       "TIMESTAMP"),
        ("stream",           "VARCHAR(32)"),
        ("content_hash",     "VARCHAR(64)"),
    ]
    with engine.connect() as conn:
        for col_name, col_type in new_columns:
            if col_name not in existing_cols:
                conn.execute(text(
                    f"ALTER TABLE candidate_profiles ADD COLUMN {col_name} {col_type}"
                ))
                conn.commit()
                print(f"  [Migrate] Added column: candidate_profiles.{col_name}")


@app.on_event("startup")
def on_startup():
    Base.metadata.create_all(bind=engine)
    try:
        _migrate_jd_columns()
    except Exception as e:
        print(f"[Migrate] Column migration warning (safe to ignore if tables are fresh): {e}")
    try:
        _migrate_candidate_profiles()
    except Exception as e:
        print(f"[Migrate] CandidateProfile migration warning: {e}")


# ── Health check ──────────────────────────────────────────────
@app.get("/", tags=["Health"])
def health_check():
    return {"status": "ok", "app": "Skillify API v2.0"}


# ── Home (protected) ─────────────────────────────────────────
@app.get("/home", tags=["Home"])
def home(
    current_user = Depends(get_current_user),
    db: Session  = Depends(get_db),
):
    """
    Protected home endpoint.
    Returns logged-in user info + 5 most recent JDs.
    """
    from models import JobDescription
    recent_jds = (
        db.query(JobDescription)
        .filter(JobDescription.uploaded_by == current_user.id)
        .order_by(JobDescription.created_at.desc())
        .limit(5)
        .all()
    )
    return {
        "user": {
            "id":         current_user.id,
            "name":       current_user.name,
            "email":      current_user.email,
            "avatar_url": current_user.avatar_url,
        },
        "recent_jds": [
            {
                "id":              jd.id,
                "title":           jd.title,
                "company":         jd.company,
                "required_skills": jd.required_skills or [],
                "experience_min":  jd.experience_min,
                "experience_max":  jd.experience_max,
                "created_at":      jd.created_at.isoformat(),
            }
            for jd in recent_jds
        ],
    }


# ── Run directly ─────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
        reload_dirs=["."],
        reload_delay=0.1,
    )
