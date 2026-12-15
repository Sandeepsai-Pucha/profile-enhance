"""
services/indexing_service.py
─────────────────────────────
Indexing Pipeline — converts resume text into a structured PageIndex tree
and stores it in the candidate_profiles table.

Two entry points:
  index_resume_folder()  — folder-based incremental indexing (new primary path)
  index_local_resumes()  — legacy single-file path (kept for sample-resumes.txt)

Flow:
  resume file → extract text → parse_resume() AI call (concurrent) → build_page_index() → store in DB
"""

import copy
import os
import re
import threading
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional, Tuple, Set

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from modules.talent.models import CandidateProfile, FailedParse
from shared.bm25 import build_bm25_corpus
from modules.talent.identity import assign_candidate
from shared.resume_chunking import parse_resume_chunked
from shared.resume_text import clean_resume_text, content_hash

from integrations.ai.provider import resume_ai

parse_resume = resume_ai().parse_resume
MAX_RESUME_CHARS = resume_ai().MAX_RESUME_CHARS


# ─────────────────────────────────────────────────────────────
# Cooperative cancellation — "Stop" button for a running indexing job
# ─────────────────────────────────────────────────────────────
# Indexing runs synchronously inside one HTTP request/response, one resume
# at a time (see _parse_sequential below). There's no way to abort a
# request the server is actively handling, so cancellation is cooperative:
# the frontend calls POST /indexing/cancel, which just flips this in-memory
# flag; the currently-running loop checks it between resumes (never mid a
# single AI call) and stops early, returning whatever was already indexed.
# In-memory and per-process is fine here — same pattern as the module-level
# token counters in the AI service files; this app runs as a single worker.
_cancel_flags: Dict[int, bool] = {}


def request_cancel(user_id: int) -> None:
    _cancel_flags[user_id] = True


def clear_cancel(user_id: int) -> None:
    _cancel_flags.pop(user_id, None)


def is_cancel_requested(user_id: int) -> bool:
    return _cancel_flags.get(user_id, False)


# ─────────────────────────────────────────────────────────────
# One indexing run per user at a time — manual (/indexing/run, /reindex,
# /retry-failed) and the background auto-indexer share this, so they can
# never process the same files concurrently and insert duplicate rows.
# ─────────────────────────────────────────────────────────────
_running_users: Set[int] = set()
_running_lock = threading.Lock()


def try_start_run(user_id: int) -> bool:
    """Mark an indexing run as started for this user; False if one is already running."""
    with _running_lock:
        if user_id in _running_users:
            return False
        _running_users.add(user_id)
        return True


def finish_run(user_id: int) -> None:
    with _running_lock:
        _running_users.discard(user_id)


def is_run_in_progress(user_id: int) -> bool:
    return user_id in _running_users


# ─────────────────────────────────────────────────────────────
# Live progress of the current indexing run — polled by the UI
# (GET /indexing/progress) so resumes appear one by one as they finish.
# In memory and per process, same as the cancel flags above.
# ─────────────────────────────────────────────────────────────
_progress: Dict[int, Dict[str, Any]] = {}
_PROGRESS_MAX_ITEMS = 500


def start_progress(user_id: int, kind: str) -> None:
    """kind: "manual" | "reindex" | "auto" | "retry"."""
    _progress[user_id] = {
        "running": True, "kind": kind, "started_at": datetime.utcnow().isoformat() + "Z",
        "total": 0, "done": 0, "current": None, "items": [],
    }


def finish_progress(user_id: int) -> None:
    if user_id in _progress:
        _progress[user_id]["running"] = False
        _progress[user_id]["current"] = None


def clear_progress(user_id: int) -> bool:
    """Dismiss the finished run's progress card. Refuses while a run is going."""
    state = _progress.get(user_id)
    if state and state.get("running"):
        return False
    _progress.pop(user_id, None)
    return True


