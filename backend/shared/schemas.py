"""
schemas.py
──────────
Pydantic models for request validation and response serialisation.

Ephemeral models (ParsedResume, CandidateMatchResult, PipelineResponse)
are NEVER written to the DB — they live only during a pipeline run.
"""

from pydantic import BaseModel, EmailStr, Field
from typing import Optional, List, Any, Dict
from datetime import datetime


# ═══════════════════════════════════════════════════════════════
#  AUTH
# ═══════════════════════════════════════════════════════════════

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserOut(BaseModel):
    id: int
    email: EmailStr
    name: Optional[str]
    avatar_url: Optional[str]
    created_at: datetime

    model_config = {"from_attributes": True}


# ═══════════════════════════════════════════════════════════════
#  JOB DESCRIPTION  (persisted)
# ═══════════════════════════════════════════════════════════════

class JDCreate(BaseModel):
    title: str
    company: Optional[str] = None
    jd_text: str
    force: bool = False   # bypass near-duplicate warning and create anyway


class JDOut(BaseModel):
    id: int
    title: str
    company: Optional[str]
    jd_text: str
    # AI-extracted fields
    required_skills:     List[str]
    nice_to_have_skills: List[str]
    experience_min:      float
    experience_max:      float
    education_required:  Optional[str]
    employment_type:     Optional[str]
    location:            Optional[str]
    responsibilities:    List[str]
    benefits:            List[str]
    salary_range:        Optional[str]
    jd_summary:          Optional[str]
    uploaded_by:         Optional[int]
    created_at:          datetime
    # Configurable scoring weights (must sum to 100) — see matching_service.py
    weight_skills:         float = 55.0
    weight_experience:     float = 25.0
    weight_nice_to_have:   float = 15.0
    weight_education:      float = 5.0

    model_config = {"from_attributes": True}


class JDWeightsUpdate(BaseModel):
    weight_skills:       float = Field(..., ge=0, le=100)
    weight_experience:   float = Field(..., ge=0, le=100)
    weight_nice_to_have: float = Field(..., ge=0, le=100)
    weight_education:    float = Field(..., ge=0, le=100)


# ═══════════════════════════════════════════════════════════════
#  PIPELINE  (all ephemeral — never stored in DB)
# ═══════════════════════════════════════════════════════════════

class WorkHistoryItem(BaseModel):
    title:            Optional[str]
    company:          Optional[str]
    duration:         Optional[str]
    responsibilities: List[str] = []


class ParsedResume(BaseModel):
    """Structured data extracted from one resume file."""
    name:              str
    email:             Optional[str]
    phone:             Optional[str]
    current_role:      Optional[str]
    experience_years:  float
    skills:            List[str]
    education:         Optional[str]
    certifications:    List[str]
    work_history:      List[WorkHistoryItem]
    summary:           Optional[str]


class InterviewQuestion(BaseModel):
    question:   str
    category:   str   # "Technical" | "Gap" | "Behavioural" | "Situational"
    difficulty: str   # "Easy" | "Medium" | "Hard"


class AlternateProfile(BaseModel):
    """Another profile (resume) of the same candidate that was scored but not recommended."""
    profile_id:     int
    file_name:      str
    drive_file_id:  str
    profile_role:   Optional[str] = None
    match_score:    float
    matched_count:  int


class CandidateMatchResult(BaseModel):
    """Full analysis for one candidate — returned in pipeline response.
    Describes the candidate's RECOMMENDED profile; their other scored
    profiles are listed in alternate_profiles."""
    # Drive / file info
    file_name:      str
    drive_file_id:  str
    drive_file_url: str

    # Parsed resume
    parsed_resume: ParsedResume

    # Match analysis
    match_score:       float          # 0-100
    matched_skills:    List[str]
    missing_skills:    List[str]
    extra_skills:      List[str]      # candidate has these, JD didn't ask for them
    experience_match:  str            # "Under-qualified" | "Good fit" | "Over-qualified"
    ai_summary:        str

    # Transparency: why each required skill counted as matched (quoted from
    # the resume's skills list / work history), and how the score was tallied.
    skill_evidence:    Dict[str, List[str]] = {}
    score_breakdown:   Optional[Dict[str, float]] = None

    # Actionable outputs
    improvement_suggestions: List[str]
    interview_questions:     List[InterviewQuestion]

    # Multi-profile: which of the candidate's resumes this is, and the rest
    candidate_id:       Optional[int] = None
    profile_id:         Optional[int] = None
    profile_role:       Optional[str] = None
    alternate_profiles: List[AlternateProfile] = []
    selection_note:     Optional[str] = None   # set when a near-tie decided the pick


