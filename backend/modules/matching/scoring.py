"""
services/matching_service.py
─────────────────────────────
Programmatic (no-LLM) resume vs JD matching.

Data for each candidate is already stored in the DB (page_index).
We compute match_score, matched_skills, missing_skills, and extra_skills
directly from that data — no API calls needed.

Scoring weights
  Skill coverage  55%  (required skills matched / total required —
                        credited from the flat skills list OR demonstrated
                        in work-history text)
  Experience fit  25%
  Nice-to-have    15%
  Education fit    5%
  BM25 relevance  +0-5 point bonus, scaled by this candidate's BM25 score
                  relative to the rest of the pool for this JD — reduces
                  identical-score ties among candidates with the same
                  skill/experience/education profile.
"""

import math
import re
from functools import lru_cache
from typing import Dict, Any, FrozenSet, List, Optional, Set, Tuple

# Built-in default weights — used whenever a JD has no configured weights.
DEFAULT_WEIGHTS: Dict[str, float] = {
    "skills":       55.0,
    "experience":   25.0,
    "nice_to_have": 15.0,
    "education":     5.0,
}


# ── Semantic aliases ──────────────────────────────────────────
# Maps canonical lower-case form → canonical lower-case form.
# Any skill (from JD or resume) gets normalised through this map.
_ALIAS: Dict[str, str] = {
    # JavaScript / TypeScript
    "js":               "javascript",
    "javascript":       "javascript",
    "es6":              "javascript",
    "es6+":             "javascript",
    "es2015":           "javascript",
    "es2017":           "javascript",
    "ts":               "typescript",
    "typescript":       "typescript",
    # React
    "react":            "react",
    "react.js":         "react",
    "reactjs":          "react",
    "react js":         "react",
    "react native":     "react native",
    # Node
    "node":             "nodejs",
    "node.js":          "nodejs",
    "nodejs":           "nodejs",
    "node js":          "nodejs",
    # Vue
    "vue":              "vue",
    "vue.js":           "vue",
    "vuejs":            "vue",
    # Angular
    "angular":          "angular",
    "angularjs":        "angular",
    "angular.js":       "angular",
    # Python
    "python":           "python",
    "python3":          "python",
    # CSS / HTML
    "css":              "css",
    "css3":             "css",
    "html":             "html",
    "html5":            "html",
    # Databases
    "postgres":         "postgresql",
    "postgresql":       "postgresql",
    "mysql":            "mysql",
    "mongo":            "mongodb",
    "mongodb":          "mongodb",
    "mssql":            "sql server",
    "sql server":       "sql server",
    "sql":              "sql",
    # Cloud
    "aws":              "aws",
    "amazon web services": "aws",
    "gcp":              "gcp",
    "google cloud":     "gcp",
    "azure":            "azure",
    # DevOps / Containers
    "k8s":              "kubernetes",
    "kubernetes":       "kubernetes",
    "docker":           "docker",
    "ci/cd":            "ci/cd",
    "cicd":             "ci/cd",
    "git":              "git",
    "github":           "git",
    "gitlab":           "git",
    # REST / API
    "rest":             "rest api",
    "restful":          "rest api",
    "rest api":         "rest api",
    "restful api":      "rest api",
    "restful apis":     "rest api",
    "api":              "rest api",
    # GraphQL
    "graphql":          "graphql",
    # Data / ML
    "ml":               "machine learning",
    "machine learning": "machine learning",
    "ai":               "artificial intelligence",
    "dl":               "deep learning",
    "deep learning":    "deep learning",
    "tf":               "tensorflow",
    "tensorflow":       "tensorflow",
    "pytorch":          "pytorch",
    "pandas":           "pandas",
    "numpy":            "numpy",
    "sklearn":          "scikit-learn",
    "scikit-learn":     "scikit-learn",
    # Java / JVM
    "java":             "java",
    "spring":           "spring",
    "spring boot":      "spring boot",
    "springboot":       "spring boot",
    "maven":            "maven",
    "gradle":           "gradle",
    "kotlin":           "kotlin",
    # .NET / C#
    "c#":               "c#",
    "csharp":           "c#",
    ".net":             ".net",
    "dotnet":           ".net",
    "asp.net":          "asp.net",
    # Go / Rust
    "go":               "go",
    "golang":           "go",
    "rust":             "rust",
    # PHP / Ruby
    "php":              "php",
    "laravel":          "laravel",
    "ruby":             "ruby",
    "rails":            "ruby on rails",
    "ruby on rails":    "ruby on rails",
    # Python frameworks
    "fastapi":          "fastapi",
    "fast api":         "fastapi",
    "django":           "django",
    "flask":            "flask",
    # Frontend frameworks / tools
    "next":             "next.js",
    "next.js":          "next.js",
    "nextjs":           "next.js",
    "nuxt":             "nuxt.js",
    "nuxt.js":          "nuxt.js",
    "svelte":           "svelte",
    "tailwind":         "tailwind css",
    "tailwindcss":      "tailwind css",
    "tailwind css":     "tailwind css",
    "sass":             "sass",
    "scss":             "sass",
    # State management
    "redux":            "redux",
    "zustand":          "zustand",
    "mobx":             "mobx",
    # Testing
    "jest":             "jest",
    "pytest":           "pytest",
    "cypress":          "cypress",
    "selenium":         "selenium",
    "playwright":       "playwright",
    # Messaging / Streaming
    "kafka":            "kafka",
    "rabbitmq":         "rabbitmq",
    "redis":            "redis",
    "celery":           "celery",
    # Infrastructure / IaC
    "terraform":        "terraform",
    "ansible":          "ansible",
    "helm":             "helm",
    "jenkins":          "jenkins",
    "github actions":   "github actions",
    "gitlab ci":        "ci/cd",
    # Monitoring / Observability
    "prometheus":       "prometheus",
    "grafana":          "grafana",
    "datadog":          "datadog",
    "elasticsearch":    "elasticsearch",
    "elastic":          "elasticsearch",
    "kibana":           "kibana",
    "logstash":         "logstash",
    # Mobile
    "swift":            "swift",
    "objective-c":      "objective-c",
    "flutter":          "flutter",
    "dart":             "dart",
    "android":          "android",
    "ios":              "ios",
    # Other
    "linux":            "linux",
    "unix":             "linux",
    "bash":             "bash",
    "shell":            "bash",
    "agile":            "agile",
    "scrum":            "scrum",
    "kanban":           "kanban",
    "jira":             "jira",
    "webpack":          "webpack",
    "vite":             "vite",
    "microservices":    "microservices",
    "micro-services":   "microservices",
    "serverless":       "serverless",
    "oauth":            "oauth",
    "jwt":              "jwt",
    "websocket":        "websocket",
    "websockets":       "websocket",
    # SAP / ERP / data migration
    "sap":              "sap",
    "s/4hana":          "s/4hana",
    "s4hana":           "s/4hana",
    "sap s/4hana":      "s/4hana",
    "sap mm":           "sap mm",
    "sap sd":           "sap sd",
    "sap fico":         "sap fico",
    "sap successfactors": "sap successfactors",
    "successfactors":   "sap successfactors",
    "lsmw":             "lsmw",
    "bapi":             "bapi",
    "idoc":             "idoc",
    "ltmc":             "ltmc",
    "data migration":   "data migration",
    "master data":      "master data",
    "scala":            "scala",
    "mdm":              "master data",
    "data mapping":     "data mapping",
    "data cleansing":   "data cleansing",
    "data cleaning":    "data cleansing",
    "data validation":  "data validation",
    "data analysis":    "data analysis",
    "data analytics":   "data analytics",
    "etl":              "etl",
    "excel":            "excel",
    "ms excel":         "excel",
    "microsoft excel":  "excel",
    "advanced excel":   "excel",
    "ms access":        "ms access",
    "microsoft access": "ms access",
    "power bi":         "power bi",
    "powerbi":          "power bi",
    "tableau":          "tableau",
    "uat":              "uat",
    "user acceptance testing": "uat",
    "sit":              "sit",
    "system integration testing": "sit",
    # Salesforce
    "salesforce":       "salesforce",
    "sfdc":             "salesforce",
    "apex":             "apex",
    "lwc":              "lwc",
    "lightning web components": "lwc",
    "visualforce":      "visualforce",
    "soql":             "soql",
    "sales cloud":      "sales cloud",
    "service cloud":    "service cloud",
    "marketing cloud":  "marketing cloud",
    "mulesoft":         "mulesoft",
    # QA / testing
    "manual testing":     "manual testing",
    "automation testing": "automation testing",
    "test automation":    "automation testing",
    "testng":           "testng",
    "junit":            "junit",
    "postman":          "postman",
    "jmeter":           "jmeter",
    "appium":           "appium",
    "cucumber":         "cucumber",
    "rest assured":     "rest assured",
}