def get_progress(user_id: int) -> Dict[str, Any]:
    state = _progress.get(user_id)
    if not state:
        return {"running": False, "kind": None, "total": 0, "done": 0, "current": None, "items": []}
    return {**state, "items": list(state["items"])}


def _progress_add_total(user_id: int, n: int) -> None:
    if user_id in _progress:
        _progress[user_id]["total"] += n


def _progress_current(user_id: int, file_name: Optional[str]) -> None:
    if user_id in _progress:
        _progress[user_id]["current"] = file_name


def _progress_item(user_id: int, **item: Any) -> None:
    state = _progress.get(user_id)
    if state is None:
        return
    state["done"] += 1
    state["items"].insert(0, {**item, "at": datetime.utcnow().isoformat() + "Z"})   # newest first
    del state["items"][_PROGRESS_MAX_ITEMS:]


# ── Drive folder per stream (set in .env) ─────────────────────
STREAM_DRIVE_FOLDERS = {
    "Digital":    os.getenv("DIGITAL_DRIVE_FOLDER_ID",    "sample_digital_drive_folder_id"),
    "QA":         os.getenv("QA_DRIVE_FOLDER_ID",         "sample_qa_drive_folder_id"),
    "Salesforce": os.getenv("SALESFORCE_DRIVE_FOLDER_ID", "sample_salesforce_drive_folder_id"),
}


# ─────────────────────────────────────────────────────────────
# PageIndex tree builder
# ─────────────────────────────────────────────────────────────
def build_page_index(parsed: dict, raw_text: str = "") -> dict:
    """
    Build a hierarchical PageIndex tree from a parsed resume dict.

    This tree is what gets stored in the DB and fed to the LLM during
    the matching pipeline — structured enough for precise reasoning.
    """
    work_history = parsed.get("work_history") or []
    timeline = [
        {
            "title":                wh.get("title"),
            "company":              wh.get("company"),
            "duration":             wh.get("duration"),
            "technologies":         wh.get("technologies") or "",
            "description":          wh.get("description") or "",
            "key_responsibilities": wh.get("responsibilities") or [],
        }
        for wh in work_history
    ]

    return {
        "identity": {
            "name":             parsed.get("name", "Unknown"),
            "email":            parsed.get("email"),
            "phone":            parsed.get("phone"),
            "current_role":     parsed.get("current_role"),
            "experience_years": float(parsed.get("experience_years") or 0),
        },
        "skills": {
            "all": parsed.get("skills") or [],
        },
        "experience": {
            "years":    float(parsed.get("experience_years") or 0),
            "timeline": timeline,
        },
        "education": {
            "summary":         parsed.get("education"),
            "certifications":  parsed.get("certifications") or [],
        },
        "narrative": {
            "summary":        parsed.get("summary"),
            "summary_points": parsed.get("summary_points") or [],
        },
    }


# ─────────────────────────────────────────────────────────────
# Local resume file parser
# ─────────────────────────────────────────────────────────────
def _split_local_file(file_path: str) -> List[Dict[str, str]]:
    """
    Read a local resume file split by ===RESUME N=== markers.
    Returns list of {id, name, text} dicts.
    """
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        raise FileNotFoundError(f"Resume file not found: {file_path}")

    parts = re.split(r"===RESUME\s*\d+===", raw, flags=re.IGNORECASE)
    resumes = []
    for i, part in enumerate(parts):
        text = part.strip()
        if not text:
            continue
        first_line = next((l.strip() for l in text.splitlines() if l.strip()), f"Candidate {i}")
        name = first_line.replace("Name:", "").strip() if first_line.lower().startswith("name:") else first_line
        resumes.append({
            "id":   f"local-{i}",
            "name": f"{name}.txt",
            "text": text,
        })
    return resumes


