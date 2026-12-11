"""Live-turn detection for dispatched worker sessions.

A task's worktree must never have two writers. A worker session's turn can keep
running after the dispatcher has declared that worker failed: Hermes delivers a
background-process notification as a follow-up turn in the same gateway-hosted
session, the wrapper's exit artifact reports the failure, and the turn keeps
editing the worktree (incident 2026-12-10, task zf-jz-3c534604: the follow-up
turn ran API calls for 35 minutes after the retry was spawned).

Hermes v1.0.0 has no supported cross-process interrupt for a gateway-hosted
turn: ``agent.interrupt_compat.request_hard_interrupt`` is in-process, the
gateway control socket serves identify/status/restart verbs only, and
``session.interrupt`` needs an interactive session-authority websocket client.
Stopping the whole gateway service is not an option either. So the dispatcher
cannot stop the turn; it can only refuse to hand the worktree to another writer
while the turn may still be live. ONE definition of "may still be live" below
decides that for every check (failure requeue, worker attachment, packaging):

a row of the worker profile's ``sessions`` table that belongs to the task —
found by the execution-id token, the way the stopped-session lookup does it —
has ``ended_at`` null, and has ``last_activity_at`` later than the recorded
failure time minus the dispatcher cycle interval. Never the task's
``metadata.sessions`` entry, and never an open row on its own: an open row
whose activity is older than that is idle and must not block.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .config import DISPATCH_INTERVAL_SECONDS
from .worker_handoff import HEADER_INSTRUCTION, token_from_prompt

if __package__ == "dispatcher":
    from paths import resolve_profile_state_db  # type: ignore
else:
    from ..paths import resolve_profile_state_db  # type: ignore

#: How much older than the anchor an open row's activity may be before the row
#: is idle. The dispatcher cycle interval: a failure is recorded up to one cycle
#: after the worker actually exited, so activity within that window is evidence
#: the turn was still running when the failure was booked.
LIVE_TURN_ACTIVITY_MARGIN_SECONDS = DISPATCH_INTERVAL_SECONDS

#: Bounded wait (seconds) across dispatcher cycles before a still-live turn is
#: treated as a permanent failure instead of a delay. The incident's follow-up
#: turn ran 35 minutes; a bounded wait converts that into a park for a human.
LIVE_TURN_WAIT_SECONDS = 600

_WAITING_PROFILE_KEYS = ("profile", "assignee")


def turn_wait_expired(anchor_ts: int, *, now: int | None = None) -> bool:
    """Whether the bounded wait for this turn's end has run out."""
    if type(anchor_ts) is not int or anchor_ts <= 0:
        return False
    current = int(now) if now is not None else int(time.time())
    return current - anchor_ts > LIVE_TURN_WAIT_SECONDS


def _open_state_db(state_db: Path | str | None) -> sqlite3.Connection | None:
    """Read-only connection to the profile transcript database, or ``None``."""
    path = Path(state_db).expanduser().resolve() if state_db is not None else None
    if path is None or not path.is_file():
        return None
    try:
        uri = f"{path.as_uri()}?mode=ro"
        return sqlite3.connect(uri, timeout=2, uri=True)
    except (sqlite3.Error, ValueError, TypeError, OSError):
        return None


def find_execution_session(
    execution_id: str,
    profile: str | None,
    *,
    state_db: Path | str | None = None,
) -> dict | None:
    """The profile's open session row carrying this dispatch's token.

    Mirrors the dashboard's stopped-session lookup: an open session whose
    transcript contains the token as a dispatch header. Returns the row as
    ``{"id", "ended_at", "last_activity_at"}``, or ``None`` without exactly one
    match — an unreadable database, another profile's rows, and a closed session
    all degrade to "no session". Two open sessions carrying the same token is
    not a readable state and must not read as idle, so callers treat the
    ambiguous result as live.
    """
    if not isinstance(execution_id, str) or not execution_id:
        return None
    if state_db is None:
        if not profile:
            return None
        state_db = resolve_profile_state_db(profile)
        if state_db is None:
            return None
    conn = _open_state_db(state_db)
    if conn is None:
        return None
    match: tuple[str, object, object] | None = None
    try:
        candidates = conn.execute(
            """
            SELECT s.id FROM sessions s
            WHERE s.ended_at IS NULL AND EXISTS (
                SELECT 1 FROM messages m
                WHERE m.session_id = s.id AND m.role = 'user'
                  AND instr(m.content, ?) > 0
            )
            """,
            (execution_id,),
        ).fetchall()
        for (session_id,) in candidates:
            rows = conn.execute(
                "SELECT content FROM messages "
                "WHERE session_id = ? AND role = 'user' AND content LIKE ? "
                "ORDER BY rowid DESC LIMIT 1",
                (session_id, f"{HEADER_INSTRUCTION}%"),
            ).fetchall()
            token = token_from_prompt(rows[0][0]) if rows else None
            if token != execution_id:
                continue
            if match is not None:
                return None  # Ambiguous: fail closed, never as idle.
            row = conn.execute(
                "SELECT id, ended_at, last_activity_at FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            match = (row[0], row[1], row[2])
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if match is None:
        return None
    return {
        "id": match[0],
        "ended_at": match[1],
        "last_activity_at": match[2],
    }


def execution_turn_is_live(
    execution_id: str,
    profile: str | None,
    anchor_ts: int,
    *,
    now: int | None = None,
    state_db: Path | str | None = None,
) -> bool:
    """The one definition of a live turn, used by every check.

    An open profile session row carrying the dispatch token whose activity is
    later than ``anchor_ts`` minus the dispatcher cycle interval. ``anchor_ts``
    is the recorded failure time on the failure paths and the check time on the
    packaging path. An open row with only older activity is idle and does not
    block; an ambiguous or unreadable transcript is treated as live.
    """
    if type(anchor_ts) is not int or anchor_ts <= 0:
        return False
    session = find_execution_session(execution_id, profile, state_db=state_db)
    if session is None:
        # No readable row: either the session is closed (turn over) or the
        # transcript carries no evidence of this dispatch. Neither blocks.
        return False
    if session.get("ended_at") is not None:
        return False
    cutoff = anchor_ts - LIVE_TURN_ACTIVITY_MARGIN_SECONDS
    stamp = session.get("last_activity_at")
    if stamp is None:
        return False  # No activity evidence: the definition cannot call it live.
    try:
        return float(stamp) > cutoff
    except (TypeError, ValueError):
        return False