# Every canonical skill name the alias map knows. A JD phrase that names at
# least one of these is matched on those skills only.
_KNOWN_CANON: Set[str] = set(_ALIAS.values())

# Alias keys tokenising would break apart ("ci/cd", "spring boot", "node.js")
_COMPOUND_ALIAS_KEYS = sorted((k for k in _ALIAS if re.search(r"[^a-z0-9]", k)), key=len, reverse=True)

# Surface forms that are ordinary English words / too short to trust in free
# text — only credited when listed in the candidate's skills array.
_AMBIGUOUS_IN_PROSE = {"go", "ai", "ml", "dl", "tf", "ts", "js", "sit", "rest", "shell",
                       "next", "spring", "elastic", "node", "react", "excel", "access"}

# Platform names that only count when a requirement names nothing more
# specific: "Working knowledge of SAP" -> any SAP; but "SAP upload tools
# (LSMW, BAPI)" needs LSMW/BAPI, not just some SAP product on the resume.
_UMBRELLA_SKILLS = {"sap", "salesforce", "aws", "azure", "gcp"}

# Practice/concept skills (vs. tools): a resume may describe this work in its
# own words, so a requirement naming only these also accepts the description
# ("ran reconciliation and validation checks after migration") — but only
# when EVERY meaningful word of the requirement is evidenced.
_CONCEPT_SKILLS = {"data migration", "data mapping", "data cleansing", "data validation",
                   "data analysis", "master data"}