# ─────────────────────────────────────────────────────────────
# AI-only parse step (no DB) — safe to run in threads
# ─────────────────────────────────────────────────────────────
def _load_parse_cache(db: Session, user_id: int) -> Dict[str, CandidateProfile]:
    """
    content_hash → existing profile, for this user only. Lets a re-index (or
    the same resume present in both Drive and local uploads) reuse the stored
    parse instead of spending tokens on an identical AI call. Hashes include
    resume_text.PARSER_VERSION, so bumping that forces fresh parses.
    """
    rows = db.query(CandidateProfile).filter(
        CandidateProfile.user_id == user_id,
        CandidateProfile.content_hash.isnot(None),
    ).all()
    return {r.content_hash: r for r in rows}


def _parse_item(
    source_file_id: str,
    file_name:      str,
    resume_text:    str,
    cache:          Optional[Dict[str, CandidateProfile]] = None,
) -> Tuple[Tuple[str, str, Any, Any], bool]:
    """
    Parse one resume (or reuse a cached parse of identical text) and build
    the page_index + bm25_corpus. No DB access.

    Returns ((source_file_id, file_name, data_or_None, error_or_None), stop_batch)
    — stop_batch is True when the failure means every following call will fail
    too (e.g. Groq daily quota exhausted), so the caller should stop the run.
    """
    try:
        cleaned = clean_resume_text(resume_text)
        digest  = content_hash(cleaned)

        cached = cache.get(digest) if cache else None
        if cached is not None:
            print(f"[Indexing] Cache hit — reusing parse for '{file_name}' (0 tokens)")
            return (source_file_id, file_name, {
                "parsed": {
                    "name":             cached.candidate_name,
                    "current_role":     cached.current_role,
                    "experience_years": cached.experience_years,
                    "skills":           list(cached.skills or []),
                },
                "page_index":   copy.deepcopy(cached.page_index),
                "bm25_corpus":  cached.bm25_corpus,
                "content_hash": digest,
            }, None), False

        parsed      = parse_resume_chunked(parse_resume, cleaned, resume_label=file_name,
                                            chunk_chars=MAX_RESUME_CHARS)
        page_index  = build_page_index(parsed, cleaned)
        bm25_corpus = build_bm25_corpus(parsed)
        return (source_file_id, file_name, {
            "parsed":       parsed,
            "page_index":   page_index,
            "bm25_corpus":  bm25_corpus,
            "content_hash": digest,
        }, None), False
    except Exception as e:
        return (source_file_id, file_name, None, str(e)), bool(getattr(e, "stop_batch", False))


def _parse_only(
    source_file_id: str,
    file_name:      str,
    resume_text:    str,
) -> Tuple[str, str, Any, Any]:
    """Uncached single parse. Returns (source_file_id, file_name, data, error_or_None)."""
    return _parse_item(source_file_id, file_name, resume_text)[0]


# ─────────────────────────────────────────────────────────────
# Failed-parse tracking — never drop a failure silently
# ─────────────────────────────────────────────────────────────
def _record_failed_parse(
    db:             Session,
    source_file_id: str,
    file_name:      str,
    user_id:        int,
    error:          str,
    attempts:       int = 1,
    stream:         Optional[str] = None,
) -> None:
    """
    Persist a resume that failed to parse after all retries were exhausted,
    so it's visible and can be reprocessed later instead of just vanishing
    from the results. Upserts — repeated failures on the same file update
    the same row (incrementing attempts) rather than piling up duplicates.
    """
    timestamp = datetime.utcnow()
    print(
        f"[Indexing] PARSE FAILED — file='{file_name}' source_id='{source_file_id}' "
        f"user={user_id} attempts={attempts} at={timestamp.isoformat()} error={error}"
    )
    try:
        existing = db.query(FailedParse).filter(
            FailedParse.source_file_id == source_file_id,
            FailedParse.user_id        == user_id,
        ).first()
        if existing:
            existing.error     = error
            existing.attempts  = (existing.attempts or 0) + attempts
            existing.file_name = file_name
            existing.stream    = stream
            existing.failed_at = timestamp
        else:
            db.add(FailedParse(
                source_file_id = source_file_id,
                file_name      = file_name,
                user_id        = user_id,
                stream         = stream,
                error          = error,
                attempts       = attempts,
                failed_at      = timestamp,
            ))
        db.commit()
    except Exception as e:
        db.rollback()
        # Even the failure-tracking write failed — this must still not be
        # swallowed silently, so it goes to the server log at minimum.
        print(f"[Indexing] Could not persist failed-parse record for {file_name}: {e}")


