"""
modules/talent/models.py
────────────────────────
The talent pool built by the Indexing Pipeline:
  - Candidate        (one per person — groups their resumes)
  - CandidateProfile (one per resume — PageIndex tree for vector-less RAG)
  - FailedParse      (resumes that exhausted all retries)
"""

from sqlalchemy import Column, Integer, String, Text, DateTime, ForeignKey, Float, Boolean, JSON, UniqueConstraint
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from db.session import Base


# ─────────────────────────────────────────────────────────────
# 3a. CANDIDATE  (one row per real person, per recruiter account)
# ─────────────────────────────────────────────────────────────
class Candidate(Base):
    """
    A person. Each of their resumes (Frontend / Backend / Full Stack ...) is
    a separate CandidateProfile linked here — profiles are never merged.

    identity_key is derived from the parsed resume (see
    services/candidate_identity.py): "email:<normalised email>", else
    "phone:<last 10 digits>", else "file:<source_file_id>" (no reliable
    identity → the profile stays its own candidate; never merged on name).
    """
    __tablename__ = "candidates"
    __table_args__ = (UniqueConstraint("user_id", "identity_key", name="uq_candidate_identity"),)

    id           = Column(Integer, primary_key=True, index=True)
    user_id      = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    identity_key = Column(String(320), nullable=False)
    name         = Column(String(256))
    email        = Column(String(256))
    phone        = Column(String(64))
    created_at   = Column(DateTime(timezone=True), server_default=func.now())
    updated_at   = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    profiles = relationship("CandidateProfile", back_populates="candidate")

# ─────────────────────────────────────────────────────────────
# 3b. CANDIDATE PROFILE  (Indexing Pipeline output — PageIndex tree)
# ─────────────────────────────────────────────────────────────
class CandidateProfile(Base):
    """
    Persisted resume index built by the Indexing Pipeline.
    Stores the hierarchical PageIndex tree as JSON + a flat BM25 corpus string.

    The Matching Pipeline:
      1. Loads all profiles for the user
      2. BM25 pre-filters to top-K candidates
      3. Feeds page_index tree into LLM for deep matching
    """
    __tablename__ = "candidate_profiles"

    id              = Column(Integer, primary_key=True, index=True)
    source_file_id  = Column(String(256), nullable=False, index=True)   # "local-0", drive file id, etc.
    file_name       = Column(String(512), nullable=False)
    user_id         = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    # PageIndex tree — full structured resume representation
    page_index      = Column(JSON, nullable=False, default=dict)

    # BM25 corpus — flattened text for BM25 pre-filtering
    bm25_corpus     = Column(Text, nullable=False, default="")

    # Fast-access metadata (extracted from page_index for SQL queries)
    candidate_name  = Column(String(256))
    current_role    = Column(String(256))
    experience_years = Column(Float, default=0.0)
    skills          = Column(JSON, default=list)   # flat skill list for quick display

    # Stream classification: "Digital" | "QA" | "Salesforce" | None
    stream          = Column(String(32), nullable=True, index=True)

    # sha256 of cleaned resume text + parser version — lets re-indexing skip
    # the AI call for unchanged/duplicate resumes (see indexing_service.py)
    content_hash    = Column(String(64), nullable=True, index=True)

    # Drive's modifiedTime for the file when it was last indexed (RFC 3339
    # string, as Drive returns it). Incremental indexing re-indexes a Drive
    # file only when this differs from the current value. NULL for local
    # uploads and for rows indexed before this column existed.
    drive_modified_time = Column(String(64), nullable=True)

    # The person this resume belongs to — several profiles (one per resume,
    # e.g. Frontend / Backend / Full Stack) can share one candidate.
    candidate_id    = Column(Integer, ForeignKey("candidates.id", ondelete="SET NULL"), nullable=True, index=True)
    # Role this resume targets (parsed current_role, else the file name)
    profile_role    = Column(String(256), nullable=True)

    indexed_at      = Column(DateTime(timezone=True), default=func.now(), onupdate=func.now())

    user      = relationship("User", back_populates="candidate_profiles")
    candidate = relationship("Candidate", back_populates="profiles")

# ─────────────────────────────────────────────────────────────
# 5. FAILED PARSE  (resumes that exhausted all retries — not dropped)
# ─────────────────────────────────────────────────────────────
class FailedParse(Base):
    """
    A resume that failed to parse after all retries were exhausted (e.g.
    Groq rate-limit retries, or an unparseable AI response). Kept here
    instead of being silently dropped so it's visible and can be
    reprocessed later (see indexing_service.reprocess_failed_parses()).

    Cleared automatically the next time this source_file_id parses
    successfully (see indexing_service._upsert()).
    """
    __tablename__ = "failed_parses"

    id             = Column(Integer, primary_key=True, index=True)
    source_file_id = Column(String(256), nullable=False, index=True)
    file_name      = Column(String(512), nullable=False)
    user_id        = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    stream         = Column(String(32), nullable=True)
    error          = Column(Text, nullable=False)
    attempts       = Column(Integer, default=1)
    failed_at      = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