class PipelineRequest(BaseModel):
    jd_id:           int
    drive_folder_id: Optional[str] = None
    top_n:           int   = Field(5,    ge=1, le=20)
    min_score:       float = Field(40.0, ge=0, le=100)
    streams:         List[str] = []   # filter by stream(s) — empty means all indexed profiles
    flow:            str = "INTERNAL"  # matching flow (see backend/flows/); only INTERNAL exists yet


class PipelineStats(BaseModel):
    total_files_found:     int
    total_parsed:          int
    total_above_threshold: int
    processing_time_secs:  float
    total_candidates:      int = 0   # distinct people after grouping profiles


class PipelineResponse(BaseModel):
    jd:                JDOut
    top_candidates:    List[CandidateMatchResult]
    executive_summary: str
    stats:             PipelineStats
    errors:            List[str]   # per-file errors (non-fatal)
    run_id:            Optional[int] = None   # this run's match_runs row (see GET /pipeline/runs)


class MatchRunOut(BaseModel):
    """One recorded Matching Pipeline run (inputs + summary; candidates aren't stored)."""
    id:               int
    jd_id:            Optional[int]
    jd_title:         Optional[str]
    flow:             str
    status:           str
    options:          Optional[dict]
    weights:          Optional[dict]
    ai_provider:      Optional[str]
    profiles_total:   Optional[int]
    profiles_scored:  Optional[int]
    candidates_total: Optional[int]
    above_threshold:  Optional[int]
    top_results:      Optional[List[dict]]
    errors:           Optional[List[str]]
    error:            Optional[str]
    duration_secs:    Optional[float]
    started_at:       Optional[datetime]
    finished_at:      Optional[datetime]

    model_config = {"from_attributes": True}


# ═══════════════════════════════════════════════════════════════
#  INDEXING  (CandidateProfile — persisted)
# ═══════════════════════════════════════════════════════════════

VALID_STREAMS = {"Digital", "QA", "Salesforce"}


class IndexingRequest(BaseModel):
    """Trigger the indexing pipeline — optionally scoped to specific streams."""
    streams: List[str] = []   # e.g. ["Digital", "QA"] — empty means all / local only


class IndexingResult(BaseModel):
    total:     int
    indexed:   int
    skipped:   int = 0
    updated:   int = 0
    errors:    List[str]
    cancelled: bool = False


class CandidateProfileOut(BaseModel):
    """Public view of an indexed candidate profile."""
    id:               int
    source_file_id:   str
    file_name:        str
    candidate_name:   Optional[str]
    current_role:     Optional[str]
    experience_years: float
    skills:           List[str]
    stream:           Optional[str] = None
    indexed_at:       Optional[datetime]

    model_config = {"from_attributes": True}


class IndexingStatusOut(BaseModel):
    total_indexed: int
    profiles:      List[CandidateProfileOut]


class ResumeFileOut(BaseModel):
    """A resume file on disk — may or may not be indexed yet."""
    filename:       str
    file_size_kb:   float
    uploaded_at:    str          # ISO datetime string
    is_indexed:     bool
    candidate_name: Optional[str] = None   # set when indexed


class ResumesListOut(BaseModel):
    total_files:   int
    indexed_count: int
    pending_count: int
    files:         List[ResumeFileOut]


# ═══════════════════════════════════════════════════════════════
#  INTERVIEW SCHEDULING  (ephemeral — never stored in DB)
# ═══════════════════════════════════════════════════════════════

class ScheduleInterviewRequest(BaseModel):
    candidate_name:    str
    candidate_email:   Optional[str] = None
    interviewer_email: str
    jd_title:          str
    resume_url:        str
    ai_summary:        str
    start_datetime:    str   # ISO 8601, e.g. "2026-03-26T10:00:00"
    end_datetime:      str   # ISO 8601, e.g. "2026-03-26T10:45:00"
    timezone:          str = "Asia/Kolkata"


class ScheduleInterviewResponse(BaseModel):
    event_id:   str
    event_link: str
    message:    str


# ═══════════════════════════════════════════════════════════════
#  SKILL CATEGORY
# ═══════════════════════════════════════════════════════════════

class SkillCategoryOut(BaseModel):
    id: int
    category: str
    skills: List[str]
    roles: List[str]

    model_config = {"from_attributes": True}