def _clear_failed_parse(db: Session, source_file_id: str, user_id: int) -> None:
    """Remove a failed_parses row once that file successfully indexes."""
    try:
        db.query(FailedParse).filter(
            FailedParse.source_file_id == source_file_id,
            FailedParse.user_id        == user_id,
        ).delete()
        db.commit()
    except Exception:
        db.rollback()


# ─────────────────────────────────────────────────────────────
# DB upsert step — must run on the main thread (single session)
# ─────────────────────────────────────────────────────────────
def _upsert(
    source_file_id: str,
    file_name:      str,
    data:           dict,
    user_id:        int,
    db:             Session,
    stream:         Optional[str] = None,
    drive_modified_time: Optional[str] = None,
) -> Tuple[bool, str]:
    """
    Write one parsed resume result to the DB (upsert). Only ever called
    after parse_resume() returned successfully — a real, validated response,
    never a partial/failed one (see _parse_only below).

    drive_modified_time: Drive's modifiedTime for the file just indexed, so
    the next incremental/auto run can tell whether it changed since.
    """
    try:
        parsed      = data["parsed"]
        page_index  = data["page_index"]
        bm25_corpus = data["bm25_corpus"]

        existing = db.query(CandidateProfile).filter(
            CandidateProfile.source_file_id == source_file_id,
            CandidateProfile.user_id        == user_id,
        ).first()

        if existing:
            existing.file_name        = file_name
            existing.page_index       = page_index
            existing.bm25_corpus      = bm25_corpus
            existing.candidate_name   = parsed.get("name", "Unknown")
            existing.current_role     = parsed.get("current_role")
            existing.experience_years = float(parsed.get("experience_years") or 0)
            existing.skills           = parsed.get("skills") or []
            existing.stream           = stream
            existing.content_hash     = data.get("content_hash")
            existing.indexed_at       = datetime.utcnow()
            if drive_modified_time:
                existing.drive_modified_time = drive_modified_time
            db.flush()
            assign_candidate(db, existing)   # re-parse may change identity/role
            db.commit()
            _clear_failed_parse(db, source_file_id, user_id)
            return True, f"Updated: {file_name}"
        else:
            profile = CandidateProfile(
                source_file_id   = source_file_id,
                file_name        = file_name,
                user_id          = user_id,
                page_index       = page_index,
                bm25_corpus      = bm25_corpus,
                candidate_name   = parsed.get("name", "Unknown"),
                current_role     = parsed.get("current_role"),
                experience_years = float(parsed.get("experience_years") or 0),
                skills           = parsed.get("skills") or [],
                stream           = stream,
                content_hash     = data.get("content_hash"),
                indexed_at       = datetime.utcnow(),
                drive_modified_time = drive_modified_time,
            )
            db.add(profile)
            db.flush()
            assign_candidate(db, profile)    # link to the person (multi-profile)
            db.commit()
            _clear_failed_parse(db, source_file_id, user_id)
            return True, f"Indexed: {file_name}"
    except Exception as e:
        db.rollback()
        return False, f"Failed to store {file_name}: {e}"


# ─────────────────────────────────────────────────────────────
# Legacy single-resume entry point (kept for compatibility)
# ─────────────────────────────────────────────────────────────
def index_one_resume(
    source_file_id: str,
    file_name:      str,
    resume_text:    str,
    user_id:        int,
    db:             Session,
    stream:         Optional[str] = None,
) -> Tuple[bool, str]:
    """Parse one resume and upsert into DB. Returns (success, message)."""
    fid, fname, data, err = _parse_only(source_file_id, file_name, resume_text)
    if err:
        return False, f"Failed to index {file_name}: {err}"
    return _upsert(fid, fname, data, user_id, db, stream=stream)


