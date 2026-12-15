"""
services/profile_selection.py
──────────────────────────────
Multi-profile support: pick ONE recommended profile per candidate.

A candidate can have several profiles (e.g. Frontend / Backend / Full Stack
resumes). Every profile is scored against the JD independently by the
existing matcher; this module then groups the scored results by candidate
and keeps the best one — deterministic backend logic, no LLM.

Selection rule per candidate:
  1. Highest match_score wins.
  2. Near-tie: profiles within SIMILAR_SCORE_MARGIN points of the top score
     are compared on
        more required skills matched  →  higher score  →
        newer resume (indexed_at)     →  lower profile id
     so the pick never depends on DB row order. selection_note explains it.
Profiles are never merged — the winner's own score/skills are reported and
the others are listed as alternate_profiles.
"""

from datetime import datetime
from typing import Dict, List, Optional

from shared.schemas import AlternateProfile, CandidateMatchResult

SIMILAR_SCORE_MARGIN = 2.0


def _ts(value: Optional[datetime]) -> float:
    return value.timestamp() if value else 0.0


def _tie_note(
    best:       CandidateMatchResult,
    runner_up:  CandidateMatchResult,
    indexed_at: Dict[int, Optional[datetime]],
) -> str:
    """Explain which rule separated the pick from the closest other profile."""
    rival = f"{runner_up.profile_role or runner_up.file_name} ({runner_up.match_score:.0f}%)"
    if len(best.matched_skills) != len(runner_up.matched_skills):
        reason = (f"it matches more required skills "
                  f"({len(best.matched_skills)} vs {len(runner_up.matched_skills)})")
    elif best.match_score != runner_up.match_score:
        reason = "it has the higher score"
    elif _ts(indexed_at.get(best.profile_id)) != _ts(indexed_at.get(runner_up.profile_id)):
        reason = "it is the newer resume"
    else:
        reason = "both are identical — kept the earliest indexed profile"
    return f"Close score with {rival} — recommended this profile because {reason}."


def select_best_profiles(
    results:    List[CandidateMatchResult],
    indexed_at: Dict[int, Optional[datetime]],   # profile_id → indexed_at
) -> List[CandidateMatchResult]:
    """Return one result per candidate (its recommended profile), others attached as alternates."""
    groups: Dict[str, List[CandidateMatchResult]] = {}
    for r in results:
        # No candidate link (shouldn't happen after backfill) → treat as its own person
        key = f"c{r.candidate_id}" if r.candidate_id is not None else f"p{r.profile_id}"
        groups.setdefault(key, []).append(r)

    selected: List[CandidateMatchResult] = []
    for group in groups.values():
        if len(group) == 1:
            selected.append(group[0])
            continue

        top_score = max(r.match_score for r in group)
        near = sorted(
            (r for r in group if top_score - r.match_score <= SIMILAR_SCORE_MARGIN),
            key=lambda r: (
                -len(r.matched_skills),
                -r.match_score,
                -_ts(indexed_at.get(r.profile_id)),
                r.profile_id or 0,
            ),
        )
        best = near[0]

        others = sorted((r for r in group if r is not best), key=lambda r: -r.match_score)
        best.alternate_profiles = [
            AlternateProfile(
                profile_id    = r.profile_id or 0,
                file_name     = r.file_name,
                drive_file_id = r.drive_file_id,
                profile_role  = r.profile_role,
                match_score   = r.match_score,
                matched_count = len(r.matched_skills),
            )
            for r in others
        ]
        if len(near) > 1:
            best.selection_note = _tie_note(best, near[1], indexed_at)
        selected.append(best)
    return selected
