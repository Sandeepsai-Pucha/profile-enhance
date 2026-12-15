"""
integrations/ai/provider.py
───────────────────────────
The one place that picks the AI provider from AI_PROVIDER in backend/.env.

Each provider module (claude / groq / ollama / gemini) exposes the same
functions — parse_resume, match_resume_to_jd, generate_* — so callers ask for
the module and use its functions. Only the chosen provider's SDK is imported.

Read when a caller module is imported, so load_dotenv() must already have run
(main.py does that first).
"""

import os
from types import ModuleType


def _provider(default: str) -> str:
    return os.getenv("AI_PROVIDER", default).lower()


def resume_ai() -> ModuleType:
    """Provider for resume parsing and the matching pipeline (default: claude)."""
    provider = _provider("claude")
    if provider == "claude":
        from integrations.ai import claude_provider as module
    elif provider == "ollama":
        from integrations.ai import ollama_provider as module
    elif provider == "groq":
        from integrations.ai import groq_provider as module
    else:
        from integrations.ai import gemini_provider as module
    return module


def jd_parser():
    """JD parsing: Ollama when selected, otherwise Gemini (default: gemini)."""
    if _provider("gemini") == "ollama":
        from integrations.ai.ollama_provider import parse_jd
    else:
        from integrations.ai.gemini_provider import parse_jd
    return parse_jd


def resume_formatter():
    """(parse_resume, max_chars, enhance_profile_summary) for the resume formatter.

    On Groq the formatter uses the detailed parse: it needs every bullet point,
    not the compact parse used for indexing.
    """
    module = resume_ai()
    if _provider("claude") == "groq":
        return (
            module.parse_resume_detailed,
            module.MAX_RESUME_CHARS_DETAILED,
            module.enhance_profile_summary,
        )
    return module.parse_resume, module.MAX_RESUME_CHARS, module.enhance_profile_summary
