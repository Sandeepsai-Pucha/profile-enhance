"""
services/auto_indexing_service.py
──────────────────────────────────
Background auto-indexing — keeps indexed profiles in sync with the stream
Drive folders without anyone clicking "Run Index Pipeline".

Every AUTO_INDEX_INTERVAL_HOURS (default 8) per user, it runs the same
incremental Drive indexing as the manual button: new files and files whose
Drive modifiedTime changed are (re-)indexed and their existing DB row is
updated in place; unchanged files are skipped without downloading.

Who / what gets auto-indexed:
  Users with a stored Google refresh_token, for the streams they have
  already indexed from Drive at least once (i.e. streams that have profiles
  for that user). A user who never indexed a stream manually is never
  auto-indexed — no surprise AI-token spend.

Scheduling:
  A daemon thread wakes every _CHECK_EVERY_SECS and runs any user whose
  users.last_auto_indexed_at is older than the interval. The timestamp is
  stored in the DB, so app restarts (e.g. uvicorn --reload) don't reset the
  clock or trigger extra runs. Like the cancel flags in indexing_service,
  this assumes a single app process.

Config (.env):
  AUTO_INDEX_ENABLED=true          # set false to turn the scheduler off
  AUTO_INDEX_INTERVAL_HOURS=8
"""

import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from db.session import SessionLocal
from modules.talent.models import CandidateProfile
from modules.auth.models import User
from integrations.google_drive import refresh_user_access_token
from modules.indexing.service import (
    STREAM_DRIVE_FOLDERS, index_drive_folder,
    try_start_run, finish_run, is_run_in_progress, clear_cancel,
    start_progress, finish_progress,
)

AUTO_INDEX_ENABLED        = os.getenv("AUTO_INDEX_ENABLED", "true").lower() in ("1", "true", "yes")
AUTO_INDEX_INTERVAL_HOURS = float(os.getenv("AUTO_INDEX_INTERVAL_HOURS", "8"))

_CHECK_EVERY_SECS  = 15 * 60   # how often the thread looks for users that are due
_STARTUP_DELAY_SECS = 60       # let the app finish starting before the first check

_stop_event = threading.Event()
_thread: Optional[threading.Thread] = None

# Summary of each user's most recent auto run (in memory — shown in the UI)
_last_results: Dict[int, Dict[str, Any]] = {}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _is_configured(folder_id: str) -> bool:
    return bool(folder_id) and not folder_id.startswith("sample_")


def auto_index_streams(db: Session, user_id: int) -> List[str]:
    """Streams this user has indexed from Drive before and that have a real folder configured."""
    rows = (
        db.query(CandidateProfile.stream)
        .filter(CandidateProfile.user_id == user_id, CandidateProfile.stream.isnot(None))
        .distinct()
        .all()
    )
    return sorted(
        r.stream for r in rows
        if _is_configured(STREAM_DRIVE_FOLDERS.get(r.stream, ""))
    )