# Acronyms too generic to identify a skill on their own ("Tally ERP" is about
# Tally, not any ERP). Everything else written like a product/standard name
# (HL7, IFRS, PolicyCenter, DB2, C++) is treated as a specific named term.
_GENERIC_ACRONYMS = {"erp", "crm", "api", "apis", "ui", "ux", "it", "hr", "qa", "ehr", "emr",
                     "saas", "paas", "b2b", "b2c", "kpi", "kpis", "sla", "slas", "poc", "mvp",
                     "os", "pc", "bi", "ai", "ml", "faq", "faqs", "ide", "sdk", "tdd", "bdd", "oop"}

# Words of a descriptive requirement must appear together: in one listed
# skill, or within this many words of each other inside one resume
# bullet/sentence ("bank reconciliation", not "bank ... ; ... reconciled").
_WINDOW_PER_WORD = 3
_MIN_WINDOW = 6

# Minimum share of a descriptive phrase's meaningful words that must be evidenced
_PHRASE_COVERAGE = 0.6

# canonical → every spelling that maps to it ("nodejs" → node, node.js, ...),
# used when searching free text.
_SURFACE_FORMS: Dict[str, Set[str]] = {}
for _form, _canon in _ALIAS.items():
    _SURFACE_FORMS.setdefault(_canon, {_canon}).add(_form)

