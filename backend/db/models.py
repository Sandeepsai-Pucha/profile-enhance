"""
db/models.py
────────────
Imports every table so Base.metadata is complete before create_all() and
before the first query (relationships between modules are resolved by name).

Add a module's models here when you create a new module with tables.
"""

from modules.auth.models import User
from modules.jobs.models import JobDescription, SkillCategory
from modules.matching.models import MatchRun
from modules.talent.models import Candidate, CandidateProfile, FailedParse

__all__ = [
    "Candidate",
    "CandidateProfile",
    "FailedParse",
    "JobDescription",
    "MatchRun",
    "SkillCategory",
    "User",
]
