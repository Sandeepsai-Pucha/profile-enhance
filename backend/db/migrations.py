"""
db/migrations.py
────────────────
Idempotent startup migrations (moved from main.py). create_all() creates new
tables (e.g. match_runs); these add columns that were introduced later to
tables that already exist.
"""

from sqlalchemy import inspect, text

import db.models  # noqa: F401 - register every table on Base.metadata
from db.session import Base, SessionLocal, engine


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
        ("drive_modified_time", "VARCHAR(64)"),
        ("candidate_id",     "INTEGER REFERENCES candidates(id) ON DELETE SET NULL"),
        ("profile_role",     "VARCHAR(256)"),
    ]
    with engine.connect() as conn:
        for col_name, col_type in new_columns:
            if col_name not in existing_cols:
                conn.execute(text(
                    f"ALTER TABLE candidate_profiles ADD COLUMN {col_name} {col_type}"
                ))
                conn.commit()
                print(f"  [Migrate] Added column: candidate_profiles.{col_name}")


def _migrate_users():
    """Add new users table columns if they don't exist (idempotent)."""
    is_pg = engine.dialect.name == "postgresql"
    cols = {c["name"]: c for c in inspect(engine).get_columns("users")}
    ts_type = "TIMESTAMP WITH TIME ZONE" if is_pg else "TIMESTAMP"
    new_columns = [
        ("last_auto_indexed_at", ts_type),
    ]
    with engine.connect() as conn:
        for col_name, col_type in new_columns:
            if col_name not in cols:
                conn.execute(text(f"ALTER TABLE users ADD COLUMN {col_name} {col_type}"))
                conn.commit()
                print(f"  [Migrate] Added column: users.{col_name}")
        # Early builds created last_auto_indexed_at WITHOUT a time zone, so
        # Postgres stored it in the session's local time (e.g. IST) and the
        # app read it back as UTC. Convert, reading old values as local time.
        col = cols.get("last_auto_indexed_at")
        if is_pg and col is not None and not getattr(col["type"], "timezone", False):
            conn.execute(text(
                "ALTER TABLE users ALTER COLUMN last_auto_indexed_at TYPE TIMESTAMP WITH TIME ZONE "
                "USING last_auto_indexed_at AT TIME ZONE current_setting('TimeZone')"
            ))
            conn.commit()
            print("  [Migrate] users.last_auto_indexed_at -> TIMESTAMP WITH TIME ZONE")


def _backfill_candidates():
    """Link existing profiles to Candidate rows (multi-profile support). Idempotent."""
    from modules.talent.identity import backfill_candidates
    db = SessionLocal()
    try:
        linked = backfill_candidates(db)
        if linked:
            print(f"  [Migrate] Linked {linked} profile(s) to candidates")
    finally:
        db.close()


def run_startup_migrations() -> None:
    Base.metadata.create_all(bind=engine)
    for step, label in (
        (_migrate_jd_columns, "Column migration warning (safe to ignore if tables are fresh)"),
        (_migrate_candidate_profiles, "CandidateProfile migration warning"),
        (_migrate_users, "User migration warning"),
        (_backfill_candidates, "Candidate backfill warning"),
    ):
        try:
            step()
        except Exception as e:
            print(f"[Migrate] {label}: {e}")
