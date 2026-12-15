"""
flows/internal.py
─────────────────
INTERNAL flow: a client JD matched against the recruiter's indexed employee
resumes (Drive streams: Digital / QA / Salesforce, plus local uploads).
"""

from dataclasses import dataclass

from sqlalchemy.orm import Query, Session

from flows.base import FlowPolicy, MatchOptions
from modules.talent.models import CandidateProfile


@dataclass(frozen=True)
class InternalFlow(FlowPolicy):
    @property
    def label(self) -> str:
        return "Sales / delivery: client JD -> indexed employee profiles"

    def candidate_query(self, db: Session, user_id: int, options: MatchOptions) -> Query:
        query = db.query(CandidateProfile).filter(CandidateProfile.user_id == user_id)
        streams = [s for s in options.streams if s]
        if streams:
            query = query.filter(CandidateProfile.stream.in_(streams))
            print(f"[Pipeline] Stream filter: {streams}")
        return query
