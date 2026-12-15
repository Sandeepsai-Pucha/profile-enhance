"""
modules/auth/models.py
──────────────────────
User: populated via Google OAuth.
"""

from sqlalchemy import Column, Integer, String, Text, DateTime, ForeignKey, Float, Boolean, JSON, UniqueConstraint
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from db.session import Base


# ─────────────────────────────────────────────────────────────
# 1. USER  (populated via Google OAuth)
# ─────────────────────────────────────────────────────────────
class User(Base):
    __tablename__ = "users"

    id            = Column(Integer, primary_key=True, index=True)
    google_id     = Column(String(128), unique=True, nullable=False)
    email         = Column(String(256), unique=True, nullable=False)
    name          = Column(String(256))
    avatar_url    = Column(Text)
    access_token  = Column(Text)   # Google OAuth token — used to call Drive API
    refresh_token = Column(Text)
    created_at    = Column(DateTime(timezone=True), server_default=func.now())
    # When the background auto-indexer last synced this user's Drive streams
    # (see services/auto_indexing_service.py) — persisted so restarts don't
    # reset the interval.
    last_auto_indexed_at = Column(DateTime(timezone=True), nullable=True)

    job_descriptions   = relationship("JobDescription", back_populates="uploaded_by_user")
    candidate_profiles = relationship("CandidateProfile", back_populates="user")
