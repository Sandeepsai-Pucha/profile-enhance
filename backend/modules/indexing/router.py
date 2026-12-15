"""
routers/indexing.py
────────────────────
Indexing Pipeline — resume upload, incremental indexing, and status.

Endpoints:
  POST   /indexing/upload              Upload one or more resume files (PDF/DOCX/TXT)
  GET    /indexing/resumes             List uploaded files with indexed/pending status
  DELETE /indexing/resumes/{filename}  Delete an uploaded resume file (+ its DB profile)
  POST   /indexing/run                 Index only NEW (unindexed) files — incremental
  POST   /indexing/reindex             Force re-index all files in the folder
  GET    /indexing/status              Count + list of indexed candidate profiles
  DELETE /indexing/reset               Remove all indexed profiles (keeps files on disk)
  GET    /indexing/failed              List resumes that exhausted all parse retries
  POST   /indexing/retry-failed        Reprocess the failed-parses queue

Stream-based Drive folder IDs (set in .env):
  DIGITAL_DRIVE_FOLDER_ID    — folder for Digital stream resumes
  QA_DRIVE_FOLDER_ID         — folder for QA stream resumes
  SALESFORCE_DRIVE_FOLDER_ID — folder for Salesforce stream resumes
"""

import os
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Body
from sqlalchemy.orm import Session

from db.session import get_db
from modules.talent.models import CandidateProfile, FailedParse
from shared.schemas import (
    IndexingRequest, IndexingResult, IndexingStatusOut, CandidateProfileOut,
    ResumeFileOut, ResumesListOut, VALID_STREAMS,
)
from modules.auth.router import get_current_user
from modules.indexing.service import (
    index_resume_folder, index_local_resumes, index_drive_folder,
    reprocess_failed_parses, request_cancel, clear_cancel, is_cancel_requested,
    STREAM_DRIVE_FOLDERS, try_start_run, finish_run,
    start_progress, finish_progress, get_progress, clear_progress,
)
from integrations.google_drive import refresh_user_access_token
from modules.talent.identity import prune_orphan_candidates
from modules.indexing.auto_indexer import get_auto_index_status
from integrations.local_storage import (
    save_uploaded_file,
    list_resume_files,
    delete_resume_file,
)

router = APIRouter(prefix="/indexing", tags=["Indexing"])


# ─────────────────────────────────────────────────────────────
# Shared helper: merge two result dicts
# ─────────────────────────────────────────────────────────────
def _merge_results(a: dict, b: dict) -> dict:
    return {
        "total":     a["total"]   + b["total"],
        "indexed":   a["indexed"] + b["indexed"],
        "skipped":   a["skipped"] + b["skipped"],
        "updated":   a.get("updated", 0) + b.get("updated", 0),
        "errors":    a["errors"]  + b["errors"],
        "cancelled": a.get("cancelled", False) or b.get("cancelled", False),
        "stopped":   a.get("stopped", False) or b.get("stopped", False),
    }


# ─────────────────────────────────────────────────────────────
# POST /indexing/upload
# ─────────────────────────────────────────────────────────────
@router.post("/upload")
async def upload_resumes(
    files:        List[UploadFile] = File(...),
    db:           Session          = Depends(get_db),
    current_user                   = Depends(get_current_user),
):
    """
    Upload one or more resume files (PDF, DOCX, or TXT).
    Files are saved to the user's resume folder on disk.
    Uploading a file with the same name overwrites it and marks it pending re-indexing.
    """
    if not files:
        raise HTTPException(status_code=400, detail="No files provided.")

    saved  = []
    errors = []

    for upload in files:
        try:
            info = save_uploaded_file(upload, current_user.id)
            saved.append(info["filename"])

            # Remove old DB profile so the file gets re-indexed on next run
            try:
                db.query(CandidateProfile).filter(
                    CandidateProfile.source_file_id == info["filename"],
                    CandidateProfile.user_id        == current_user.id,
                ).delete()
                prune_orphan_candidates(db, current_user.id)
                db.commit()
            except Exception as db_err:
                db.rollback()
                print(f"[Indexing/Upload] DB cleanup warning for {info['filename']}: {db_err}")

        except ValueError as e:
            errors.append(f"{upload.filename}: {e}")
        except Exception as e:
            errors.append(f"{upload.filename}: unexpected error — {e}")

    if not saved and errors:
        raise HTTPException(status_code=400, detail="; ".join(errors))

    return {
        "saved":   saved,
        "errors":  errors,
        "message": f"{len(saved)} file(s) uploaded successfully."
        + (f" {len(errors)} failed." if errors else ""),
    }


