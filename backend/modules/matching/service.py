"""
modules/matching/service.py
───────────────────────────
Vector-less RAG Matching Pipeline (moved here from routers/pipeline.py).

  1. Load JD from DB
  2. Load the flow's indexed CandidateProfiles (flows/: stream filter, etc.)
  3. Experience pre-filter in SQL
  4. BM25 relevance + pre-filter → top-K candidates
  5. Programmatic match on top-K (using stored PageIndex trees, no LLM)
  6. One recommended profile per candidate
  7. Filter by min_score threshold
  8. Improvement suggestions for top-N (LLM)
  9. Executive summary (LLM) → PipelineResponse

The ranked candidates are returned, not stored. Each run is recorded in
match_runs (inputs + summary numbers) — see runs.py.
"""

import time
import concurrent.futures
from typing import List, Dict, Any, Tuple, Optional

from sqlalchemy.orm import Session

from flows import MatchOptions, get_policy
from integrations.ai.provider import resume_ai
from modules.auth.models import User
from modules.jobs.models import JobDescription
from modules.matching.profile_selection import select_best_profiles
from modules.matching.runs import recorded_run
from modules.matching.scoring import compute_match
from modules.talent.models import CandidateProfile
from shared.bm25 import BM25, build_jd_query
from shared.resume_chunking import parse_resume_chunked
from shared.schemas import (
    PipelineRequest, PipelineResponse,
    CandidateMatchResult, ParsedResume,
    WorkHistoryItem,
    PipelineStats, JDOut,
)

import os as _os

_ai = resume_ai()
parse_resume                     = _ai.parse_resume
MAX_RESUME_CHARS                 = _ai.MAX_RESUME_CHARS
match_resume_to_jd               = _ai.match_resume_to_jd
generate_improvement_suggestions = _ai.generate_improvement_suggestions
generate_interview_questions     = _ai.generate_interview_questions
generate_executive_summary       = _ai.generate_executive_summary

# How many candidates BM25 pre-selects before LLM deep-matching
BM25_PREFILTER_K = int(_os.getenv("BM25_PREFILTER_K", "50"))


class JDNotFoundError(LookupError):
    pass


class NoIndexedProfilesError(LookupError):
    pass


