"""
services/resume_text.py
────────────────────────
Provider-agnostic resume text pre-processing — run BEFORE any AI call.

Why: raw PDF/DOCX extraction is full of noise that costs tokens but carries
no information — runs of spaces/tabs used for layout, blank lines, fancy
bullet glyphs, zero-width characters, "Page 1 of 3" footers, and the same
header/footer line (name, email, phone) repeated on every page. Stripping
it typically cuts 15–40% of the input tokens with zero loss of content.

Also provides content_hash(), used by indexing_service.py to skip the AI
call entirely when the exact same resume text was already parsed.
"""

import hashlib
import re
from collections import Counter

# Bump this whenever the parse_resume prompt/output shape changes in a way
# that should invalidate previously cached parses (forces a real re-parse
# on the next re-index instead of reusing the stored result).
PARSER_VERSION = "2"

_ZERO_WIDTH   = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff\u00ad]")
_CONTROL      = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_BULLETS      = re.compile(r"^\s*[\u2022\u25cf\u25aa\u25a0\u25e6\u25cb\u25c6\u25c7\u25ba\u25b8\u27a2\u27a4\u2713\u2714\-\u2013\u2014*\u00b7]+\s*")
_PRIVATE_USE  = re.compile(r"[\ue000-\uf8ff]")          # icon-font glyphs (Wingdings bullets etc.)
_LEADING_PUA  = re.compile(r"^(\s*)[\ue000-\uf8ff]")
_MULTI_SPACE  = re.compile(r"[ \t\u00a0\u2000-\u200a\u3000]+")
_PAGE_FOOTER  = re.compile(r"^(page\s*\d{1,3}(\s*(of|/)\s*\d{1,3})?|\d{1,3}\s*(of|/)\s*\d{1,3})$", re.IGNORECASE)


def clean_resume_text(text: str) -> str:
    """Normalise whitespace/glyphs and drop repeated page headers/footers."""
    if not text:
        return ""

    text = _ZERO_WIDTH.sub("", text)
    text = _CONTROL.sub(" ", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    lines = []
    for line in text.split("\n"):
        line = _LEADING_PUA.sub(r"\1-", line)   # icon-font bullet at line start -> plain bullet
        line = _PRIVATE_USE.sub("", line)
        had_bullet = bool(_BULLETS.match(line))
        line = _BULLETS.sub("", line)
        line = _MULTI_SPACE.sub(" ", line).strip()
        if not line or _PAGE_FOOTER.match(line):
            lines.append("")
            continue
        lines.append(f"- {line}" if had_bullet else line)

    # Short lines repeated 3+ times are page headers/footers (name, contact
    # line, "Curriculum Vitae", ...). Keep the first occurrence only.
    counts   = Counter(l for l in lines if l and len(l) <= 80)
    repeated = {l for l, n in counts.items() if n >= 3}
    seen: set = set()

    out = []
    for line in lines:
        if line in repeated:
            if line in seen:
                continue
            seen.add(line)
        if not line and (not out or not out[-1]):
            continue   # collapse consecutive blank lines
        out.append(line)

    return "\n".join(out).strip()


def content_hash(cleaned_text: str) -> str:
    """Stable fingerprint of a resume's (cleaned) text + parser version."""
    return hashlib.sha256(f"{PARSER_VERSION}\n{cleaned_text}".encode("utf-8")).hexdigest()