# ─────────────────────────────────────────────────────────────
# Sequential parse helper — one resume at a time, no partial parses
# ─────────────────────────────────────────────────────────────
def _parse_sequential(
    items:   List[Tuple[str, str, str]],   # [(source_file_id, file_name, text), ...]
    user_id: Optional[int] = None,
    cache:   Optional[Dict[str, CandidateProfile]] = None,
) -> Tuple[List[Any], bool, Optional[str]]:
    """
    Parse resumes one by one. Each resume is fully parsed before moving to
    the next — guarantees no partial parses.

    Retry-on-429 used to live in a loop here, but it never actually worked:
    parse_resume() swallowed every error internally and returned a fake
    empty profile instead of raising, so this loop's `except` branch never
    saw a real error to retry. That retry logic now lives at the source —
    in groq_service.py's _call_groq(), via call_groq_with_retry() — which
    can see and act on the actual 429 response (Retry-After header, etc.).
    This function just calls _parse_only() once per resume and lets a
    genuine failure (rate-limit retries exhausted, unparseable response)
    propagate through as `err` for the caller to record.

    Checks the cancel flag (see request_cancel()) between resumes — never
    mid-call — and stops early if it's set. Also stops early when the AI
    provider reports a quota that won't recover mid-run (daily limit): the
    remaining files stay unindexed (not marked failed) so the next
    incremental run picks them up. `cache` (see _load_parse_cache) skips the
    AI call for resumes whose exact text was already parsed.

    Returns (results, cancelled, stop_reason_or_None).
    """
    results = []
    for sid, fname, text in items:
        if user_id is not None and is_cancel_requested(user_id):
            print(f"[Indexing] Cancelled — stopping before '{fname}' "
                  f"({len(results)}/{len(items)} already parsed)")
            return results, True, None
        print(f"[Indexing] Parsing: {fname}")
        result, stop_batch = _parse_item(sid, fname, text, cache)
        results.append(result)
        if stop_batch:
            left = len(items) - len(results)
            reason = (f"AI provider quota exhausted — stopped early; {left} file(s) left "
                      f"unindexed. Run indexing again once the quota resets.")
            print(f"[Indexing] {reason}")
            return results, False, reason
    return results, False, None
def _parse_and_store(
    items:          List[Tuple[str, str, str]],   # [(source_file_id, file_name, text), ...]
    user_id:        int,
    db:             Session,
    stream:         Optional[str] = None,
    modified_times: Optional[Dict[str, Optional[str]]] = None,
    log:            str = "[Indexing]",
) -> Dict[str, Any]:
    """
    Parse each resume and write it to the DB IMMEDIATELY, one at a time, so
    finished profiles are visible (UI progress, matching) while the run is
    still going — and a stopped/quota-limited run keeps everything already
    done. Same parse/cancel/quota rules as _parse_sequential.
    """
    cache = _load_parse_cache(db, user_id)
    indexed = updated = parsed = 0
    errors: List[str] = []
    cancelled, stop_reason = False, None
    _progress_add_total(user_id, len(items))
    print(f"{log} Parsing {len(items)} resumes sequentially")

    for sid, fname, text in items:
        if is_cancel_requested(user_id):
            print(f"{log} Cancelled - stopping before '{fname}' ({parsed}/{len(items)} done)")
            cancelled = True
            break
        _progress_current(user_id, fname)
        print(f"{log} Parsing: {fname}")
        (sid, fname, data, err), stop_batch = _parse_item(sid, fname, text, cache)
        parsed += 1

        if err:
            errors.append(f"Failed to parse {fname}: {err}")
            _record_failed_parse(db, sid, fname, user_id, str(err), stream=stream)
            _progress_item(user_id, file_name=fname, candidate_name=None, stream=stream,
                           status="failed", error=str(err)[:200])
        else:
            ok, msg = _upsert(sid, fname, data, user_id, db, stream=stream,
                              drive_modified_time=(modified_times or {}).get(sid))
            if ok:
                is_update = msg.startswith("Updated")
                updated += 1 if is_update else 0
                indexed += 0 if is_update else 1
                print(f"{log} {msg}")
                _progress_item(user_id, file_name=fname,
                               candidate_name=(data.get("parsed") or {}).get("name"),
                               role=(data.get("parsed") or {}).get("current_role"),
                               stream=stream, status="updated" if is_update else "indexed")
            else:
                errors.append(msg)
                print(f"{log} ERROR: {msg}")
                _progress_item(user_id, file_name=fname, candidate_name=None, stream=stream,
                               status="failed", error=msg[:200])

        if stop_batch:
            stop_reason = (f"AI provider quota exhausted — stopped early; {len(items) - parsed} file(s) "
                           f"left unindexed. Run indexing again once the quota resets.")
            print(f"{log} {stop_reason}")
            break

    _progress_current(user_id, None)
    if cancelled:
        errors.append(f"Indexing stopped by user — {len(items) - parsed} file(s) left unindexed.")
    if stop_reason:
        errors.append(stop_reason)
    return {"indexed": indexed, "updated": updated, "errors": errors,
            "cancelled": cancelled, "stopped": bool(stop_reason)}


