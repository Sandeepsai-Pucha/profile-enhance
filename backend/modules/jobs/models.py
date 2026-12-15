"""
modules/jobs/models.py
──────────────────────
JobDescription (AI-parsed JD fields, per-JD scoring weights) and SkillCategory.
"""

from sqlalchemy import Column, Integer, String, Text, DateTime, ForeignKey, Float, Boolean, JSON, UniqueConstraint
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from db.session import Base


# ─────────────────────────────────────────────────────────────
# 2. JOB DESCRIPTION  (rich AI-parsed data stored here)
# ─────────────────────────────────────────────────────────────
class JobDescription(Base):
    __tablename__ = "job_descriptions"

    id            = Column(Integer, primary_key=True, index=True)
    title         = Column(String(256), nullable=False)
    company       = Column(String(256))
    jd_text       = Column(Text, nullable=False)          # raw input text / extracted file text

    # ── AI-extracted structured fields ───────────────────────
    required_skills      = Column(JSON, default=list)     # ["Python", "FastAPI", ...]
    nice_to_have_skills  = Column(JSON, default=list)     # ["Docker", "Redis", ...]
    experience_min       = Column(Float, default=0)
    experience_max       = Column(Float, default=99)
    education_required   = Column(String(512))            # "Bachelor's in CS or equivalent"
    employment_type      = Column(String(64))             # "Full-time" | "Contract" | ...
    location             = Column(String(256))            # "Remote" | "Hybrid – NYC" | ...
    responsibilities     = Column(JSON, default=list)     # ["Design APIs", ...]
    benefits             = Column(JSON, default=list)     # ["Health insurance", ...]
    salary_range         = Column(String(128))            # "$120k – $150k" or null
    jd_summary           = Column(Text)                   # 2-sentence AI summary

    # ── Configurable scoring weights (must sum to 100) ───────
    # Used by services/matching_service.py::compute_match(). Defaults mirror
    # that module's built-in weights (skill coverage / experience / nice-to-
    # have / education).
    weight_skills        = Column(Float, default=55.0)
    weight_experience    = Column(Float, default=25.0)
    weight_nice_to_have  = Column(Float, default=15.0)
    weight_education     = Column(Float, default=5.0)

    uploaded_by = Column(Integer, ForeignKey("users.id"))
    created_at  = Column(DateTime(timezone=True), server_default=func.now())

    uploaded_by_user = relationship("User", back_populates="job_descriptions")

# ─────────────────────────────────────────────────────────────
# 4. SKILL CATEGORY  (taxonomy helper — optional)
# ─────────────────────────────────────────────────────────────
class SkillCategory(Base):
    __tablename__ = "skill_categories"

    id       = Column(Integer, primary_key=True, index=True)
    category = Column(String(128), nullable=False)
    skills   = Column(JSON, default=list)
    roles    = Column(JSON, default=list)
