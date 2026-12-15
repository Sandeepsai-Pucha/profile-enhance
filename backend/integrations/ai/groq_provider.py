"""
services/groq_service.py
────────────────────────
Drop-in replacement for ai_service.py using Groq API.

Same function signatures as ai_service.py — switch via AI_PROVIDER env var:

    AI_PROVIDER=groq   # use this file
    AI_PROVIDER=gemini # use ai_service.py (default)

Config env vars:
    GROQ_API_KEY=gsk_...
    GROQ_MODEL=qwen/qwen3.8-27b       (default; llama-3.1-8b-instant was retired)
    GROQ_TPM_LIMIT=8000               tokens/minute of your Groq plan (per model)
    GROQ_RPM_LIMIT=30                 requests/minute of your Groq plan (per model)
    GROQ_FALLBACK_MODELS=             optional, comma-separated. Groq limits are
                                      per model, so calls spill over to the next
                                      model when GROQ_MODEL's minute budget is
                                      full or its quota is exhausted.
"""

import json
import re
import os
from typing import List, Dict, Any, Optional

import groq
from groq import Groq

from integrations.ai.groq_retry import (
    call_groq_with_retry, GroqRateLimiter, GroqRetryExhausted,
)

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL   = os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b")
GROQ_FALLBACK_MODELS = [m.strip() for m in os.getenv("GROQ_FALLBACK_MODELS", "").split(",") if m.strip()]

# 60s per HTTP call (SDK default is 600s) — a hung request shouldn't stall an
# indexing run for 10 minutes. The SDK's own retries are disabled because
# call_groq_with_retry() handles them (with rate-limit awareness).
_client = Groq(api_key=GROQ_API_KEY, timeout=60.0, max_retries=0)

# Account-level rate limits (per model). Proactively throttled in
# _call_groq() below, on top of the reactive retry-on-429 handling.
GROQ_TPM_LIMIT = int(os.getenv("GROQ_TPM_LIMIT", "8000"))
GROQ_RPM_LIMIT = int(os.getenv("GROQ_RPM_LIMIT", "30"))
# Output-tokens-per-minute — a SEPARATE, much tighter cap on Groq's free tier
# (1,000/min per model at time of writing; the 429 message names it "OTPM").
# For resume parsing this, not total TPM, is the real throughput ceiling.
# Set 0 to disable (e.g. on Dev Tier if your plan has no output cap).
GROQ_OTPM_LIMIT = int(os.getenv("GROQ_OTPM_LIMIT", "1000"))
_rate_limiters: Dict[str, GroqRateLimiter] = {
    m: GroqRateLimiter(tpm_limit=GROQ_TPM_LIMIT, rpm_limit=GROQ_RPM_LIMIT)
    for m in [GROQ_MODEL, *GROQ_FALLBACK_MODELS]
}
_output_limiters: Dict[str, Optional[GroqRateLimiter]] = {
    m: GroqRateLimiter(tpm_limit=GROQ_OTPM_LIMIT) if GROQ_OTPM_LIMIT > 0 else None
    for m in [GROQ_MODEL, *GROQ_FALLBACK_MODELS]
}
# Running average of real completion sizes per call label (parse_resume,
# match_resume, ...) — used to reserve output budget realistically instead
# of reserving the full max_tokens, which would serialise every call.
_avg_completion: Dict[str, float] = {}


def _expected_output(label: str, max_tokens: int) -> int:
    kind = label.split(" [")[0] or "call"
    return int(min(max_tokens, _avg_completion.get(kind, max_tokens * 0.4)))


def _record_output(label: str, completion_tokens: int) -> None:
    kind = label.split(" [")[0] or "call"
    prev = _avg_completion.get(kind)
    _avg_completion[kind] = completion_tokens if prev is None else prev * 0.7 + completion_tokens * 0.3

# ── Resume parse sizing ──────────────────────────────────────
# Groq rejects any single request whose prompt + max_tokens exceeds the TPM
# limit, so the resume chunk size is DERIVED from the limit rather than
# hard-coded. (The old fixed 20,000 chars + 4,096 max_tokens ≈ 9,000 tokens
# could never fit a 6,000 TPM plan — every long resume failed.)
_CHARS_PER_TOKEN       = 3.5     # resumes are symbol/number-dense; 4.0 under-counts
_PARSE_PROMPT_OVERHEAD = 400     # instruction tokens + safety margin
RESUME_MAX_TOKENS          = 2048   # compact output (indexing / matching)
RESUME_MAX_TOKENS_DETAILED = 3000   # full bullet lists (resume formatter)


