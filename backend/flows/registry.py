"""
flows/registry.py
─────────────────
Flow name -> FlowPolicy. The one place that knows which flows exist.

Optional per-flow default weights in backend/.env, as JSON, e.g.
  INTERNAL_SCORING_WEIGHTS={"skills": 60, "experience": 20, "nice_to_have": 15, "education": 5}
New JDs start with these weights (users can still change them per JD with
PATCH /jobs/{id}/weights). Unset = the scoring engine's built-in weights.
"""

import json
import os
from typing import Dict

from flows.base import DEFAULT_WEIGHTS, FlowPolicy, UnknownFlowError
from flows.internal import InternalFlow

INTERNAL = "INTERNAL"
# EXTERNAL (HR: hiring JD -> external candidates, e.g. Naukri) is planned. It
# needs an external candidate source first; register its policy here then.
AVAILABLE_FLOWS = (INTERNAL,)


def _weights_from_env(var: str) -> Dict[str, float]:
    raw = os.getenv(var, "").strip()
    if not raw:
        return dict(DEFAULT_WEIGHTS)
    try:
        weights = {**DEFAULT_WEIGHTS, **{k: float(v) for k, v in json.loads(raw).items()}}
    except (ValueError, AttributeError) as e:
        print(f"[Flows] Ignoring invalid {var}: {e}")
        return dict(DEFAULT_WEIGHTS)
    unknown = set(weights) - set(DEFAULT_WEIGHTS)
    total = sum(weights[k] for k in DEFAULT_WEIGHTS)
    if unknown or abs(total - 100) > 0.5:  # same rule as PATCH /jobs/{id}/weights
        print(f"[Flows] Ignoring {var}: keys must be {sorted(DEFAULT_WEIGHTS)} and sum to 100")
        return dict(DEFAULT_WEIGHTS)
    return weights


def get_policy(flow: str) -> FlowPolicy:
    name = (flow or INTERNAL).strip().upper()
    if name == INTERNAL:
        return InternalFlow(INTERNAL, _weights_from_env("INTERNAL_SCORING_WEIGHTS"))
    raise UnknownFlowError(
        f"Flow '{flow}' is not available. Available: {', '.join(AVAILABLE_FLOWS)}"
    )
