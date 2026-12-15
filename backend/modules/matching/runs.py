"""
modules/matching/runs.py
────────────────────────
Records each Matching Pipeline run in match_runs.

    with recorded_run(db, user_id, jd, flow, payload) as run:
        run.record_pool(n)
        ...
        run.complete(...)

The row is written as RUNNING when the run starts, so a run that crashes
still leaves a trace; any exception marks it FAILED (with the error) and is
re-raised unchanged. Recording never blocks matching: if writing the row
fails, the pipeline still runs and returns its result.
"""

import os
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator, List, Optional

from sqlalchemy.orm import Session

from modules.jobs.models import JobDescription
from modules.matching.models import MatchRun, MatchRunStatus


class RunRecorder:
    def __init__(self, db: Session, row: Optional[MatchRun]) -> None:
        self._db = db
        self._row = row

    @property
    def id(self) -> Optional[int]:
        return self._row.id if self._row is not None else None

    def record_pool(self, profiles_total: int, weights: dict) -> None:
        self._update(profiles_total=profiles_total, weights=dict(weights))

    def complete(
        self,
        *,
        profiles_scored: int,
        candidates_total: int,
        above_threshold: int,
        top: list,
        errors: List[str],
        duration: float,
    ) -> None:
        self._update(
            status           = MatchRunStatus.COMPLETED,
            profiles_scored  = profiles_scored,
            candidates_total = candidates_total,
            above_threshold  = above_threshold,
            top_results      = [
                {"profile_id": c.profile_id, "candidate_id": c.candidate_id, "score": c.match_score}
                for c in top
            ],
            errors           = list(errors),
            duration_secs    = round(duration, 1),
            finished_at      = datetime.now(timezone.utc),
        )

    def fail(self, error: str, duration: float) -> None:
        self._update(
            status        = MatchRunStatus.FAILED,
            error         = error[:2000],
            duration_secs = round(duration, 1),
            finished_at   = datetime.now(timezone.utc),
        )

    def _update(self, **fields) -> None:
        if self._row is None:
            return
        try:
            for name, value in fields.items():
                setattr(self._row, name, value)
            self._db.commit()
        except Exception as e:  # recording must never break matching
            self._db.rollback()
            print(f"[MatchRun] Could not update run {self.id}: {e}")


@contextmanager
def recorded_run(
    db: Session, user_id: int, jd: JobDescription, flow: str, payload
) -> Iterator[RunRecorder]:
    started = datetime.now(timezone.utc)
    row: Optional[MatchRun] = MatchRun(
        user_id     = user_id,
        jd_id       = jd.id,
        jd_title    = jd.title,
        flow        = flow,
        status      = MatchRunStatus.RUNNING,
        options     = {
            "streams":   [s for s in (payload.streams or []) if s],
            "top_n":     payload.top_n,
            "min_score": payload.min_score,
        },
        ai_provider = os.getenv("AI_PROVIDER", "claude").lower(),
    )
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
    except Exception as e:  # e.g. match_runs table missing — match anyway
        db.rollback()
        print(f"[MatchRun] Could not record run: {e}")
        row = None

    recorder = RunRecorder(db, row)
    try:
        yield recorder
    except Exception as e:
        db.rollback()
        detail = getattr(e, "detail", None) or str(e) or type(e).__name__
        recorder.fail(f"{type(e).__name__}: {detail}", (datetime.now(timezone.utc) - started).total_seconds())
        raise


def list_runs(db: Session, user_id: int, jd_id: Optional[int], limit: int) -> List[MatchRun]:
    query = db.query(MatchRun).filter(MatchRun.user_id == user_id)
    if jd_id is not None:
        query = query.filter(MatchRun.jd_id == jd_id)
    return query.order_by(MatchRun.id.desc()).limit(limit).all()


def get_run(db: Session, user_id: int, run_id: int) -> Optional[MatchRun]:
    return db.query(MatchRun).filter(MatchRun.id == run_id, MatchRun.user_id == user_id).first()