def _chars_budget(max_tokens: int) -> int:
    input_tokens = GROQ_TPM_LIMIT - max_tokens - _PARSE_PROMPT_OVERHEAD
    return int(max(4000, min(20000, input_tokens * _CHARS_PER_TOKEN)))


MAX_RESUME_CHARS          = _chars_budget(RESUME_MAX_TOKENS)           # ≈19k chars on 8k TPM, ≈12k on 6k
MAX_RESUME_CHARS_DETAILED = _chars_budget(RESUME_MAX_TOKENS_DETAILED)  # ≈16k chars on 8k TPM, ≈9k on 6k


def _estimate_tokens(text: str) -> int:
    """
    Rough pre-call estimate used only to decide whether to throttle BEFORE
    sending a request. Corrected with the real usage.total_tokens Groq
    returns after every call — see record_usage() below.
    """
    return max(1, int(len(text) / _CHARS_PER_TOKEN))


# ─────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────
def _clean_json(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"\s*```$",           "", text, flags=re.MULTILINE)
    return text.strip()


def _repair_truncated_json(text: str) -> Optional[str]:
    """
    Salvage JSON that was cut off mid-way (output hit max_tokens): drop the
    trailing incomplete value and close any open brackets. Returns None if
    nothing usable can be recovered.
    """
    starts = [i for i in (text.find("{"), text.find("[")) if i != -1]
    if not starts:
        return None
    text = text[min(starts):]

    stack: List[str] = []
    in_str = escaped = False
    last_safe = None   # (cut_index, closers_needed_at_that_point)
    for i, ch in enumerate(text):
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if stack:
                stack.pop()
            if not stack:
                return text[: i + 1]
            last_safe = (i + 1, list(stack))
        elif ch == ",":
            last_safe = (i, list(stack))

    if last_safe is None:
        return None
    cut, closers = last_safe
    return text[:cut] + "".join(reversed(closers))


