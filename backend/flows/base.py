"""
flows/base.py
─────────────
What a flow is allowed to change about the shared matching pipeline.

Every flow runs the same steps (load JD → experience pre-filter → BM25 →
programmatic scoring → one profile per candidate → threshold → top-N
suggestions → executive summary). A FlowPolicy decides only:

  - the candidate source: which indexed profiles a JD is matched against
  - the default scoring weights: new JDs start with them (each JD's weights
    can still be edited), and they fill in for a JD with no weights stored

To add a flow (e.g. EXTERNAL for HR with a Naukri-backed candidate pool),
write a policy and register it in flows/registry.py. The matching service and
router need no changes.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Dict, List

from sqlalchemy.orm import Query, Session

# The scoring engine's built-in weights (sum to 100): the default for every flow.
from modules.matching.scoring import DEFAULT_WEIGHTS


class UnknownFlowError(ValueError):
    """The requested flow doesn't exist or isn't available yet."""


@dataclass(frozen=True)
class MatchOptions:
    # Limit profiles to these streams, e.g. ["Digital"]. Empty = all streams.
    streams: List[str] = field(default_factory=list)




@dataclass(frozen=True)
class FlowPolicy(ABC):
    name: str
    default_weights: Dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))

    @property
    @abstractmethod
    def label(self) -> str:
        """Who uses this flow, for logs and docs."""

    @abstractmethod
    def candidate_query(self, db: Session, user_id: int, options: MatchOptions) -> Query:
        """The profiles a JD in this flow is matched against (before the shared
        experience pre-filter)."""
