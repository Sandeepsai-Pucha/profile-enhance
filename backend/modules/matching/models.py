"""
modules/matching/models.py
──────────────────────────
MatchRun: one row per run of the Matching Pipeline.

Matching output itself stays ephemeral (the ranked candidates are returned,
not stored). A run records only what went in (JD, flow, options, weights, AI
provider) and summary numbers about what came out (counts, top profile IDs
and scores, errors, duration), so runs can be audited and compared after
weights or parsing change.
"""

from sqlalchemy import JSON, Column, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.sql import func

from db.session import Base


class MatchRunStatus:
    # Plain strings, so new statuses need no migration.
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class MatchRun(Base):
    __tablename__ = "match_runs"

    id           = Column(Integer, primary_key=True, index=True)
    user_id      = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    # Kept (with the title) when the JD is deleted, so history survives.
    jd_id        = Column(Integer, ForeignKey("job_descriptions.id", ondelete="SET NULL"), nullable=True, index=True)
    jd_title     = Column(String(256))
    flow         = Column(String(32), nullable=False, default="INTERNAL")
    status       = Column(String(20), nullable=False, default=MatchRunStatus.RUNNING)

    # ── Inputs ───────────────────────────────────────────────
    options      = Column(JSON, default=dict)    # {"streams": [...], "top_n": 5, "min_score": 40}
    weights      = Column(JSON, default=dict)    # weights actually used for scoring
    ai_provider  = Column(String(32))            # suggestions / summary provider

    # ── Outputs (summary only — candidates are not stored) ───
    profiles_total   = Column(Integer)           # profiles in the flow's pool (after stream filter)
    profiles_scored  = Column(Integer)           # after experience pre-filter + BM25
    candidates_total = Column(Integer)           # people, one best profile each
    above_threshold  = Column(Integer)
    top_results      = Column(JSON, default=list)  # [{"profile_id", "candidate_id", "score"}]
    errors           = Column(JSON, default=list)
    error            = Column(Text)              # why a FAILED run failed
    duration_secs    = Column(Float)

    started_at   = Column(DateTime(timezone=True), server_default=func.now())
    finished_at  = Column(DateTime(timezone=True), nullable=True)