# Having the key skill implies the listed ones.
_IMPLIES: Dict[str, Set[str]] = {
    "mysql":       {"sql"},
    "postgresql":  {"sql"},
    "sql server":  {"sql"},
    "oracle":      {"sql"},
    "typescript":  {"javascript"},
    "spring boot": {"spring"},
    "s/4hana":     {"sap"},
    "sap mm":      {"sap"},
    "sap sd":      {"sap"},
    "sap fico":    {"sap"},
    "sap successfactors": {"sap"},
    "lsmw":        {"sap"},
    "bapi":        {"sap"},
    "data analytics": {"data analysis"},
    "lwc":         {"salesforce"},
    "apex":        {"salesforce"},
}

# Words that are meaningless for skill matching — strip them from JD phrases
_NOISE_WORDS = {
    "or", "and", "similar", "frameworks", "framework", "tools", "tool",
    "libraries", "library", "technologies", "technology", "tech", "stack",
    "principles", "skills", "skill", "knowledge", "experience", "ability",
    "abilities", "strong", "good", "excellent", "proficiency", "proficient",
    "understanding", "familiarity", "including", "such", "as", "like",
    "etc", "e.g", "integration", "development", "based", "the", "a", "an",
    "of", "in", "with", "for", "to", "using", "via", "other", "related",
    # Filler common in descriptive JD requirements ("Working knowledge of",
    # "Prior involvement in ... projects", "Support for ...") — appears in
    # almost every resume, so it is never evidence of a specific skill.
    "data", "work", "working", "prior", "involvement", "project", "projects",
    "support", "supporting", "equivalent", "execution", "setup", "post", "pre",
    "hands-on", "hands", "on", "solid", "deep", "basic", "advanced", "various",
    "multiple", "across", "within", "proven", "year", "years", "plus", "is",
    "are", "be", "at", "by", "from", "into", "our", "your", "their", "who",
    "will", "must", "should", "able", "ensure", "ensuring", "responsible",
    "new", "existing", "use", "perform", "performing", "provide", "providing",
    "team", "teams", "good", "well", "both", "any", "all", "its",
    "programming", "domain",
    "application", "applications",
}


def _extract_tokens(phrase: str) -> List[str]:
    """
    Meaningful words of a JD/skill phrase, filler removed:
    'React.js or similar frontend frameworks' -> ['react.js', 'frontend']
    'Data cleansing and gap-filling'          -> ['cleansing', 'gap', 'filling']
    """
    text = re.sub(r"[()\[\]]", " ", phrase.lower())
    tokens = re.split(r"[\s,/;:]+", text)
    out = []
    for t in tokens:
        t = t.strip(".,;:+\"'")
        if t and t not in _NOISE_WORDS and len(t) >= 2:
            out.append(t)
    return out


def _canonical(skill: str) -> str:
    """Return the canonical form of a skill string (single word/phrase)."""
    key = skill.lower().strip()
    return _ALIAS.get(key, key)


@lru_cache(maxsize=8192)
def _skill_terms(phrase: str) -> Tuple[FrozenSet[str], FrozenSet[str]]:
    """
    Split a skill phrase into (known skills, other meaningful words).
      'Working knowledge of SAP'                 -> ({'sap'}, {})
      'Migration execution using SAP upload tools (LSMW, BAPI)'
                                                 -> ({'sap','lsmw','bapi'}, {...})
      'Data cleansing and gap-filling'           -> ({'data cleansing'}, {...})
      'Problem solving'                          -> ({}, {'problem','solving'})
    """
    lowered = phrase.lower().strip()
    whole = _ALIAS.get(lowered)
    if whole:
        return frozenset({whole}), frozenset()
    known = {_ALIAS[k] for k in _COMPOUND_ALIAS_KEYS if _contains_word(lowered, k)}
    words = set()
    for tok in _extract_tokens(phrase):
        c = _canonical(tok)
        if c in _KNOWN_CANON:
            known.add(c)
        elif "-" in tok:
            # "month-end" stays one term (both parts must appear together);
            # filler parts drop out ("post-migration" -> "migration").
            parts = [x for x in dict.fromkeys(tok.split("-")) if x and x not in _NOISE_WORDS]
            if len(parts) == 1:
                words.add(parts[0])
            elif parts:
                words.add("-".join(parts))
        elif re.fullmatch(r"v\d+(\.\d+)*", tok):
            continue                      # version qualifiers ("HL7 v2")
        else:
            words.add(tok)
    if not known and not words:
        words.add(lowered)
    specific = known - _UMBRELLA_SKILLS
    if specific:
        known = specific
    return frozenset(known), frozenset(words)