# ─────────────────────────────────────────────────────────────
# Index all resumes from a local file
# ─────────────────────────────────────────────────────────────
def index_local_resumes(
    file_path: str,
    user_id:   int,
    db:        Session,
    stream:    Optional[str] = None,
) -> Dict[str, Any]:
    try:
        resumes = _split_local_file(file_path)
    except FileNotFoundError as e:
        return {"total": 0, "indexed": 0, "updated": 0, "skipped": 0, "errors": [str(e)]}

    items = [(r["id"], r["name"], r["text"]) for r in resumes]
    errors: List[str] = []
    # ── Parse + store one resume at a time (live progress) ───
    run = _parse_and_store(items, user_id, db, stream=stream)
    indexed, updated, cancelled = run["indexed"], run["updated"], run["cancelled"]
    errors += run["errors"]
    stop_reason = run["stopped"]

    return {"total": len(resumes), "indexed": indexed, "skipped": 0, "updated": updated,
            "errors": errors, "cancelled": cancelled, "stopped": bool(stop_reason)}


# ─────────────────────────────────────────────────────────────
# Change detection for Drive files
# ─────────────────────────────────────────────────────────────
def _parse_drive_time(value: Optional[str]) -> Optional[datetime]:
    """Drive RFC 3339 timestamp ('2026-10-05T09:30:00.000Z') → aware UTC datetime."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _drive_file_needs_indexing(
    drive_file: Dict[str, Any],
    profile:    Optional[CandidateProfile],
    db:         Session,
) -> bool:
    """
    True if a Drive file is new or was modified since it was last indexed.

    Rows indexed before drive_modified_time existed (NULL) fall back to
    comparing Drive's modifiedTime with indexed_at: a file untouched since
    indexing just gets its modifiedTime recorded (no re-parse, no AI tokens);
    one edited afterwards is re-indexed.
    """
    if profile is None:
        return True

    drive_time = drive_file.get("modifiedTime")
    if profile.drive_modified_time:
        return profile.drive_modified_time != drive_time

    modified   = _parse_drive_time(drive_time)
    indexed_at = profile.indexed_at
    if modified is None or indexed_at is None:
        return True
    if indexed_at.tzinfo is None:          # stored as naive UTC (datetime.utcnow())
        indexed_at = indexed_at.replace(tzinfo=timezone.utc)
    if modified > indexed_at:
        return True

    try:
        profile.drive_modified_time = drive_time
        # Recording Drive's timestamp is not a re-parse — keep indexed_at
        # (its onupdate=now() would otherwise restamp it).
        flag_modified(profile, "indexed_at")
        db.commit()
    except Exception:
        db.rollback()
    return False


# ─────────────────────────────────────────────────────────────
# INDEX resumes from a Google Drive folder
# ─────────────────────────────────────────────────────────────
def index_drive_folder(
    access_token: str,
    folder_id:    str,
    user_id:      int,
    db:           Session,
    skip_indexed: bool = True,
    stream:       Optional[str] = None,
) -> Dict[str, Any]:
    from integrations.google_drive import list_resume_files as drive_list_files
    from integrations.google_drive import download_and_parse_resume

    try:
        files = drive_list_files(access_token, folder_id)
    except Exception as e:
        return {"total": 0, "indexed": 0, "skipped": 0, "updated": 0, "errors": [f"Drive list failed: {e}"]}

    if not files:
        return {"total": 0, "indexed": 0, "skipped": 0, "updated": 0, "errors": []}

    existing: Dict[str, CandidateProfile] = {}
    if skip_indexed:
        rows = db.query(CandidateProfile).filter(
            CandidateProfile.user_id == user_id,
            CandidateProfile.source_file_id.in_([f["id"] for f in files]),
        ).all()
        existing = {r.source_file_id: r for r in rows}

    # ── Download text for files that are new or modified ──────
    to_parse: List[Tuple[str, str, str]] = []
    skipped = 0
    errors: List[str] = []

    for f in files:
        if skip_indexed and not _drive_file_needs_indexing(f, existing.get(f["id"]), db):
            skipped += 1
            print(f"[Indexing/Drive] Skipped (unchanged): {f['name']}")
            continue
        text, err = download_and_parse_resume(access_token, f["id"], f["mimeType"])
        if err or not text:
            errors.append(f"{f['name']}: {err or 'could not extract text'}")
            continue
        to_parse.append((f["id"], f["name"], text))

    if not to_parse:
        return {"total": len(files), "indexed": 0, "skipped": skipped, "updated": 0, "errors": errors}

    # ── Parse + store one resume at a time (live progress) ───
    run = _parse_and_store(to_parse, user_id, db, stream=stream,
                           modified_times={f["id"]: f.get("modifiedTime") for f in files},
                           log="[Indexing/Drive]")
    indexed, updated, cancelled = run["indexed"], run["updated"], run["cancelled"]
    errors += run["errors"]
    stop_reason = run["stopped"]

    return {"total": len(files), "indexed": indexed, "skipped": skipped, "updated": updated,
            "errors": errors, "cancelled": cancelled, "stopped": bool(stop_reason)}


# ─────────────────────────────────────────────────────────────
# PRIMARY: incremental folder-based indexing
# ─────────────────────────────────────────────────────────────
def index_resume_folder(
    user_id:      int,
    db:           Session,
    skip_indexed: bool = True,
    stream:       Optional[str] = None,
) -> Dict[str, Any]:
    from integrations.local_storage import list_resume_files, extract_text_from_file

    try:
        folder_files = list_resume_files(user_id)
    except Exception as e:
        return {"total": 0, "indexed": 0, "skipped": 0, "updated": 0,
                "errors": [f"Failed to list resume folder: {e}"]}
    if not folder_files:
        return {"total": 0, "indexed": 0, "skipped": 0, "updated": 0, "errors": []}

    already_indexed: Set[str] = set()
    if skip_indexed:
        rows = db.query(CandidateProfile.source_file_id).filter(
            CandidateProfile.user_id == user_id
        ).all()
        already_indexed = {r.source_file_id for r in rows}

    # ── Collect files that need parsing ───────────────────────
    to_parse: List[Tuple[str, str, str]] = []
    skipped = 0
    errors: List[str] = []

    for f in folder_files:
        fname = f["filename"]
        if skip_indexed and fname in already_indexed:
            skipped += 1
            print(f"[Indexing] Skipped (already indexed): {fname}")
            continue
        text = extract_text_from_file(f["file_path"])
        if not text:
            errors.append(f"{fname}: could not extract text (empty or scanned PDF?)")
            continue
        to_parse.append((fname, fname, text))

    if not to_parse:
        return {"total": len(folder_files), "indexed": 0, "skipped": skipped, "updated": 0, "errors": errors}

    # ── Parse + store one resume at a time (live progress) ───
    run = _parse_and_store(to_parse, user_id, db, stream=stream)
    indexed, updated, cancelled = run["indexed"], run["updated"], run["cancelled"]
    errors += run["errors"]
    stop_reason = run["stopped"]

    return {"total": len(folder_files), "indexed": indexed, "skipped": skipped, "updated": updated,
            "errors": errors, "cancelled": cancelled, "stopped": bool(stop_reason)}


# ─────────────────────────────────────────────────────────────
# REPROCESS previously-failed parses (the "failed parses queue", reprocessed)
# ─────────────────────────────────────────────────────────────
def reprocess_failed_parses(
    user_id:      int,
    db:           Session,
    access_token: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Re-attempt every failed_parses row for this user.

    Local-upload failures (stream is None) are re-read straight from disk.
    Drive-sourced failures (stream is set) need a live Google access_token
    to re-download — pass one in if available, otherwise those rows are
    reported as skipped rather than silently ignored.
    """
    from integrations.local_storage import list_resume_files, extract_text_from_file

    failed_rows = db.query(FailedParse).filter(FailedParse.user_id == user_id).all()
    if not failed_rows:
        return {"total": 0, "recovered": 0, "still_failed": 0, "errors": []}

    local_files = {f["filename"]: f["file_path"] for f in list_resume_files(user_id)}
    stream_by_sid = {row.source_file_id: row.stream for row in failed_rows}

    to_parse: List[Tuple[str, str, str]] = []
    errors: List[str] = []

    for row in failed_rows:
        if row.stream:
            if not access_token:
                errors.append(f"{row.file_name}: skipped (Drive-sourced, no access_token provided to reprocess)")
                continue
            from integrations.google_drive import get_file_mime_type, download_and_parse_resume
            mime_type = get_file_mime_type(access_token, row.source_file_id)
            if not mime_type:
                errors.append(f"{row.file_name}: could not look up file on Drive (deleted/moved?)")
                continue
            text, err = download_and_parse_resume(access_token, row.source_file_id, mime_type)
            if err or not text:
                errors.append(f"{row.file_name}: {err or 'could not re-download from Drive'}")
                continue
            to_parse.append((row.source_file_id, row.file_name, text))
        else:
            file_path = local_files.get(row.file_name)
            if not file_path:
                errors.append(f"{row.file_name}: local file no longer exists on disk")
                continue
            text = extract_text_from_file(file_path)
            if not text:
                errors.append(f"{row.file_name}: could not extract text")
                continue
            to_parse.append((row.source_file_id, row.file_name, text))

    if not to_parse:
        return {"total": len(failed_rows), "recovered": 0, "still_failed": len(failed_rows), "errors": errors}

    print(f"[Indexing] Reprocessing {len(to_parse)} previously-failed resume(s) for user {user_id}")
    parse_results, _cancelled, stop_reason = _parse_sequential(
        to_parse, user_id=user_id, cache=_load_parse_cache(db, user_id))
    if stop_reason:
        errors.append(stop_reason)

    recovered = 0
    for sid, fname, data, err in parse_results:
        stream = stream_by_sid.get(sid)
        if err:
            errors.append(f"Still failing: {fname}: {err}")
            _record_failed_parse(db, sid, fname, user_id, str(err), stream=stream)
            continue
        ok, msg = _upsert(sid, fname, data, user_id, db, stream=stream)
        if ok:
            recovered += 1
            print(f"[Indexing] Recovered: {msg}")
        else:
            errors.append(msg)

    return {
        "total":        len(failed_rows),
        "recovered":    recovered,
        "still_failed": len(failed_rows) - recovered,
        "errors":       errors,
    }
