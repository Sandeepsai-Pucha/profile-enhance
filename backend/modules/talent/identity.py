"""
services/candidate_identity.py
───────────────────────────────
Groups resumes (CandidateProfile rows) into people (Candidate rows).

A person can have several profiles — e.g. a Frontend, a Backend and a Full
Stack resume. Each stays its own CandidateProfile (never merged); they just
share a candidate_id so the matching pipeline can recommend the single
best-fitting profile per person.

Identity, strongest first:
  1. email  — normalised (trimmed, lower-cased)
  2. phone  — last 10 digits (ignores country code / formatting)
  3. none   — "file:<source_file_id>": the profile stays its own candidate.
Names alone are never used to merge — two different people can share one.

Pure data/DB logic, no AI calls.
"""

import os
import re
from typing import Optional

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from modules.talent.models import Candidate, CandidateProfile

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalise_email(value: Optional[str]) -> Optional[str]:
    email = (value or "").strip().lower()
    return email if _EMAIL_RE.match(email) else None


def normalise_phone(value: Optional[str]) -> Optional[str]:
    digits = re.sub(r"\D", "", value or "")
    return digits[-10:] if len(digits) >= 10 else None


def identity_key(profile: CandidateProfile) -> str:
    identity = (profile.page_index or {}).get("identity") or {}
    email = normalise_email(identity.get("email"))
    if email:
        return f"email:{email}"
    phone = normalise_phone(identity.get("phone"))
    if phone:
        return f"phone:{phone}"
    return f"file:{profile.source_file_id}"


def profile_role(profile: CandidateProfile) -> str:
    """Role this resume targets: its parsed current_role, else the file name."""
    role = (profile.current_role or "").strip()
    if role:
        return role[:256]
    return os.path.splitext(profile.file_name or "Profile")[0][:256]


def assign_candidate(db: Session, profile: CandidateProfile) -> Candidate:
    """
    Link a profile to its Candidate (creating one if needed) and refresh its
    profile_role. Idempotent; call after a profile is inserted or re-parsed.
    Flushes but does not commit — the caller owns the transaction.
    """
    key = identity_key(profile)
    identity = (profile.page_index or {}).get("identity") or {}

    candidate = db.query(Candidate).filter(
        Candidate.user_id == profile.user_id,
        Candidate.identity_key == key,
    ).first()
    if candidate is None:
        candidate = Candidate(user_id=profile.user_id, identity_key=key)
        db.add(candidate)

    # Keep the person's display details current with their latest resume
    candidate.name  = profile.candidate_name or identity.get("name") or candidate.name
    candidate.email = normalise_email(identity.get("email")) or candidate.email
    candidate.phone = (identity.get("phone") or candidate.phone or None)
    db.flush()

    previous_id = profile.candidate_id
    profile.candidate_id = candidate.id
    profile.profile_role = profile_role(profile)
    # indexed_at has onupdate=now() — linking a profile is not a re-parse, so
    # write its current value back explicitly to stop the UPDATE stamping it.
    if profile.indexed_at is not None:
        flag_modified(profile, "indexed_at")
    db.flush()

    # A re-parse can change identity (e.g. email fixed in the resume) —
    # drop the old candidate if this was its last profile.
    if previous_id and previous_id != candidate.id:
        _delete_if_empty(db, previous_id)
    return candidate


def _delete_if_empty(db: Session, candidate_id: int) -> None:
    still_used = db.query(CandidateProfile.id).filter(
        CandidateProfile.candidate_id == candidate_id
    ).first()
    if not still_used:
        db.query(Candidate).filter(Candidate.id == candidate_id).delete()
        db.flush()


def prune_orphan_candidates(db: Session, user_id: int) -> int:
    """Delete this user's candidates that no longer have any profiles."""
    used = {
        cid for (cid,) in db.query(CandidateProfile.candidate_id)
        .filter(CandidateProfile.user_id == user_id, CandidateProfile.candidate_id.isnot(None))
        .distinct()
    }
    orphans = db.query(Candidate).filter(Candidate.user_id == user_id)
    if used:
        orphans = orphans.filter(~Candidate.id.in_(used))
    count = orphans.delete(synchronize_session=False)
    db.flush()
    return count


def backfill_candidates(db: Session) -> int:
    """Link every profile that has no candidate yet (startup, idempotent)."""
    unlinked = db.query(CandidateProfile).filter(CandidateProfile.candidate_id.is_(None)).all()
    for profile in unlinked:
        assign_candidate(db, profile)
    db.commit()
    return len(unlinked)
