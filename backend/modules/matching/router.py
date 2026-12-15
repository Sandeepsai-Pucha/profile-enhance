"""
modules/matching/router.py
──────────────────────────
POST /pipeline/run          — run the Matching Pipeline (see service.py)
GET  /pipeline/runs         — recorded runs for the current user (optionally ?jd_id=)
GET  /pipeline/runs/{id}    — one recorded run
GET  /pipeline/folders      — search Google Drive folders
GET  /pipeline/profile/{id} — inspect a stored PageIndex tree
POST /pipeline/generate-resume — resume DOCX with selected skills added
"""

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from db.session import get_db
from flows import UnknownFlowError
from integrations.google_drive import search_folders
from modules.auth.models import User
from modules.auth.router import get_current_user
from modules.matching import runs
from modules.matching.service import JDNotFoundError, NoIndexedProfilesError, run_matching
from modules.talent.models import CandidateProfile
from shared.schemas import MatchRunOut, PipelineRequest, PipelineResponse

router = APIRouter(prefix="/pipeline", tags=["Pipeline"])


# ─────────────────────────────────────────────────────────────
# GET /pipeline/folders
# ─────────────────────────────────────────────────────────────
@router.get("/folders")
def search_drive_folders(
    q:            str,
    current_user: User    = Depends(get_current_user),
):
    """Search user's Google Drive for folder names matching the query."""
    if not current_user.access_token:
        raise HTTPException(status_code=403, detail="No Google Drive access token.")
    return search_folders(current_user.access_token, q)


# ─────────────────────────────────────────────────────────────
# POST /pipeline/run
# ─────────────────────────────────────────────────────────────
@router.post("/run", response_model=PipelineResponse)
def run_pipeline(
    payload:      PipelineRequest,
    db:           Session = Depends(get_db),
    current_user: User    = Depends(get_current_user),
):
    """
    Vector-less RAG Matching Pipeline: the flow's indexed profiles →
    experience pre-filter → BM25 → programmatic scoring → top-N enrichment.
    """
    try:
        return run_matching(payload, db, current_user)
    except JDNotFoundError:
        raise HTTPException(status_code=404, detail="Job description not found")
    except NoIndexedProfilesError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except UnknownFlowError as e:
        raise HTTPException(status_code=422, detail=str(e))


# ─────────────────────────────────────────────────────────────
# GET /pipeline/runs, /pipeline/runs/{run_id}
# ─────────────────────────────────────────────────────────────
@router.get("/runs", response_model=List[MatchRunOut])
def list_match_runs(
    jd_id:        Optional[int] = None,
    limit:        int           = 20,
    db:           Session       = Depends(get_db),
    current_user: User          = Depends(get_current_user),
):
    """Recorded pipeline runs, newest first. Filter with ?jd_id=."""
    return runs.list_runs(db, current_user.id, jd_id, min(max(limit, 1), 100))


@router.get("/runs/{run_id}", response_model=MatchRunOut)
def get_match_run(
    run_id:       int,
    db:           Session = Depends(get_db),
    current_user: User    = Depends(get_current_user),
):
    run = runs.get_run(db, current_user.id, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Match run not found")
    return run


# ─────────────────────────────────────────────────────────────
# GET /pipeline/profile/{source_file_id}  — inspect parsed page_index as JSON
# ─────────────────────────────────────────────────────────────
@router.get("/profile/{source_file_id:path}")
def get_profile_json(
    source_file_id: str,
    db:             Session = Depends(get_db),
    current_user:   User    = Depends(get_current_user),
):
    """
    Return the full stored page_index JSON for a candidate profile.
    Useful for debugging what was parsed and stored during indexing.
    """
    profile = db.query(CandidateProfile).filter(
        CandidateProfile.source_file_id == source_file_id,
        CandidateProfile.user_id        == current_user.id,
    ).first()

    if not profile:
        all_ids = [
            p.source_file_id for p in
            db.query(CandidateProfile.source_file_id)
            .filter(CandidateProfile.user_id == current_user.id)
            .all()
        ]
        raise HTTPException(
            status_code=404,
            detail=f"Profile not found for '{source_file_id}'. Available: {all_ids}"
        )

    return {
        "source_file_id":  profile.source_file_id,
        "file_name":       profile.file_name,
        "candidate_name":  profile.candidate_name,
        "current_role":    profile.current_role,
        "experience_years": profile.experience_years,
        "skills":          profile.skills,
        "page_index":      profile.page_index,
    }


# ─────────────────────────────────────────────────────────────
# POST /pipeline/generate-resume
# ─────────────────────────────────────────────────────────────
class GenerateResumeRequest(BaseModel):
    source_file_id: str
    skills_to_add:  List[str] = []


@router.post("/generate-resume")
def generate_updated_resume(
    payload:      GenerateResumeRequest,
    db:           Session = Depends(get_db),
    current_user: User    = Depends(get_current_user),
):
    """
    Generate an updated resume PDF for a candidate with selected skills added.
    Returns a downloadable PDF file.
    """
    print(f"[GenerateResume] user={current_user.id} source_file_id='{payload.source_file_id}' skills={payload.skills_to_add}")
    profile = db.query(CandidateProfile).filter(
        CandidateProfile.source_file_id == payload.source_file_id,
        CandidateProfile.user_id        == current_user.id,
    ).first()

    if not profile:
        # Log all stored IDs to help diagnose mismatches
        all_ids = [
            p.source_file_id for p in
            db.query(CandidateProfile.source_file_id)
            .filter(CandidateProfile.user_id == current_user.id)
            .all()
        ]
        print(f"[GenerateResume] source_file_id not found: '{payload.source_file_id}' | stored IDs: {all_ids}")
        raise HTTPException(
            status_code=404,
            detail=f"Candidate profile not found for id='{payload.source_file_id}'. Stored IDs: {all_ids}"
        )

    try:
        from modules.resume_format.generator import build_resume_docx
        docx_bytes = build_resume_docx(profile.page_index, payload.skills_to_add)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to generate resume: {e}")

    safe_name = (profile.candidate_name or "resume").replace(" ", "_")
    return Response(
        content        = docx_bytes,
        media_type     = "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers        = {"Content-Disposition": f'attachment; filename="{safe_name}_updated.docx"'},
    )