# ─────────────────────────────────────────────────────────────
# FALLBACK: live local resume loader (used when no profiles indexed)
# ─────────────────────────────────────────────────────────────
def _load_local_resumes(file_path: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    """
    Parse a local text file containing multiple resumes separated by ===RESUME N===.
    Returns (resumes, errors) with the same shape as fetch_all_resumes().
    """
    import re as _re
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        return [], [f"Local resumes file not found: {file_path}"]
    except Exception as e:
        return [], [f"Failed to read local resumes file: {e}"]

    parts = _re.split(r"===RESUME\s*\d+===", raw, flags=_re.IGNORECASE)
    resumes = []
    for i, part in enumerate(parts):
        text = part.strip()
        if not text:
            continue
        first_line = next((l.strip() for l in text.splitlines() if l.strip()), f"Candidate {i}")
        name = first_line.replace("Name:", "").strip() if first_line.lower().startswith("name:") else first_line
        resumes.append({
            "id":          f"local-{i}",
            "name":        f"{name}.txt",
            "text":        text,
            "webViewLink": "",
        })

    print(f"[Pipeline] Loaded {len(resumes)} resume(s) from local file (fallback): {file_path}")
    return resumes, []


# ─────────────────────────────────────────────────────────────
# HELPER: build a fake ParsedResume from a stored page_index tree
# ─────────────────────────────────────────────────────────────
def _page_index_to_resume_text(page_index: dict) -> str:
    """
    Serialise the stored PageIndex tree back to a readable text
    that match_resume_to_jd() can consume.
    """
    identity  = page_index.get("identity", {})
    skills    = page_index.get("skills", {})
    exp       = page_index.get("experience", {})
    edu       = page_index.get("education", {})
    narrative = page_index.get("narrative", {})

    lines: List[str] = []
    lines.append(f"Name: {identity.get('name', '')}")
    if identity.get("current_role"):
        lines.append(f"Current Role: {identity['current_role']}")
    if identity.get("experience_years"):
        lines.append(f"Experience: {identity['experience_years']} years")
    if identity.get("email"):
        lines.append(f"Email: {identity['email']}")

    all_skills = skills.get("all", [])
    if all_skills:
        lines.append(f"Skills: {', '.join(all_skills)}")

    if edu.get("summary"):
        lines.append(f"Education: {edu['summary']}")
    if edu.get("certifications"):
        lines.append(f"Certifications: {', '.join(edu['certifications'])}")

    for item in (exp.get("timeline") or []):
        title   = item.get("title", "")
        company = item.get("company", "")
        dur     = item.get("duration", "")
        lines.append(f"\n{title} at {company} ({dur})")
        for r in (item.get("key_responsibilities") or []):
            lines.append(f"  - {r}")

    if narrative.get("summary"):
        lines.append(f"\nSummary: {narrative['summary']}")

    return "\n".join(lines)


def _page_index_to_parsed_dict(page_index: dict) -> dict:
    """Convert stored page_index tree back to a parsed resume dict."""
    identity  = page_index.get("identity", {})
    skills    = page_index.get("skills", {})
    exp       = page_index.get("experience", {})
    edu       = page_index.get("education", {})
    narrative = page_index.get("narrative", {})

    work_history = [
        {
            "title":            item.get("title"),
            "company":          item.get("company"),
            "duration":         item.get("duration"),
            "responsibilities": item.get("key_responsibilities") or [],
        }
        for item in (exp.get("timeline") or [])
    ]

    return {
        "name":             identity.get("name", "Unknown"),
        "email":            identity.get("email"),
        "phone":            identity.get("phone"),
        "current_role":     identity.get("current_role"),
        "experience_years": identity.get("experience_years", 0),
        "skills":           skills.get("all", []),
        "education":        edu.get("summary"),
        "certifications":   edu.get("certifications", []),
        "work_history":     work_history,
        "summary":          narrative.get("summary"),
    }


# ─────────────────────────────────────────────────────────────
# HELPER: match one stored profile against JD (no LLM — pure DB data)
# ─────────────────────────────────────────────────────────────
def _match_profile(
    profile:        CandidateProfile,
    jd_data:        dict,
    jd_raw_text:    str,  # kept for signature compatibility; not used
    bm25_relevance: float = 0.0,  # 0-1, this candidate's BM25 score relative to the pool
) -> Tuple[Optional[CandidateMatchResult], Optional[str]]:
    """
    Programmatic matching from stored page_index — zero LLM calls.
    Skill comparison + experience + education scoring give deterministic results.
    """
    try:
        page_index  = profile.page_index or {}
        parsed_dict = _page_index_to_parsed_dict(page_index)

        candidate_skills = parsed_dict.get("skills", [])
        candidate_exp    = float(parsed_dict.get("experience_years") or 0)
        candidate_edu    = parsed_dict.get("education") or ""

        # Concatenate job titles/technologies/descriptions/responsibilities so
        # a skill demonstrated on the job (but not listed in the flat skills
        # array) still gets credit.
        timeline = (page_index.get("experience") or {}).get("timeline") or []
        # One line per title/description/bullet: the matcher only lets words
        # of a requirement count together when they're in the same bullet.
        work_history_text = "\n".join(
            line
            for item in timeline
            for line in [
                item.get("title") or "",
                item.get("technologies") or "",
                item.get("description") or "",
                *(item.get("key_responsibilities") or []),
            ]
            if line
        )

        # Programmatic match (no API call)
        match = compute_match(
            jd_data, candidate_skills, candidate_exp, candidate_edu,
            work_history_text = work_history_text,
            bm25_bonus         = bm25_relevance * 5.0,
            weights            = jd_data.get("weights"),
        )

        work_history = [
            WorkHistoryItem(
                title           = wh.get("title"),
                company         = wh.get("company"),
                duration        = wh.get("duration"),
                responsibilities= wh.get("responsibilities", []),
            )
            for wh in (parsed_dict.get("work_history") or [])
        ]

        resume_model = ParsedResume(
            name             = parsed_dict.get("name", "Unknown"),
            email            = parsed_dict.get("email"),
            phone            = parsed_dict.get("phone"),
            current_role     = parsed_dict.get("current_role"),
            experience_years = candidate_exp,
            skills           = candidate_skills,
            education        = parsed_dict.get("education"),
            certifications   = parsed_dict.get("certifications", []),
            work_history     = work_history,
            summary          = parsed_dict.get("summary"),
        )

        result = CandidateMatchResult(
            file_name        = profile.file_name,
            drive_file_id    = profile.source_file_id,
            drive_file_url   = "",
            parsed_resume    = resume_model,
            match_score      = match["match_score"],
            matched_skills   = match["matched_skills"],
            missing_skills   = match["missing_skills"],
            extra_skills     = match["extra_skills"],
            experience_match = match["experience_match"],
            ai_summary       = match["ai_summary"],
            improvement_suggestions = [],
            interview_questions     = [],
            skill_evidence   = match.get("skill_evidence", {}),
            score_breakdown  = match.get("score_breakdown"),
            candidate_id     = profile.candidate_id,
            profile_id       = profile.id,
            profile_role     = profile.profile_role or profile.current_role,
        )
        return result, None

    except Exception as e:
        return None, f"{profile.file_name}: {e}"


# ─────────────────────────────────────────────────────────────
# LEGACY HELPER: process one raw resume file (fallback path)
# ─────────────────────────────────────────────────────────────
def _process_one_resume(
    file_meta:   Dict[str, Any],
    jd_data:     Dict[str, Any],
    jd_obj:      JobDescription,
    jd_raw_text: str = "",
) -> Tuple[Optional[CandidateMatchResult], Optional[str]]:
    try:
        resume_text = file_meta["text"]
        parsed      = parse_resume_chunked(parse_resume, resume_text, resume_label=file_meta.get("name", ""),
                                            chunk_chars=MAX_RESUME_CHARS)
        match       = match_resume_to_jd(jd_data, parsed, resume_text, jd_raw_text)

        work_history = [
            WorkHistoryItem(
                title           = wh.get("title"),
                company         = wh.get("company"),
                duration        = wh.get("duration"),
                responsibilities= wh.get("responsibilities", []),
            )
            for wh in (parsed.get("work_history") or [])
        ]
        resume_model = ParsedResume(
            name             = parsed.get("name", "Unknown"),
            email            = parsed.get("email"),
            phone            = parsed.get("phone"),
            current_role     = parsed.get("current_role"),
            experience_years = float(parsed.get("experience_years") or 0),
            skills           = parsed.get("skills", []),
            education        = parsed.get("education"),
            certifications   = parsed.get("certifications", []),
            work_history     = work_history,
            summary          = parsed.get("summary"),
        )
        result = CandidateMatchResult(
            file_name       = file_meta["name"],
            drive_file_id   = file_meta["id"],
            drive_file_url  = file_meta.get("webViewLink", ""),
            parsed_resume   = resume_model,
            match_score     = match["match_score"],
            matched_skills  = match["matched_skills"],
            missing_skills  = match["missing_skills"],
            extra_skills    = match["extra_skills"],
            experience_match= match["experience_match"],
            ai_summary      = match["ai_summary"],
            improvement_suggestions = [],
            interview_questions     = [],
        )
        return result, None
    except Exception as e:
        return None, f"{file_meta.get('name', 'Unknown')}: {e}"


# ─────────────────────────────────────────────────────────────
# The pipeline
# ─────────────────────────────────────────────────────────────
def run_matching(
    payload:      PipelineRequest,
    db:           Session,
    current_user: User,
) -> PipelineResponse:
    """
    Run the Matching Pipeline for one JD. Raises JDNotFoundError,
    UnknownFlowError or NoIndexedProfilesError for bad requests.
    """
    start_time = time.time()
    errors: List[str] = []

    # ── Step 1: Load JD ──────────────────────────────────────
    jd_obj = db.query(JobDescription).filter(
        JobDescription.id         == payload.jd_id,
        JobDescription.uploaded_by == current_user.id,
    ).first()

    if not jd_obj:
        raise JDNotFoundError(payload.jd_id)

    policy = get_policy(payload.flow)   # UnknownFlowError → 422
    defaults = policy.default_weights

    with recorded_run(db, current_user.id, jd_obj, policy.name, payload) as run:
        jd_raw_text = jd_obj.jd_text or ""
        jd_data = {
            "title":              jd_obj.title,
            "jd_summary":         jd_obj.jd_summary or jd_obj.title,
            "required_skills":    jd_obj.required_skills or [],
            "nice_to_have_skills": jd_obj.nice_to_have_skills or [],
            "experience_min":     jd_obj.experience_min,
            "experience_max":     jd_obj.experience_max,
            "education_required": jd_obj.education_required,
            "responsibilities":   jd_obj.responsibilities or [],
            # Per-JD scoring weights (see modules/matching/scoring.py) — fall
            # back to the flow's defaults for JDs created before weights became
            # configurable (column is NULL).
            "weights": {
                "skills":       jd_obj.weight_skills       if jd_obj.weight_skills       is not None else defaults["skills"],
                "experience":   jd_obj.weight_experience   if jd_obj.weight_experience   is not None else defaults["experience"],
                "nice_to_have": jd_obj.weight_nice_to_have if jd_obj.weight_nice_to_have is not None else defaults["nice_to_have"],
                "education":    jd_obj.weight_education    if jd_obj.weight_education    is not None else defaults["education"],
            },
        }

        if not jd_data["required_skills"]:
            print(f"[Pipeline] WARNING: JD '{jd_obj.title}' has no required_skills — using raw text fallback.")

        # ── Step 2: Load the flow's profiles (with optional stream filter) ──
        profile_query = policy.candidate_query(
            db, current_user.id, MatchOptions(streams=list(payload.streams or []))
        )

        total_files_found = profile_query.count()
        if not total_files_found:
            # No indexed profiles — tell the user to run the indexing pipeline first
            raise NoIndexedProfilesError(
                "No indexed candidate profiles found. "
                "Go to 'Index Resumes' and click 'Run Index Pipeline' to index resumes from "
                "your Google Drive folder before running the matching pipeline."
            )

        run.record_pool(total_files_found, jd_data["weights"])

        # ── Experience pre-filter (in SQL, before any matching/LLM work) ──
        # Candidates below the JD's minimum experience are excluded outright, and
        # far over-qualified ones (> experience_max + 8) too. Done in the query so
        # excluded rows (and their page_index JSON) are never loaded. The JD
        # parser stores 0 / 99 when no experience is stated — those bounds are
        # skipped so an unspecified requirement filters nobody.
        exp_min = float(jd_data.get("experience_min") or 0)
        exp_max = float(jd_data.get("experience_max") or 99)
        if exp_min > 0:
            profile_query = profile_query.filter(CandidateProfile.experience_years >= exp_min)
        if exp_max < 99:
            profile_query = profile_query.filter(CandidateProfile.experience_years <= exp_max + 8.0)

        profiles: List[CandidateProfile] = profile_query.all()
        all_results: List[CandidateMatchResult] = []

        excluded = total_files_found - len(profiles)
        if excluded:
            print(
                f"[Pipeline] Experience pre-filter ({exp_min:g}–{exp_max:g} yrs): "
                f"excluded {excluded} profile(s), {len(profiles)} proceed to matching"
            )

        if not profiles:
            # Nobody meets the experience requirement — skip matching and the LLM
            # calls entirely, and say why instead of returning a silent empty list.
            errors.append(
                f"None of the {total_files_found} profile(s) meet this JD's experience "
                f"requirement ({exp_min:g}{'–' + format(exp_max, 'g') if exp_max < 99 else '+'} years)."
            )
            run.complete(profiles_scored=0, candidates_total=0, above_threshold=0,
                         top=[], errors=errors, duration=time.time() - start_time)
            return PipelineResponse(
                run_id            = run.id,
                jd                = JDOut.model_validate(jd_obj),
                top_candidates    = [],
                executive_summary = "",
                stats = PipelineStats(
                    total_files_found     = total_files_found,
                    total_parsed          = 0,
                    total_above_threshold = 0,
                    processing_time_secs  = round(time.time() - start_time, 1),
                ),
                errors = errors,
            )

        print(f"[Pipeline] Matching {len(profiles)} indexed profiles (programmatic, no LLM)")

        # ── BM25: always scored, used both to pre-filter large pools AND
        # as a relevance signal folded into each candidate's match score
        # (see compute_match's bm25_bonus) so otherwise-tied candidates
        # (same skill/experience/education profile) still differentiate.
        bm25 = BM25()
        bm25.fit([p.bm25_corpus or "" for p in profiles])
        jd_query   = build_jd_query(jd_data)
        raw_scores = bm25.get_scores(jd_query)
        max_score  = max(raw_scores) if raw_scores else 0.0

        if len(profiles) > BM25_PREFILTER_K:
            top_k_indices = {idx for idx, _ in bm25.get_top_k(jd_query, k=BM25_PREFILTER_K)}
            print(f"[Pipeline] BM25 pre-filter: {len(profiles)} → {len(top_k_indices)} candidates")
        else:
            top_k_indices = set(range(len(profiles)))

        # Score shortlisted profiles — pure Python, instant
        for i, profile in enumerate(profiles):
            if i not in top_k_indices:
                continue
            relevance = (raw_scores[i] / max_score) if max_score > 0 else 0.0
            result, err = _match_profile(profile, jd_data, jd_raw_text, bm25_relevance=relevance)
            if err:
                errors.append(err)
            elif result:
                all_results.append(result)

        # Log scores for debugging
        score_log = sorted(
            [(r.parsed_resume.name, r.match_score) for r in all_results],
            key=lambda x: x[1], reverse=True
        )
        print(f"[Pipeline] Scores: {score_log}")

        # ── Multi-profile: one recommended profile per candidate ──
        # Every profile was scored independently above; a person with several
        # resumes (Frontend / Backend / Full Stack ...) now keeps only their
        # best-scoring one (deterministic tie-break — see profile_selection.py),
        # with the others attached as alternate_profiles. Done BEFORE the
        # threshold and top-N so one person never takes several slots.
        best_per_candidate = select_best_profiles(
            all_results, {p.id: p.indexed_at for p in profiles}
        )
        if len(best_per_candidate) < len(all_results):
            print(f"[Pipeline] Grouped {len(all_results)} profiles into "
                  f"{len(best_per_candidate)} candidates")

        # ── Step 5: Filter by min_score ───────────────────────────
        above_threshold = [r for r in best_per_candidate if r.match_score >= payload.min_score]

        if not above_threshold and best_per_candidate:
            ranked_all  = sorted(best_per_candidate, key=lambda r: r.match_score, reverse=True)
            best_score  = ranked_all[0].match_score
            errors.append(
                f"No candidates scored ≥ {payload.min_score:.0f}%. "
                f"Showing best available result(s) instead (top score: {best_score:.0f}%). "
                "Consider lowering the minimum match score slider."
            )
            above_threshold = ranked_all[:payload.top_n]

        print(f"[Pipeline] threshold={payload.min_score} | above={len(above_threshold)} / {len(best_per_candidate)}")

        # ── Steps 6+7+8: Top-N enrichment ─────────────────────────
        ranked = sorted(above_threshold, key=lambda r: r.match_score, reverse=True)
        top_n  = ranked[: payload.top_n]

        # ── Step 6: Parallel improvement suggestions only ────────────
        def _enrich_candidate(candidate: CandidateMatchResult) -> CandidateMatchResult:
            parsed = candidate.parsed_resume
            resume_data = {
                "name":         parsed.name,
                "current_role": parsed.current_role,
                "skills":       parsed.skills,
            }

            candidate.improvement_suggestions = generate_improvement_suggestions(
                jd_data        = jd_data,
                resume_data    = resume_data,
                missing_skills = candidate.missing_skills,
                match_score    = candidate.match_score,
            )
            candidate.interview_questions = []
            print(f"[Pipeline] Suggestions OK for {parsed.name}: "
                  f"{len(candidate.improvement_suggestions)} suggestions")
            return candidate

        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
            top_n = list(executor.map(_enrich_candidate, top_n))

        # ── Step 9: Executive summary ─────────────────────────────
        summary_data = [
            {
                "name":           c.parsed_resume.name,
                "current_role":   c.parsed_resume.current_role or "Unknown",
                "score":          c.match_score,
                "matched_skills": c.matched_skills,
                "missing_skills": c.missing_skills,
            }
            for c in top_n
        ]
        executive_summary = generate_executive_summary(
            jd_obj.title, jd_data["jd_summary"], summary_data
        )

        elapsed = round(time.time() - start_time, 1)
        run.complete(
            profiles_scored  = len(all_results),
            candidates_total = len(best_per_candidate),
            above_threshold  = len(above_threshold),
            top              = top_n,
            errors           = errors,
            duration         = elapsed,
        )

        return PipelineResponse(
            run_id          = run.id,
            jd              = JDOut.model_validate(jd_obj),
            top_candidates  = top_n,
            executive_summary = executive_summary,
            stats = PipelineStats(
                total_files_found     = total_files_found,
                total_parsed          = len(all_results),
                total_above_threshold = len(above_threshold),
                processing_time_secs  = elapsed,
                total_candidates      = len(best_per_candidate),
            ),
            errors = errors,
        )