# ─────────────────────────────────────────────────────────────
# GET /indexing/resumes
# ─────────────────────────────────────────────────────────────
@router.get("/resumes", response_model=ResumesListOut)
def list_resumes(
    db:           Session = Depends(get_db),
    current_user          = Depends(get_current_user),
):
    """List all uploaded resume files with their indexing status."""
    try:
        folder_files = list_resume_files(current_user.id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read resume folder: {e}")

    try:
        indexed_rows = (
            db.query(CandidateProfile.source_file_id, CandidateProfile.file_name, CandidateProfile.candidate_name)
            .filter(CandidateProfile.user_id == current_user.id)
            .all()
        )
        # Match by file_name OR source_file_id (covers both uploaded and Drive-indexed resumes)
        indexed_by_filename   = {row.file_name:        row.candidate_name for row in indexed_rows}
        indexed_by_source_id  = {row.source_file_id:   row.candidate_name for row in indexed_rows}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to query indexed profiles: {e}")

    files_out = []
    for f in folder_files:
        fname = f["filename"]
        candidate_name = indexed_by_filename.get(fname) or indexed_by_source_id.get(fname)
        is_indexed = candidate_name is not None
        files_out.append(ResumeFileOut(
            filename       = fname,
            file_size_kb   = f["file_size_kb"],
            uploaded_at    = f["uploaded_at"],
            is_indexed     = is_indexed,
            candidate_name = candidate_name,
        ))

    # Also count DB profiles that may not have a local file (e.g. Drive-only indexed)
    total_db_indexed = len(indexed_rows)
    file_indexed_count = sum(1 for f in files_out if f.is_indexed)
    indexed_count = max(file_indexed_count, total_db_indexed)
    pending_count = len(files_out) - file_indexed_count

    return ResumesListOut(
        total_files   = len(files_out),
        indexed_count = indexed_count,
        pending_count = pending_count,
        files         = files_out,
    )


# ─────────────────────────────────────────────────────────────
# DELETE /indexing/resumes/{filename}
# ─────────────────────────────────────────────────────────────
@router.delete("/resumes/{filename}")
def delete_resume(
    filename:     str,
    db:           Session = Depends(get_db),
    current_user          = Depends(get_current_user),
):
    """Delete an uploaded resume file and its indexed DB profile (if any)."""
    try:
        db.query(CandidateProfile).filter(
            CandidateProfile.source_file_id == filename,
            CandidateProfile.user_id        == current_user.id,
        ).delete()
        prune_orphan_candidates(db, current_user.id)
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to remove DB profile: {e}")

    try:
        removed = delete_resume_file(filename, current_user.id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete file from disk: {e}")

    if not removed:
        raise HTTPException(status_code=404, detail=f"File '{filename}' not found.")

    return {"message": f"'{filename}' deleted."}


# ─────────────────────────────────────────────────────────────
# POST /indexing/cancel — stop a currently-running /run or /reindex
# ─────────────────────────────────────────────────────────────
@router.post("/cancel")
def cancel_indexing(
    current_user = Depends(get_current_user),
):
    """
    Request cancellation of this user's in-progress indexing run.

    Indexing processes one resume at a time inside a single HTTP request —
    there's no way to abort that request from outside, so this just sets a
    flag the running loop checks between resumes (never mid-AI-call) and
    stops at. The in-flight /run or /reindex call will finish the resume
    it's currently on, then return early with whatever was indexed so far.
    """
    request_cancel(current_user.id)
    return {"message": "Cancellation requested — indexing will stop after the current resume finishes."}


# ─────────────────────────────────────────────────────────────
# POST /indexing/run  (incremental — only new files)
# ─────────────────────────────────────────────────────────────
@router.post("/run", response_model=IndexingResult)
def run_indexing(
    payload:      IndexingRequest = Body(default=IndexingRequest()),
    db:           Session         = Depends(get_db),
    current_user                  = Depends(get_current_user),
):
    """
    Incremental indexing — indexes files not yet in the DB, plus Drive files
    modified since they were last indexed (updated in place). The background
    auto-indexer runs this same logic on a schedule.

    Sources:
      1. Stream-specific Google Drive folders for each selected stream
         (Digital / QA / Salesforce checkboxes — uses STREAM_DRIVE_FOLDERS mapping)
      2. Locally uploaded resumes (always included)

    Pass {"streams": ["Digital", "QA"]} to index from those Drive folders.
    Pass {"streams": []} (default) to skip Drive and only process local uploads.
    """
    if not try_start_run(current_user.id):
        raise HTTPException(
            status_code=409,
            detail="Indexing is already running (manual or auto-indexing). Try again once it finishes.",
        )
    start_progress(current_user.id, "manual")
    try:
        return _run_indexing(payload, db, current_user)
    finally:
        finish_progress(current_user.id)
        finish_run(current_user.id)


def _run_indexing(payload: IndexingRequest, db: Session, current_user) -> IndexingResult:
    streams = [s for s in payload.streams if s in VALID_STREAMS]
    print(f"[Indexing] Incremental run for user {current_user.id} | streams={streams or 'local only'}")

    clear_cancel(current_user.id)  # clear any stale flag left over from a previous run
    combined = {"total": 0, "indexed": 0, "skipped": 0, "updated": 0, "errors": [],
                "cancelled": False, "stopped": False}
    if streams and current_user.refresh_token:
        refresh_user_access_token(current_user, db)

    # 1. Index from each selected stream's Drive folder
    for stream in streams:
        if is_cancel_requested(current_user.id):
            combined["cancelled"] = True
            break
        if combined["stopped"]:   # AI quota exhausted — later streams would fail too
            break

        folder_id = STREAM_DRIVE_FOLDERS.get(stream, "")
        if not folder_id:
            combined["errors"].append(f"{stream}: no Drive folder configured.")
            continue

        if not current_user.access_token:
            combined["errors"].append(
                f"{stream}: no Google access token — sign out and sign in again."
            )
            continue

        print(f"[Indexing] Scanning {stream} Drive folder: {folder_id}")
        try:
            result = index_drive_folder(
                access_token = current_user.access_token,
                folder_id    = folder_id,
                user_id      = current_user.id,
                db           = db,
                skip_indexed = True,
                stream       = stream,
            )
            combined = _merge_results(combined, result)
        except Exception as e:
            combined["errors"].append(f"{stream} Drive indexing failed: {e}")
            print(f"[Indexing] {stream} Drive error: {e}")

    # 2. Index locally uploaded files (no stream tag — stream=None)
    if not combined["cancelled"] and not combined["stopped"]:
        try:
            local_result = index_resume_folder(
                user_id      = current_user.id,
                db           = db,
                skip_indexed = True,
                stream       = None,
            )
            combined = _merge_results(combined, local_result)
        except Exception as e:
            combined["errors"].append(f"Local indexing failed unexpectedly: {e}")
            print(f"[Indexing] Local error: {e}")

    clear_cancel(current_user.id)

    print(
        f"[Indexing] Done — {combined['indexed']} new, "
        f"{combined['skipped']} skipped, {len(combined['errors'])} errors"
        + (" (cancelled by user)" if combined["cancelled"] else "")
    )
    return IndexingResult(**combined)


# ─────────────────────────────────────────────────────────────
# POST /indexing/reindex  (full refresh — re-process everything)
# ─────────────────────────────────────────────────────────────
@router.post("/reindex", response_model=IndexingResult)
def reindex_all(
    payload:      IndexingRequest = Body(default=IndexingRequest()),
    db:           Session         = Depends(get_db),
    current_user                  = Depends(get_current_user),
):
    """
    Full re-index — re-parses ALL files from the selected stream Drive folders
    + local uploads, overwriting existing DB profiles.

    Pass {"streams": ["Digital", "QA"]} to re-index from those Drive folders.
    """
    if not try_start_run(current_user.id):
        raise HTTPException(
            status_code=409,
            detail="Indexing is already running (manual or auto-indexing). Try again once it finishes.",
        )
    start_progress(current_user.id, "reindex")
    try:
        return _reindex_all(payload, db, current_user)
    finally:
        finish_progress(current_user.id)
        finish_run(current_user.id)


def _reindex_all(payload: IndexingRequest, db: Session, current_user) -> IndexingResult:
    streams = [s for s in payload.streams if s in VALID_STREAMS]
    print(f"[Indexing] Full reindex for user {current_user.id} | streams={streams or 'local only'}")

    clear_cancel(current_user.id)  # clear any stale flag left over from a previous run
    combined = {"total": 0, "indexed": 0, "skipped": 0, "updated": 0, "errors": [],
                "cancelled": False, "stopped": False}
    if streams and current_user.refresh_token:
        refresh_user_access_token(current_user, db)

    # 1. Re-index from each selected stream's Drive folder
    for stream in streams:
        if is_cancel_requested(current_user.id):
            combined["cancelled"] = True
            break
        if combined["stopped"]:   # AI quota exhausted — later streams would fail too
            break

        folder_id = STREAM_DRIVE_FOLDERS.get(stream, "")
        if not folder_id:
            combined["errors"].append(f"{stream}: no Drive folder configured.")
            continue

        if not current_user.access_token:
            combined["errors"].append(
                f"{stream}: no Google access token — sign out and sign in again."
            )
            continue

        print(f"[Indexing] Re-scanning {stream} Drive folder: {folder_id}")
        try:
            result = index_drive_folder(
                access_token = current_user.access_token,
                folder_id    = folder_id,
                user_id      = current_user.id,
                db           = db,
                skip_indexed = False,
                stream       = stream,
            )
            combined = _merge_results(combined, result)
        except Exception as e:
            combined["errors"].append(f"{stream} Drive re-indexing failed: {e}")
            print(f"[Indexing] {stream} Drive error: {e}")

    # 2. Re-index local uploads
    if not combined["cancelled"] and not combined["stopped"]:
        try:
            local_result = index_resume_folder(
                user_id      = current_user.id,
                db           = db,
                skip_indexed = False,
                stream       = None,
            )
            combined = _merge_results(combined, local_result)
        except Exception as e:
            combined["errors"].append(f"Local re-indexing failed unexpectedly: {e}")
            print(f"[Indexing] Local error: {e}")

    clear_cancel(current_user.id)

    print(
        f"[Indexing] Done — {combined['indexed']} indexed, {len(combined['errors'])} errors"
        + (" (cancelled by user)" if combined["cancelled"] else "")
    )
    return IndexingResult(**combined)


# ─────────────────────────────────────────────────────────────
# GET /indexing/progress — live progress of the running index job
# ─────────────────────────────────────────────────────────────
@router.get("/progress")
def indexing_progress(current_user = Depends(get_current_user)):
    """
    Polled by the UI while indexing runs (manual or auto): totals, the file
    being parsed right now, and each resume as it finishes (newest first).
    """
    return get_progress(current_user.id)


@router.delete("/progress")
def dismiss_indexing_progress(current_user = Depends(get_current_user)):
    """Clear the 'Last indexing run' card once a run has finished."""
    if not clear_progress(current_user.id):
        raise HTTPException(status_code=409, detail="Indexing is still running.")
    return {"message": "Cleared."}


# ─────────────────────────────────────────────────────────────
# GET /indexing/auto-status — background auto-indexing info
# ─────────────────────────────────────────────────────────────
@router.get("/auto-status")
def auto_indexing_status(
    db:           Session = Depends(get_db),
    current_user          = Depends(get_current_user),
):
    """Auto-indexing schedule for this user: streams, last run, next run, last result."""
    return get_auto_index_status(db, current_user)


# ─────────────────────────────────────────────────────────────
# GET /indexing/status
# ─────────────────────────────────────────────────────────────
@router.get("/status", response_model=IndexingStatusOut)
def get_indexing_status(
    db:           Session = Depends(get_db),
    current_user          = Depends(get_current_user),
):
    """Return indexed candidate profiles count and their metadata."""
    try:
        profiles = (
            db.query(CandidateProfile)
            .filter(CandidateProfile.user_id == current_user.id)
            .order_by(CandidateProfile.indexed_at.desc())
            .all()
        )
        return IndexingStatusOut(
            total_indexed = len(profiles),
            profiles      = [CandidateProfileOut.model_validate(p) for p in profiles],
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch indexing status: {e}")


# ─────────────────────────────────────────────────────────────
# DELETE /indexing/reset  (clear DB profiles, keep files on disk)
# ─────────────────────────────────────────────────────────────
@router.delete("/reset")
def reset_indexing(
    db:           Session = Depends(get_db),
    current_user          = Depends(get_current_user),
):
    """
    Remove all indexed profiles from the DB for this user.
    Files on disk are NOT deleted — run indexing again to re-index them.
    """
    try:
        deleted = db.query(CandidateProfile).filter(
            CandidateProfile.user_id == current_user.id
        ).delete()
        prune_orphan_candidates(db, current_user.id)
        db.commit()
        print(f"[Indexing] Reset — deleted {deleted} profiles for user {current_user.id}")
        return {
            "deleted": deleted,
            "message": f"Cleared {deleted} indexed profile(s). Files on disk are unchanged.",
        }
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to reset indexed profiles: {e}")


# ─────────────────────────────────────────────────────────────
# GET /indexing/failed — resumes that exhausted all parse retries
# ─────────────────────────────────────────────────────────────
@router.get("/failed")
def list_failed_parses(
    db:           Session = Depends(get_db),
    current_user          = Depends(get_current_user),
):
    """List resumes that failed to parse after all retries — the 'failed parses queue'."""
    rows = (
        db.query(FailedParse)
        .filter(FailedParse.user_id == current_user.id)
        .order_by(FailedParse.failed_at.desc())
        .all()
    )
    return {
        "total": len(rows),
        "failed": [
            {
                "source_file_id": r.source_file_id,
                "file_name":      r.file_name,
                "stream":         r.stream,
                "error":          r.error,
                "attempts":       r.attempts,
                "failed_at":      r.failed_at.isoformat() if r.failed_at else None,
            }
            for r in rows
        ],
    }


# ─────────────────────────────────────────────────────────────
# DELETE /indexing/failed — clear the whole failed-parses queue
# ─────────────────────────────────────────────────────────────
@router.delete("/failed")
def clear_failed_parses(
    db:           Session = Depends(get_db),
    current_user          = Depends(get_current_user),
):
    """
    Permanently remove every entry in this user's failed-parses queue. Only
    the queue records are deleted — the resume files themselves (on disk or
    in Drive) are untouched, so the next indexing run picks them up again.
    """
    try:
        deleted = db.query(FailedParse).filter(
            FailedParse.user_id == current_user.id,
        ).delete()
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to clear failed parses: {e}")

    return {"deleted": deleted, "message": f"Cleared {deleted} failed parse(s)."}


# ─────────────────────────────────────────────────────────────
# POST /indexing/retry-failed — reprocess the failed-parses queue
# ─────────────────────────────────────────────────────────────
@router.post("/retry-failed", response_model=IndexingResult)
def retry_failed_parses(
    db:           Session = Depends(get_db),
    current_user          = Depends(get_current_user),
):
    """
    Re-attempt every resume in the failed-parses queue. Local-upload
    failures are re-read from disk; Drive-sourced failures are re-downloaded
    using the current user's Google access token.
    """
    if not try_start_run(current_user.id):
        raise HTTPException(
            status_code=409,
            detail="Indexing is already running (manual or auto-indexing). Try again once it finishes.",
        )
    try:
        result = reprocess_failed_parses(
            user_id      = current_user.id,
            db           = db,
            access_token = refresh_user_access_token(current_user, db),
        )
    finally:
        finish_run(current_user.id)
    print(
        f"[Indexing] Retry-failed for user {current_user.id}: "
        f"{result['recovered']} recovered, {result['still_failed']} still failed"
    )
    return IndexingResult(
        total   = result["total"],
        indexed = result["recovered"],
        skipped = 0,
        updated = 0,
        errors  = result["errors"],
    )
