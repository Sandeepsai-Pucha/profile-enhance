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
from sqlalchemy.orm import Session
import os

import db.models  # noqa: F401 - register every table before the first query
from db.migrations import run_startup_migrations
from db.session import get_db
from modules.auth.router import router as auth_router, get_current_user
from modules.email import router as email
from modules.indexing import router as indexing
from modules.indexing.auto_indexer import start_auto_indexer, stop_auto_indexer
from modules.interviews import router as interviews
from modules.jobs import router as jobs
from modules.jobs.models import JobDescription
from modules.matching import router as pipeline
from modules.resume_format import router as resume_format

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



@app.on_event("startup")
def on_startup():
    run_startup_migrations()
    start_auto_indexer()


@app.on_event("shutdown")
def on_shutdown():
    stop_auto_indexer()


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