def _skill_to_canonical_set(phrase: str) -> Set[str]:
    """Canonical forms used for the candidate-side skill set and 'extra' skills."""
    known, words = _skill_terms(phrase)
    return set(known) | set(words)


@lru_cache(maxsize=8192)
def _stem(word: str) -> str:
    for suffix in ("ations", "ation", "ings", "ing", "ions", "ion", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


@lru_cache(maxsize=4096)
def _word_pattern(term: str, prefix: bool = False) -> "re.Pattern[str]":
    # Whole-word match that still works for terms like "c#", ".net", "node.js":
    # the term may not be glued to another letter/digit on either side, except
    # for a plain inflection ("application" -> "applications"). prefix=True
    # lets a stem match any inflection ("migrat" -> "migrated", "migration").
    tail = r"[a-z]*" if prefix else r"(?:s|es|d|ed|ing)?"
    return re.compile(rf"(?<![a-z0-9]){re.escape(term)}{tail}(?![a-z0-9])")


def _contains_word(haystack: str, needle: str) -> bool:
    """True if `needle` appears in `haystack` as a whole word/phrase —
    "java" is found in "core java" but NOT in "javascript"."""
    return bool(_word_pattern(needle).search(haystack))


def _snippet(text: str, start: int, end: int, width: int = 40) -> str:
    a, b = max(0, start - width), min(len(text), end + width)
    return ("…" if a > 0 else "") + text[a:b].strip() + ("…" if b < len(text) else "")


_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9+#]*(?:\.[a-z0-9]+)*")
_CLAUSE_SPLIT = re.compile(r"[.;!?\n•|]+(?:\s|$)|[;\n•|]")


def _tokens(text: str) -> List[str]:
    return _TOKEN_RE.findall(text.lower())


def _term_positions(term: str, toks: List[str]) -> List[int]:
    """Positions where a phrase word (or hyphenated compound) occurs in toks."""
    if "-" in term:
        parts = term.split("-")
        first = _term_positions(parts[0], toks)
        return [i for i in first
                if all(any(abs(j - i) <= 3 for j in _term_positions(p, toks)) for p in parts[1:])]
    stem = _stem(term)
    if stem != term:
        return [i for i, t in enumerate(toks) if t.startswith(stem)]
    forms = {term, term + "s", term + "es", term + "d", term + "ed", term + "ing"}
    return [i for i, t in enumerate(toks) if t in forms]


@lru_cache(maxsize=4096)
def _named_terms(phrase: str) -> FrozenSet[str]:
    """
    Specific names in a requirement, recognised by how they're written — no
    dictionary needed: HL7, IFRS, DB2, PolicyCenter, C++, Node.js.
    Plain capitalised words ("Guidewire" at the start of a phrase) and generic
    acronyms (ERP, API, UI) are not named terms.
    """
    named = set()
    for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9+#.]*[A-Za-z0-9+#]|[A-Za-z0-9]", phrase):
        letters = sum(ch.isalpha() for ch in tok)
        uppers = sum(ch.isupper() for ch in tok)
        is_named = (
            uppers >= 2
            or (letters >= 2 and any(ch.isdigit() for ch in tok))
            or bool(re.search(r"[a-z][.+#]|[+#]$", tok))
        )
        low = tok.lower()
        if is_named and low not in _GENERIC_ACRONYMS and low not in _NOISE_WORDS \
                and not re.fullmatch(r"v\d+(\.\d+)*", low):
            named.add(low)
    return frozenset(named)


def _clip(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


class _Candidate:
    """Candidate-side lookup structures, built once per compute_match call."""

    def __init__(self, skills: List[str], work_history_text: str):
        self.skill_of: Dict[str, str] = {}        # canonical -> original skill text
        for skill in skills:
            for c in _skill_to_canonical_set(skill):
                self.skill_of.setdefault(c, skill)
        for c, original in list(self.skill_of.items()):
            for implied in _IMPLIES.get(c, ()):
                self.skill_of.setdefault(implied, f"{original} (implies {implied})")
        self.originals: List[str] = list(skills)
        self.entry_tokens = [(sk, _tokens(sk)) for sk in skills]
        self.text = work_history_text
        self.text_lower = work_history_text.lower()
        # Resume bullets / sentences — words must co-occur inside one of these
        self.clauses = [(c, _tokens(c)) for c in _CLAUSE_SPLIT.split(work_history_text) if c.strip()]
        self.canon_set: Set[str] = set(self.skill_of)

    def known_evidence(self, canon: str) -> Optional[str]:
        if canon in self.skill_of:
            return f'Skills: "{self.skill_of[canon]}"'
        # A more specific candidate skill covers the JD skill ("SQL Server"
        # covers SQL, "React Hooks" covers React). Never the reverse, and
        # never a mere word of another skill ("analysis" of "Root Cause
        # Analysis" is not "Data Analysis").
        for original in self.originals:
            if len(canon) >= 2 and _contains_word(original.lower(), canon):
                return f'Skills: "{original}"'
        for form in _SURFACE_FORMS.get(canon, {canon}):
            if len(form) >= 3 and form not in _AMBIGUOUS_IN_PROSE:
                m = _word_pattern(form).search(self.text_lower)
                if m:
                    return f'Work history: "{_snippet(self.text, m.start(), m.end())}"'
        return None

    def named_evidence(self, term: str, skills_only: bool) -> Optional[str]:
        for original in self.originals:
            if _contains_word(original.lower(), term):
                return f'Skills: "{original}"'
        if not skills_only:
            m = _word_pattern(term).search(self.text_lower)
            if m:
                return f'Work history: "{_snippet(self.text, m.start(), m.end())}"'
        return None

    def descriptive_evidence(self, terms: FrozenSet[str], needed: int,
                             skills_only: bool) -> Optional[List[str]]:
        """
        Count phrase words found in listed skills, plus the most found together
        in ONE resume bullet/sentence within a short window. Words scattered
        across unrelated bullets never add up.
        """
        from_skills: Dict[str, str] = {}
        for entry, toks in self.entry_tokens:
            for t in terms:
                if t not in from_skills and _term_positions(t, toks):
                    from_skills[t] = entry

        best_terms: Set[str] = set()
        best_clause = ""
        if not skills_only:
            window = max(_MIN_WINDOW, _WINDOW_PER_WORD * needed)
            rest = [t for t in terms if t not in from_skills]
            for clause, toks in self.clauses:
                events = sorted((pos, t) for t in rest for pos in _term_positions(t, toks))
                lo = 0
                for hi in range(len(events)):
                    while events[hi][0] - events[lo][0] >= window:
                        lo += 1
                    found = {t for _, t in events[lo:hi + 1]}
                    if len(found) > len(best_terms):
                        best_terms, best_clause = found, clause

        if len(from_skills) + len(best_terms) < needed:
            return None
        ev = [f'Skills: "{e}"' for e in dict.fromkeys(from_skills.values())]
        if best_terms:
            ev.append(f'Work history: "{_clip(best_clause)}"')
        return ev[:2]


def _phrase_evidence(jd_phrase: str, cand: "_Candidate", skills_only: bool = False) -> Optional[List[str]]:
    """
    Evidence that the candidate covers a JD skill phrase, or None if not.

    1. Phrase names known skills (SAP, LSMW, Excel, React...): matched when
       the candidate has ANY of them; filler words are ignored.
    2. Phrase contains a specific named term (HL7, IFRS, PolicyCenter, DB2 —
       recognised by how it's written, no dictionary): that term is enough.
    3. Descriptive phrase: at least _PHRASE_COVERAGE of its meaningful words,
       found together (one listed skill / one resume bullet) — never one
       generic word, never words scattered across the resume.
    """
    known, words = _skill_terms(jd_phrase)
    if known:
        for canon in sorted(known):
            ev = cand.known_evidence(canon) if not skills_only else (
                f'Skills: "{cand.skill_of[canon]}"' if canon in cand.skill_of else None)
            if ev:
                return [ev]
        if not (known <= _CONCEPT_SKILLS and len(words) >= 2):
            return None
        needed = len(words)                  # concept described in other words: ALL of them
    else:
        for term in sorted(_named_terms(jd_phrase)):
            ev = cand.named_evidence(term, skills_only)
            if ev:
                return [ev]
        needed = max(1, math.ceil(len(words) * _PHRASE_COVERAGE))
    return cand.descriptive_evidence(words, needed, skills_only)


def compute_match(
    jd_data:            Dict[str, Any],
    candidate_skills:   List[str],
    candidate_exp:      float,
    candidate_edu:      str = "",
    work_history_text:  str = "",
    bm25_bonus:         float = 0.0,
    weights:            Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """
    Compute match_score, matched_skills, missing_skills, extra_skills,
    experience_match purely from stored data — no LLM call.

    work_history_text: concatenated job titles/technologies/descriptions/
    responsibilities. A required skill demonstrated here but not listed in
    the flat skills array still counts as matched.

    bm25_bonus: small additive score (already scaled by the caller, e.g.
    0-5 points) reflecting this candidate's BM25 relevance to the JD
    relative to the rest of the pool — differentiates candidates who'd
    otherwise land on an identical skill/experience/education score.

    weights: per-JD override of {"skills", "experience", "nice_to_have",
    "education"} point maximums (should sum to 100). Falls back to
    DEFAULT_WEIGHTS when not provided — same values this function always
    used before weights became configurable.
    """
    w = {**DEFAULT_WEIGHTS, **(weights or {})}

    required     = jd_data.get("required_skills", [])
    nice_to_have = jd_data.get("nice_to_have_skills", [])
    exp_min      = float(jd_data.get("experience_min") or 0)
    exp_max      = float(jd_data.get("experience_max") or 99)
    edu_required = (jd_data.get("education_required") or "").lower()

    cand = _Candidate(candidate_skills, work_history_text)
    cand_set = cand.canon_set

    # ── Skill matching — every match records the evidence behind it ──
    matched: List[str] = []
    missing: List[str] = []
    evidence: Dict[str, List[str]] = {}

    for skill in required:
        ev = _phrase_evidence(skill, cand)
        if ev:
            matched.append(skill)
            evidence[skill] = ev
        else:
            missing.append(skill)

    # Extra: candidate skills whose canonical form doesn't appear in any JD required phrase
    req_canonicals: Set[str] = set()
    for skill in required:
        req_canonicals.update(_skill_to_canonical_set(skill))
    extra = [s for s in candidate_skills
             if not (_skill_to_canonical_set(s) & req_canonicals)][:10]

    # ── Score: skill coverage ──────────────────────────────────
    skills_w = w["skills"]
    if required:
        skill_pct   = len(matched) / len(required)
        skill_score = skill_pct * skills_w
    else:
        skill_score = skills_w / 2
        skill_pct   = 0.5

    # ── Score: experience fit ──────────────────────────────────
    # Tapering shape is unchanged from the original fixed 25-point version —
    # just scaled proportionally by this JD's experience weight.
    exp_w = w["experience"]
    exp_k = exp_w / 25.0
    if exp_min <= candidate_exp <= exp_max:
        exp_score = exp_w
    elif candidate_exp < exp_min:
        gap = exp_min - candidate_exp
        exp_score = max(0.0, exp_w - gap * 5 * exp_k)
    else:
        # Over-qualified: taper score based on how far above exp_max
        overshoot = candidate_exp - exp_max
        exp_score = max(10.0 * exp_k, (exp_w - 3 * exp_k) - overshoot * 1.5 * exp_k)

    # ── Score: nice-to-have bonus ──────────────────────────────
    nice_w = w["nice_to_have"]
    if nice_to_have:
        nth_matched = sum(1 for s in nice_to_have if _phrase_evidence(s, cand, skills_only=True))
        nice_score  = (nth_matched / len(nice_to_have)) * nice_w
    else:
        nice_score  = nice_w / 2

    # ── Score: education fit ───────────────────────────────────
    edu_w = w["education"]
    edu_score = 0.0
    if not edu_required or edu_required in ("not specified", "null", "none"):
        edu_score = edu_w / 2  # no requirement — neutral
    elif candidate_edu:
        cand_edu_lower = candidate_edu.lower()
        # Check for degree level keywords
        _EDU_LEVELS = ["phd", "doctorate", "master", "bachelor", "associate", "diploma", "degree"]
        jd_level = next((lvl for lvl in _EDU_LEVELS if lvl in edu_required), None)
        cand_level = next((lvl for lvl in _EDU_LEVELS if lvl in cand_edu_lower), None)
        if jd_level and cand_level:
            jd_idx   = _EDU_LEVELS.index(jd_level)
            cand_idx = _EDU_LEVELS.index(cand_level)
            # Higher index = lower degree; candidate meets or exceeds requirement
            edu_score = edu_w if cand_idx <= jd_idx else edu_w / 2
        else:
            # Fallback: any education mentioned is a partial match
            edu_score = edu_w / 2
    # else: edu required but candidate has none → 0

    total = round(min(100.0, max(0.0, skill_score + exp_score + nice_score + edu_score + bm25_bonus)), 1)

    # ── Experience match label ────────────────────────────────
    if candidate_exp < exp_min:
        exp_match = "Under-qualified"
    elif candidate_exp > exp_max + 3:
        exp_match = "Over-qualified"
    else:
        exp_match = "Good fit"

    # ── Summary ───────────────────────────────────────────────
    if required:
        summary = (
            f"Matches {len(matched)} of {len(required)} required skills "
            f"({int(skill_pct * 100)}% coverage). "
            f"Experience: {candidate_exp:.0f} yr(s) "
            f"(required {int(exp_min)}–{int(exp_max) if exp_max < 99 else int(exp_min) + 10}+ yr). "
        )
        if missing:
            summary += f"Gaps: {', '.join(missing[:3])}{'...' if len(missing) > 3 else ''}."
    else:
        summary = (
            f"No specific required skills listed in JD. "
            f"Candidate has {len(candidate_skills)} skills on profile."
        )

    return {
        "match_score":      total,
        "matched_skills":   matched,
        "missing_skills":   missing,
        "extra_skills":     extra,
        "experience_match": exp_match,
        "ai_summary":       summary,
        # Why each required skill counted as matched — shown in the UI so a
        # reviewer can verify every match against the resume.
        "skill_evidence":   evidence,
        # How the total was tallied (points per component; sums to match_score
        # before rounding/capping).
        "score_breakdown": {
            "skills":       round(skill_score, 1),
            "skills_max":   round(skills_w, 1),
            "experience":   round(exp_score, 1),
            "experience_max": round(exp_w, 1),
            "nice_to_have": round(nice_score, 1),
            "nice_to_have_max": round(nice_w, 1),
            "education":    round(edu_score, 1),
            "education_max": round(edu_w, 1),
            "relevance_bonus": round(bm25_bonus, 1),
        },
    }