def _parse_json(raw: str, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(_clean_json(raw))
    except (json.JSONDecodeError, ValueError):
        pass
    # Bracket-aware extraction first: handles prose around the JSON AND
    # truncation. (A greedy regex on truncated output would grab an inner
    # array like the skills list and return that instead of the object.)
    repaired = _repair_truncated_json(raw)
    if repaired:
        try:
            return json.loads(repaired)
        except Exception:
            pass
    match = re.search(r"(\{.*\}|\[.*\])", raw, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except Exception:
            pass
    return fallback


def _failed_generation(e: "groq.BadRequestError") -> Optional[str]:
    """JSON-mode validation failures carry the model's raw output in the error body."""
    body = getattr(e, "body", None)
    if isinstance(body, dict):
        err = body.get("error", body)
        if isinstance(err, dict) and err.get("code") == "json_validate_failed":
            return err.get("failed_generation") or ""
    return None


_total_prompt_tokens     = 0
_total_completion_tokens = 0
_total_calls             = 0

# "Minified" matters: left alone the model pretty-prints, and indentation +
# line breaks were ~20% of every response's (rate-limited) output tokens.
_JSON_SYSTEM = ("You are a precise data-extraction engine. Reply with a single valid, "
                "minified JSON object only (no indentation, no line breaks).")

# Reasoning models bill their hidden "thinking" as completion tokens and
# count it against TPM — for extraction/scoring that's pure waste, so turn
# it off (Qwen3) or down to the minimum (gpt-oss). Override with
# GROQ_REASONING_EFFORT if a model family needs something else.
GROQ_REASONING_EFFORT = os.getenv("GROQ_REASONING_EFFORT", "").strip().lower()


def _reasoning_kwargs(model: str) -> Dict[str, Any]:
    name = model.lower()
    if name.startswith("qwen/qwen3") or name.startswith("qwen3"):
        return {"reasoning_effort": GROQ_REASONING_EFFORT or "none"}
    if name.startswith("openai/gpt-oss"):
        return {"reasoning_effort": GROQ_REASONING_EFFORT or "low", "include_reasoning": False}
    return {}


def _call_groq(prompt: str, max_tokens: int = 1024, label: str = "", json_mode: bool = False) -> str:
    """
    Send a prompt to Groq, log token usage, and return the text response.

    Rate-limit protection:
      1. Proactive: wait_for_budget() sleeps beforehand if this call would
         exceed the model's TPM/RPM limits (also synced from Groq's own
         x-ratelimit-* headers after every call).
      2. Reactive: call_groq_with_retry() retries on a 429 (honoring
         Retry-After) or transient 5xx/connection/timeout error. Raises
         GroqRetryExhausted (or GroqQuotaExhausted for daily quota) — NOT
         caught here unless a fallback model is configured; it propagates
         to the caller (see parse_resume / indexing_service.py).

    json_mode=True uses Groq's JSON mode (response_format=json_object): no
    markdown fences or chatter, so fewer wasted output tokens and no parse
    failures from prose. If Groq rejects the output as invalid JSON (usually
    truncation at max_tokens) the raw generation from the error is returned
    so _parse_json() can repair it — no second paid call.
    """
    global _total_prompt_tokens, _total_completion_tokens, _total_calls

    messages = [{"role": "user", "content": prompt}]
    if json_mode:
        messages.insert(0, {"role": "system", "content": _JSON_SYSTEM})
    estimated_tokens = _estimate_tokens(prompt) + max_tokens + (30 if json_mode else 0)

    models = [GROQ_MODEL, *GROQ_FALLBACK_MODELS]

    # Spill-over: start with the first model that has minute budget free
    # right now; only block (on the primary) when none does.
    expected_out = _expected_output(label, max_tokens)

    def _try_both(m):
        tok = _rate_limiters[m].try_reserve(estimated_tokens)
        if tok is None:
            return None, None
        out_lim = _output_limiters[m]
        out_tok = out_lim.try_reserve(expected_out) if out_lim else None
        if out_lim and out_tok is None:
            _rate_limiters[m].record_usage(tok, 0)   # release — this model is output-capped right now
            return None, None
        return tok, out_tok

    start, reservation, out_reservation = 0, None, None
    if len(models) > 1:
        for i, m in enumerate(models):
            reservation, out_reservation = _try_both(m)
            if reservation is not None:
                start = i
                break

    for idx in range(start, len(models)):
        model   = models[idx]
        limiter = _rate_limiters[model]
        out_lim = _output_limiters[model]
        if reservation is None:
            if out_lim:
                out_reservation = out_lim.wait_for_budget(expected_out, label=f"{label} (output)")
            reservation = limiter.wait_for_budget(estimated_tokens, label=label)

        def _do_call(model=model):
            kwargs = dict(model=model, messages=messages, temperature=0.1, max_tokens=max_tokens)
            kwargs.update(_reasoning_kwargs(model))
            if json_mode:
                kwargs["response_format"] = {"type": "json_object"}
            return _client.chat.completions.with_raw_response.create(**kwargs)

        try:
            raw = call_groq_with_retry(_do_call, label=label)
        except groq.BadRequestError as e:
            generation = _failed_generation(e) if json_mode else None
            if generation is None:
                raise
            print(f"[Groq] {label or 'call'}: JSON-mode validation failed — repairing raw output")
            return generation
        except (GroqRetryExhausted, groq.NotFoundError) as e:
            # NotFoundError = model retired/renamed by Groq (this is what
            # happened to llama-3.1-8b-instant) — no point retrying it.
            if isinstance(e, groq.NotFoundError):
                print(f"[Groq] {label or 'call'}: model '{model}' not found — update GROQ_MODEL in .env")
            limiter.record_usage(reservation, 0)
            if out_lim and out_reservation is not None:
                out_lim.record_usage(out_reservation, 0)
            reservation = out_reservation = None
            if idx + 1 < len(models):
                print(f"[Groq] {label or 'call'}: {model} unavailable — falling back to {models[idx + 1]}")
                continue
            raise

        limiter.sync_from_headers(raw.headers)
        completion = raw.parse()
        break

    choice = completion.choices[0]
    usage  = completion.usage
    if usage:
        limiter.record_usage(reservation, usage.total_tokens)
        if out_lim and out_reservation is not None:
            out_lim.record_usage(out_reservation, usage.completion_tokens)
        _record_output(label, usage.completion_tokens)
        _total_prompt_tokens     += usage.prompt_tokens
        _total_completion_tokens += usage.completion_tokens
        _total_calls             += 1
        print(
            f"[Groq] {label or 'call'} | model={model} | "
            f"prompt={usage.prompt_tokens} | "
            f"completion={usage.completion_tokens} | "
            f"total={usage.total_tokens} | "
            f"session_total={_total_prompt_tokens + _total_completion_tokens} tokens "
            f"({_total_calls} calls)"
            + (" | TRUNCATED (hit max_tokens)" if choice.finish_reason == "length" else "")
        )

    return choice.message.content or ""


# ═══════════════════════════════════════════════════════════════ #
#                   1. PARSE JOB DESCRIPTION                      #
# ═══════════════════════════════════════════════════════════════ #
def parse_jd(jd_text: str) -> Dict[str, Any]:
    prompt = f"""You are a senior HR analyst. Analyse this Job Description and return ONLY a
valid JSON object with EXACTLY this structure (no extra keys, no markdown):

{{
  "required_skills":     ["skill1", "skill2"],
  "nice_to_have_skills": ["skill1", "skill2"],
  "experience_min":      0,
  "experience_max":      99,
  "education_required":  "Bachelor's degree in Computer Science or equivalent",
  "employment_type":     "Full-time",
  "location":            "Remote / Hybrid – City, Country",
  "responsibilities":    ["responsibility 1", "responsibility 2"],
  "benefits":            ["benefit 1", "benefit 2"],
  "salary_range":        "$100k – $130k",
  "jd_summary":          "2-sentence plain-English summary of the role"
}}

Rules:
- required_skills: must-have technical and soft skills
- nice_to_have_skills: "preferred" / "bonus" skills only
- experience_min / experience_max: integer years (0 / 99 if not stated)
- employment_type: one of Full-time | Part-time | Contract | Internship | Freelance
- location: exactly as stated or "Not specified"
- education_required: null if not mentioned
- salary_range: null if not mentioned
- Return ONLY the JSON object — no explanation, no markdown

Job Description:
{jd_text}
"""
    try:
        raw  = _call_groq(prompt, label="parse_jd", json_mode=True)
        data = _parse_json(raw, {})
        for key in ("required_skills", "nice_to_have_skills", "responsibilities", "benefits"):
            if not isinstance(data.get(key), list):
                data[key] = []
        data.setdefault("experience_min", 0)
        data.setdefault("experience_max", 99)
        return data
    except Exception as e:
        print(f"[Groq] parse_jd failed: {e}")
        return {
            "required_skills": [], "nice_to_have_skills": [],
            "experience_min": 0, "experience_max": 99,
            "education_required": None, "employment_type": None,
            "location": None, "responsibilities": [], "benefits": [],
            "salary_range": None, "jd_summary": None,
        }


# ═══════════════════════════════════════════════════════════════
# 2. PARSE RESUME
# ═══════════════════════════════════════════════════════════════
# Compact schema description instead of a full example JSON object — the
# model doesn't need sample values to copy, and every example token was
# being paid for on every resume. Output size is capped per field (bullets
# per role, words per bullet) because output tokens are what blow the TPM
# budget; the free-text "summary" paragraph is no longer requested (it
# duplicated summary_points) and is derived locally instead.
_RESUME_PROMPT = """Extract this resume as JSON with these keys:
name, email, phone, current_role (most recent title),
experience_years (number: total professional years),
skills (array: every technical skill, tool, platform and soft skill mentioned anywhere; short canonical names, no duplicates),
education (string, one line: "Degree, Institution (Year)"; multiple degrees separated by "; "),
certifications (array of strings),
work_history (array, most recent first; each item: title, company, duration, technologies (comma-separated string), description (one sentence), responsibilities (array)),
summary_points (array: points from the profile/summary section).
{limits}
Use null / [] / 0 for anything missing. Never invent data.

Resume:
{text}"""

_COMPACT_LIMITS = (
    "Keep it concise: description <= 15 words; responsibilities <= 4 per role "
    "(most important first), each <= 12 words; summary_points <= 4, each <= 20 words."
)
_DETAILED_LIMITS = (
    "Keep every responsibility bullet of every role (lightly shortened if long). "
    "If the summary is a paragraph, split it into sentences for summary_points."
)


def _parse_resume(resume_text: str, resume_label: str, detailed: bool) -> Dict[str, Any]:
    limit      = MAX_RESUME_CHARS_DETAILED if detailed else MAX_RESUME_CHARS
    truncated  = resume_text[:limit]
    call_label = f"parse_resume [{resume_label}]" if resume_label else "parse_resume"
    prompt     = _RESUME_PROMPT.format(
        limits=_DETAILED_LIMITS if detailed else _COMPACT_LIMITS, text=truncated,
    )

    # No try/except-and-fall-back-to-empty-profile here on purpose: a resume
    # that fails to parse (rate limit exhausted, unparseable response, etc.)
    # must surface as a real failure so the caller (indexing_service.py)
    # logs it and records it in the failed_parses table — NOT get silently
    # written to the DB as a blank "Unknown" profile with no skills.
    raw  = _call_groq(
        prompt,
        max_tokens=RESUME_MAX_TOKENS_DETAILED if detailed else RESUME_MAX_TOKENS,
        label=call_label,
        json_mode=True,
    )
    data = _parse_json(raw, None)

    if not isinstance(data, dict) or not data.get("name"):
        raise ValueError(f"{call_label}: Groq returned no usable resume data (empty/unparseable JSON response).")

    for key in ("skills", "certifications", "work_history", "summary_points"):
        if not isinstance(data.get(key), list):
            data[key] = []
    try:
        data["experience_years"] = float(data.get("experience_years") or 0)
    except (TypeError, ValueError):
        data["experience_years"] = 0.0
    if not data.get("summary"):
        data["summary"] = " ".join(str(p) for p in data["summary_points"]) or None
    return data


def parse_resume(resume_text: str, resume_label: str = "") -> Dict[str, Any]:
    """Compact parse — used by indexing and the matching pipeline."""
    return _parse_resume(resume_text, resume_label, detailed=False)


def parse_resume_detailed(resume_text: str, resume_label: str = "") -> Dict[str, Any]:
    """Full-detail parse (every bullet) — used by the resume formatter."""
    return _parse_resume(resume_text, resume_label, detailed=True)


# ═══════════════════════════════════════════════════════════════
# 2b. ENHANCE THIN PROFILE SUMMARIES
# ═══════════════════════════════════════════════════════════════
def enhance_profile_summary(
    resume_data:     Dict[str, Any],
    existing_points: List[str],
    min_new:         int = 7,
) -> List[str]:
    """
    If the resume's Profile Summary has fewer than 3 points, generate
    `min_new` additional points from the candidate's Work Experience /
    Key Projects and append them to the existing ones.
    """
    if len(existing_points) >= 3:
        return existing_points

    work_history = resume_data.get("work_history") or []
    if not work_history:
        return existing_points

    history_lines = [
        f"- {wh.get('title') or ''} at {wh.get('company') or ''} "
        f"| Technologies: {wh.get('technologies') or ''} "
        f"| {wh.get('description') or ''} "
        f"| Responsibilities: {'; '.join(wh.get('responsibilities') or [])}"
        for wh in work_history
    ]

    prompt = f"""You are a professional resume writer. This candidate's Profile Summary
section is too thin (only {len(existing_points)} point(s)). Write exactly {min_new}
additional, distinct professional summary bullet points based on their Work Experience
and Key Projects below.

Existing Profile Summary points (do NOT repeat these — complement them):
{chr(10).join(f"- {p}" for p in existing_points) or "(none)"}

Candidate's Current Role: {resume_data.get('current_role') or 'Not specified'}
Total Experience: {resume_data.get('experience_years', 0)} years
Skills: {', '.join((resume_data.get('skills') or [])[:20])}

Work Experience / Key Projects:
{chr(10).join(history_lines)}

Rules:
- Each point is a single, concise sentence (max 25 words), written in resume style (no "I"),
  starting with a strong descriptor or action phrase (e.g., "Experienced in...",
  "Proven track record of...", "Skilled at...").
- Base every point strictly on the work experience/projects given — do not invent
  employers, technologies, or metrics that aren't implied by the data above.
- Do not duplicate the meaning of the existing points.
- Return ONLY a JSON array of exactly {min_new} strings — no markdown, no explanation.
"""
    try:
        raw  = _call_groq(prompt, max_tokens=700, label="enhance_profile_summary")
        data = _parse_json(raw, [])
        new_points = [str(p).strip() for p in data if str(p).strip()] if isinstance(data, list) else []
        return existing_points + new_points[:min_new]
    except Exception as e:
        print(f"[Groq] enhance_profile_summary failed: {e}")
        return existing_points


# ═══════════════════════════════════════════════════════════════
# 3. MATCH RESUME TO JD
# ═══════════════════════════════════════════════════════════════
def match_resume_to_jd(
    jd_data:     Dict[str, Any],
    resume_data: Dict[str, Any],
    resume_text: str,
    jd_raw_text: str = "",
) -> Dict[str, Any]:
    required_skills  = jd_data.get("required_skills", [])
    candidate_skills = resume_data.get("skills", [])
    exp_min          = jd_data.get("experience_min", 0)
    exp_max          = jd_data.get("experience_max", 99)
    candidate_exp    = resume_data.get("experience_years", 0)

    jd_context = ""
    if len(required_skills) < 3 and jd_raw_text:
        jd_context = f"\nFull JD Text (use this to infer required skills):\n{jd_raw_text[:2000]}"

    prompt = f"""You are an experienced technical recruiter performing an objective resume evaluation.

=== JOB DESCRIPTION ===
Role: {jd_data.get('jd_summary') or jd_data.get('title', 'Not provided')}
Required Skills: {', '.join(required_skills) or 'See full JD text below'}
Nice-to-have: {', '.join(jd_data.get('nice_to_have_skills', [])) or 'None'}
Experience Required: {exp_min}–{exp_max} years
Education: {jd_data.get('education_required') or 'Not specified'}
Key Responsibilities: {'; '.join((jd_data.get('responsibilities') or [])[:5]) or 'Not specified'}{jd_context}

=== CANDIDATE PROFILE ===
Name: {resume_data.get('name', 'Unknown')}
Current Role: {resume_data.get('current_role') or 'Unknown'}
Experience: {candidate_exp} years
Skills: {', '.join(candidate_skills) or 'See resume text below'}
Education: {resume_data.get('education') or 'Not specified'}
Resume:
{resume_text[:3000]}

Evaluate the candidate and return ONLY this JSON (no markdown, no explanation):
{{
  "match_score":      75,
  "matched_skills":   ["Python", "FastAPI"],
  "missing_skills":   ["Kubernetes", "Terraform"],
  "extra_skills":     ["Perl", "COBOL"],
  "experience_match": "Good fit",
  "ai_summary":       "3-sentence assessment of overall fit, strengths, and gaps"
}}

=== SCORING GUIDE ===
- 80-100: Excellent fit — meets 80%+ required skills
- 60-79:  Good fit     — meets 60-79% required skills
- 40-59:  Partial fit  — meets ~half the required skills
- 20-39:  Weak fit     — significant gaps
-  0-19:  Poor fit     — few or no matching skills

=== MATCHING RULES ===
1. Semantic matching: "React" = "React.js" = "ReactJS"; "Node" = "Node.js";
   "JS" = "JavaScript"; "TS" = "TypeScript"; "Postgres" = "PostgreSQL";
   "Mongo" = "MongoDB"; "K8s" = "Kubernetes".
2. Count a skill as matched if demonstrated in projects/work experience too.
3. 3 of 5 required skills → at least 40 score; 4 of 5 → at least 55 score.
4. Do NOT penalise for missing nice-to-have skills.
5. experience_match: "Under-qualified" | "Good fit" | "Over-qualified"

=== DOMAIN MISMATCH RULES (APPLY BEFORE SCORING — these override everything) ===
6. FRONTEND JD + BACKEND-ONLY CANDIDATE: If the JD is primarily a frontend role
   (key signals: React/Vue/Angular/HTML/CSS/UI/UX/Next.js/Redux in required skills or
   responsibilities) AND the candidate has NO frontend skills at all (only backend:
   Python/FastAPI/Django/Java/Spring/SQL/Go/Rust etc.) → cap match_score at 20.
7. BACKEND JD + FRONTEND-ONLY CANDIDATE: If the JD is primarily a backend/server role
   (key signals: Python/Java/Node.js APIs/microservices/databases/SQL/cloud infra) AND
   the candidate ONLY has frontend skills (React/CSS/HTML/UI design/Figma, zero backend) →
   cap match_score at 20.
8. ML/DATA JD + NO ML CANDIDATE: If the JD requires ML/Data Science (ML/AI/TensorFlow/
   PyTorch/scikit-learn/pandas/statistics/data modelling) AND the candidate has no ML or
   data science skills whatsoever → cap match_score at 20.
9. ZERO REQUIRED SKILL MATCHES: If the candidate matches literally 0 of the required skills →
   match_score must be 0–15 only. Matching 1 out of 5+ required skills → max 25.

Return ONLY valid JSON — no markdown fences, no extra text.
"""
    try:
        raw  = _call_groq(prompt, max_tokens=512, label="match_resume", json_mode=True)
        data = _parse_json(raw, {})
        data.setdefault("match_score", 0)
        data.setdefault("matched_skills", [])
        data.setdefault("missing_skills", [])
        data.setdefault("extra_skills", [])
        data.setdefault("experience_match", "Good fit")
        data.setdefault("ai_summary", "Analysis unavailable.")
        data["match_score"] = max(0, min(100, float(data["match_score"])))
        print(f"[Groq] Match score for {resume_data.get('name', 'Unknown')}: {data['match_score']}")
        return data
    except Exception as e:
        print(f"[Groq] match_resume_to_jd failed: {e}")
        return {
            "match_score": 0, "matched_skills": [], "missing_skills": [],
            "extra_skills": [], "experience_match": "Unknown",
            "ai_summary": f"Match analysis failed: {e}",
        }


# ═══════════════════════════════════════════════════════════════
# 4. IMPROVEMENT SUGGESTIONS
# ═══════════════════════════════════════════════════════════════
def generate_improvement_suggestions(
    jd_data:        Dict[str, Any],
    resume_data:    Dict[str, Any],
    missing_skills: List[str],
    match_score:    float,
) -> List[str]:
    prompt = f"""You are a professional resume coach helping a candidate improve their resume
to better match this specific job description.

Role: {jd_data.get('jd_summary', '')}
Missing Skills: {', '.join(missing_skills) or 'None identified'}
Current Match Score: {match_score:.0f}/100
Candidate's Current Role: {resume_data.get('current_role', 'Unknown')}
Candidate's Skills: {', '.join(resume_data.get('skills', [])[:15])}

Return ONLY a JSON array of 4-6 specific, actionable improvement suggestions (strings).
Each suggestion must be concrete and tailored — not generic advice.

Example:
["Add a dedicated Skills section listing AWS services you've used (S3, EC2, RDS)",
 "Quantify your API performance improvements with metrics (e.g., 'reduced latency by 40%')"]

Return ONLY the JSON array — no explanation, no markdown.
"""
    try:
        raw  = _call_groq(prompt, max_tokens=600, label="improvement_suggestions")
        data = _parse_json(raw, [])
        if isinstance(data, list):
            return [str(s) for s in data[:6]]
        return []
    except Exception as e:
        print(f"[Groq] generate_improvement_suggestions failed: {e}")
        return ["Unable to generate suggestions at this time."]


# ═══════════════════════════════════════════════════════════════
# 5. INTERVIEW QUESTIONS
# ═══════════════════════════════════════════════════════════════
def generate_interview_questions(
    job_title:       str,
    jd_summary:      str,
    required_skills: List[str],
    matched_skills:  List[str],
    missing_skills:  List[str],
    candidate_name:  str,
    candidate_role:  str,
) -> List[Dict[str, str]]:
    prompt = f"""You are a senior technical interviewer preparing for an interview.

Role: {job_title}
JD Summary: {jd_summary}

Candidate: {candidate_name} ({candidate_role})
Candidate's matched skills: {', '.join(matched_skills) or 'None'}
Candidate's skill gaps:     {', '.join(missing_skills) or 'None'}

Generate exactly 8 interview questions:
 - 3 Technical   (probe depth in matched skills)
 - 2 Gap         (assess knowledge of missing skills — be constructive)
 - 2 Behavioural (STAR format, relevant to the role)
 - 1 Situational (real-world problem-solving scenario)

Return ONLY a JSON array (no markdown):
[
  {{
    "question":   "Full question text",
    "category":   "Technical",
    "difficulty": "Medium"
  }}
]

difficulty: Easy | Medium | Hard
category:   Technical | Gap | Behavioural | Situational
"""
    try:
        raw  = _call_groq(prompt, max_tokens=1200, label="interview_questions")
        data = _parse_json(raw, [])
        if isinstance(data, list):
            return data[:8]
        return []
    except Exception as e:
        print(f"[Groq] generate_interview_questions failed: {e}")
        return []


# ═══════════════════════════════════════════════════════════════
# 5b. COMBINED ENRICHMENT (suggestions + questions in ONE call)
# ═══════════════════════════════════════════════════════════════
def generate_candidate_enrichment(
    jd_data:        Dict[str, Any],
    resume_data:    Dict[str, Any],
    missing_skills: List[str],
    match_score:    float,
    job_title:      str,
    jd_summary:     str,
    required_skills: List[str],
    matched_skills:  List[str],
    candidate_name:  str,
    candidate_role:  str,
) -> Dict[str, Any]:
    """
    Single Groq call that returns both improvement_suggestions and interview_questions.
    Halves the enrichment API calls vs calling each function separately.
    """
    prompt = f"""You are a technical recruiter and resume coach. Return ONLY a JSON object
with EXACTLY these two keys (no markdown, no explanation):

{{
  "improvement_suggestions": [
    "Specific, actionable suggestion 1",
    "Specific, actionable suggestion 2"
  ],
  "interview_questions": [
    {{"question": "...", "category": "Technical",   "difficulty": "Medium"}},
    {{"question": "...", "category": "Gap",         "difficulty": "Easy"}},
    {{"question": "...", "category": "Behavioural", "difficulty": "Medium"}},
    {{"question": "...", "category": "Situational", "difficulty": "Hard"}}
  ]
}}

=== CONTEXT ===
Role: {job_title}
JD Summary: {jd_summary}
Required Skills: {', '.join(required_skills) or 'Not specified'}
Candidate: {candidate_name} ({candidate_role})
Match Score: {match_score:.0f}/100
Matched Skills: {', '.join(matched_skills) or 'None'}
Missing Skills: {', '.join(missing_skills) or 'None'}
Candidate's Skill Set: {', '.join(resume_data.get('skills', [])[:15])}

=== RULES ===
improvement_suggestions: 4–5 specific, actionable items targeting the missing skills and gaps.
interview_questions: exactly 8 questions — 3 Technical, 2 Gap, 2 Behavioural, 1 Situational.
difficulty values: Easy | Medium | Hard
category values: Technical | Gap | Behavioural | Situational

Return ONLY the JSON object.
"""
    try:
        raw  = _call_groq(prompt, max_tokens=1800, label="candidate_enrichment", json_mode=True)
        data = _parse_json(raw, {})
        suggestions = data.get("improvement_suggestions", [])
        questions   = data.get("interview_questions", [])
        if not isinstance(suggestions, list):
            suggestions = []
        if not isinstance(questions, list):
            questions = []
        return {
            "improvement_suggestions": [str(s) for s in suggestions[:6]],
            "interview_questions":     questions[:8],
        }
    except Exception as e:
        print(f"[Groq] generate_candidate_enrichment failed: {e}")
        return {"improvement_suggestions": [], "interview_questions": []}


# ═══════════════════════════════════════════════════════════════
# 6. EXECUTIVE SUMMARY
# ═══════════════════════════════════════════════════════════════
def generate_executive_summary(
    job_title:      str,
    jd_summary:     str,
    top_candidates: List[Dict[str, Any]],
) -> str:
    if not top_candidates:
        return "No candidates met the minimum match threshold for this role."

    candidate_lines = "\n".join([
        f"{i+1}. {c['name']} ({c['current_role']}) — Score: {c['score']:.0f}% | "
        f"Matched: {', '.join(c['matched_skills'][:3])} | "
        f"Missing: {', '.join(c['missing_skills'][:3])}"
        for i, c in enumerate(top_candidates)
    ])

    prompt = f"""You are a staffing consultant. Write a 4-5 sentence executive summary for the
hiring manager, recommending candidates for the following role.

Role: {job_title}
Description: {jd_summary}

Top Candidates (ranked by match score):
{candidate_lines}

Be specific: mention names, key strengths, and primary concerns.
Recommend who to interview first and why. Plain text only — no bullet points, no markdown.
"""
    try:
        return _call_groq(prompt, label="executive_summary").strip()
    except Exception as e:
        print(f"[Groq] generate_executive_summary failed: {e}")
        return "Executive summary could not be generated."