def run_auto_index_for_user(db: Session, user: User) -> Optional[Dict[str, Any]]:
    """
    Incrementally index every auto-index stream for one user. Returns a
    summary dict, or None if there was nothing to do / a run was already
    in progress (manual or auto).
    """
    streams = auto_index_streams(db, user.id)
    if not streams:
        return None
    if not try_start_run(user.id):
        print(f"[AutoIndex] User {user.id}: indexing already in progress - will retry next check")
        return None

    started = _now()
    summary: Dict[str, Any] = {
        "started_at": started.isoformat(), "streams": streams,
        "indexed": 0, "updated": 0, "skipped": 0, "errors": [],
    }
    start_progress(user.id, "auto")
    try:
        clear_cancel(user.id)
        access_token = refresh_user_access_token(user, db)
        if not access_token:
            summary["errors"].append("No Google access token — sign in again to enable auto-indexing.")
        else:
            for stream in streams:
                print(f"[AutoIndex] User {user.id}: syncing {stream} folder")
                try:
                    result = index_drive_folder(
                        access_token = access_token,
                        folder_id    = STREAM_DRIVE_FOLDERS[stream],
                        user_id      = user.id,
                        db           = db,
                        skip_indexed = True,
                        stream       = stream,
                    )
                except Exception as e:
                    summary["errors"].append(f"{stream}: {e}")
                    continue
                summary["indexed"] += result.get("indexed", 0)
                summary["updated"] += result.get("updated", 0)
                summary["skipped"] += result.get("skipped", 0)
                summary["errors"]  += [f"{stream}: {err}" for err in result.get("errors", [])]
                if result.get("stopped") or result.get("cancelled"):
                    break   # AI quota exhausted / user pressed Stop — try again next interval

        # Recorded even when some files failed: failures go to the failed-parses
        # queue, and retrying every 15 min would just burn quota.
        user.last_auto_indexed_at = started
        db.commit()
    except Exception as e:
        db.rollback()
        summary["errors"].append(f"Auto-index run failed: {e}")
    finally:
        finish_progress(user.id)
        finish_run(user.id)
        clear_cancel(user.id)

    summary["finished_at"] = _now().isoformat()
    _last_results[user.id] = summary
    print(
        f"[AutoIndex] User {user.id} done — {summary['indexed']} new, {summary['updated']} updated, "
        f"{summary['skipped']} unchanged, {len(summary['errors'])} error(s)"
    )
    return summary


def _due_users(db: Session) -> List[User]:
    cutoff = _now() - timedelta(hours=AUTO_INDEX_INTERVAL_HOURS)
    users = db.query(User).filter(User.refresh_token.isnot(None)).all()
    return [
        u for u in users
        if _as_utc(u.last_auto_indexed_at) is None or _as_utc(u.last_auto_indexed_at) <= cutoff
    ]


def _check_once() -> None:
    db = SessionLocal()
    try:
        for user in _due_users(db):
            if _stop_event.is_set():
                return
            try:
                run_auto_index_for_user(db, user)
            except Exception as e:
                print(f"[AutoIndex] User {user.id} failed: {e}")
    finally:
        db.close()


def _loop() -> None:
    if _stop_event.wait(_STARTUP_DELAY_SECS):
        return
    while not _stop_event.is_set():
        try:
            _check_once()
        except Exception as e:
            print(f"[AutoIndex] Check failed: {e}")
        _stop_event.wait(_CHECK_EVERY_SECS)


def start_auto_indexer() -> None:
    global _thread
    if not AUTO_INDEX_ENABLED:
        print("[AutoIndex] Disabled (AUTO_INDEX_ENABLED=false)")
        return
    if _thread and _thread.is_alive():
        return
    _stop_event.clear()
    _thread = threading.Thread(target=_loop, name="auto-indexer", daemon=True)
    _thread.start()
    print(f"[AutoIndex] Scheduler started - every {AUTO_INDEX_INTERVAL_HOURS:g}h per user")


def stop_auto_indexer() -> None:
    _stop_event.set()


def get_auto_index_status(db: Session, user: User) -> Dict[str, Any]:
    """What the Indexing page shows about auto-indexing for this user."""
    last = _as_utc(user.last_auto_indexed_at)
    streams = auto_index_streams(db, user.id)
    next_run = None
    if AUTO_INDEX_ENABLED and streams and user.refresh_token:
        next_run = (last + timedelta(hours=AUTO_INDEX_INTERVAL_HOURS)) if last else _now()
    return {
        "enabled":        AUTO_INDEX_ENABLED,
        "interval_hours": AUTO_INDEX_INTERVAL_HOURS,
        "streams":        streams,
        "has_drive_access": bool(user.refresh_token),
        "running":        is_run_in_progress(user.id),
        "last_run_at":    last.isoformat() if last else None,
        "next_run_at":    next_run.isoformat() if next_run else None,
        "last_result":    _last_results.get(user.id),
    }
