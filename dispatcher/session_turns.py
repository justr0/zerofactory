"""Live-turn detection, the turn fence, and the gateway stop for worker sessions.

A worker session's turn can keep running after the dispatcher declared that
worker failed: a background-process notification starts a follow-up turn in the
same gateway-hosted session and it keeps editing the worktree (incident
2026-12-10, task zf-jz-3c534604). The supported cross-process interrupt is the
owner-side ``session.interrupt`` RPC, dialed through ``connect_gateway`` with
the Hermes home at the worker profile directory, addressed to the owner id
``session.resume`` returns, and confirmed by the gateway reporting the session
no longer running. ONE definition of "may still be live" decides every check:
a row of the worker profile's ``sessions`` table carrying the execution-id
token, with ``ended_at`` null and ``last_activity_at`` later than the anchor
minus the dispatcher cycle interval. Never the task's ``metadata.sessions``
entry; an open row with only older activity is idle. The lookup fails closed:
a read error, an ambiguous transcript, or any other unverifiable state reads as
live, never as permission to write.

Once a check has positively identified the turn as live, the task records the
durable turn fence (``TURN_FENCE_KEY``) — token, profile and a fixed anchor,
as task metadata of its own, separate from ``last_worker_failure`` and the
retry budget; its anchor is also the bounded wait's anchor. The fence survives
operator requeues and accepted completions, and clears only once the turn is
confirmed over: a successful no-live-match scan, or a stop reporting the
session no longer running.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from contextlib import closing, suppress
from pathlib import Path

from .config import DISPATCH_INTERVAL_SECONDS
from .worker_handoff import HEADER_INSTRUCTION, token_from_prompt

if __package__ == "dispatcher":
    from paths import resolve_profile_state_db  # type: ignore
else:
    from ..paths import resolve_profile_state_db  # type: ignore

#: How much older than the anchor an open row's activity may be before it is
#: idle: the dispatcher cycle interval, since a failure is recorded up to one
#: cycle after the worker actually exited.
LIVE_TURN_ACTIVITY_MARGIN_SECONDS = DISPATCH_INTERVAL_SECONDS

#: Bounded wait (seconds) across dispatcher cycles before a still-live turn
#: becomes a permanent failure instead of a delay.
LIVE_TURN_WAIT_SECONDS = 600

#: Task metadata that keeps "the previous execution's session turn may still
#: be live" apart from ``last_worker_failure`` and the retry budget, with the
#: payload ``{"worker_execution_id", "profile", "anchor"}`` and a fixed anchor.
TURN_FENCE_KEY = "previous_execution_turn"

#: Scan verdicts. ``live``: an open session row carries the dispatch token.
#: ``clear``: the scan succeeded and found none. ``unverifiable``: the
#: transcript could not be read or matches ambiguously — never permission.
TURN_LIVE = "live"
TURN_CLEAR = "clear"
TURN_UNVERIFIED = "unverifiable"

_STOP_JOIN_TIMEOUT_SECONDS = 25
_RPC_TIMEOUT_SECONDS = 8.0
_STOP_CONFIRM_POLLS = 4

_log = logging.getLogger(__name__)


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


def scan_execution_turn(
    execution_id: str,
    profile: str | None,
    *,
    state_db: Path | str | None = None,
) -> tuple[str, dict | None]:
    """Classify the execution's session turn: live, clear, or unverifiable.

    Mirrors the dashboard's stopped-session lookup: an open session whose
    newest valid dispatch header carries the token. ``clear`` is reserved for
    a successful check with no live match, or an execution that cannot have a
    Hermes session; an unreadable database, a read error, or two open sessions
    carrying the same token is ``unverifiable`` and callers must treat it as
    live.
    """
    if not isinstance(execution_id, str) or not execution_id:
        return TURN_CLEAR, None
    if state_db is None:
        if not profile:
            return TURN_CLEAR, None
        state_db = resolve_profile_state_db(profile)
        if state_db is None:
            return TURN_CLEAR, None
    conn = _open_state_db(state_db)
    if conn is None:
        # A missing transcript cannot host the execution's session; an
        # unreadable one (corrupt/locked) leaves the answer unknown.
        if not Path(state_db).expanduser().resolve().is_file():
            return TURN_CLEAR, None
        return TURN_UNVERIFIED, None
    match: tuple[str, object, object] | None = None
    try:
        # A readable database without the transcript schema carries no
        # dispatch evidence: a successful no-match, not unreadable.
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "sessions" not in tables or "messages" not in tables:
            return TURN_CLEAR, None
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
            # Newest valid header wins, the way the established stop lookup
            # resolves the execution: malformed header-like messages are
            # skipped, never allowed to hide an older valid one.
            token = None
            for (content,) in conn.execute(
                "SELECT content FROM messages "
                "WHERE session_id = ? AND role = 'user' AND content LIKE ? "
                "ORDER BY rowid DESC",
                (session_id, f"{HEADER_INSTRUCTION}%"),
            ):
                token = token_from_prompt(content)
                if token is not None:
                    break
            if token != execution_id:
                continue
            if match is not None:
                return TURN_UNVERIFIED, None  # Ambiguous: fail closed.
            row = conn.execute(
                "SELECT id, ended_at, last_activity_at FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return TURN_UNVERIFIED, None
            match = (row[0], row[1], row[2])
    except sqlite3.Error:
        return TURN_UNVERIFIED, None
    finally:
        conn.close()
    if match is None:
        return TURN_CLEAR, None
    return TURN_LIVE, {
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
    """The one definition of a live turn, used by every check: an open profile
    session row carrying the dispatch token whose activity is later than
    ``anchor_ts`` minus the dispatcher cycle interval; an ambiguous or
    unreadable transcript is live."""
    if type(anchor_ts) is not int or anchor_ts <= 0:
        return False
    verdict, session = scan_execution_turn(execution_id, profile, state_db=state_db)
    if verdict == TURN_CLEAR:
        # No readable row: closed session or no dispatch evidence — neither blocks.
        return False
    if verdict == TURN_UNVERIFIED or session is None:
        # Fail closed: never authorize a write off an unreadable transcript.
        return True
    cutoff = anchor_ts - LIVE_TURN_ACTIVITY_MARGIN_SECONDS
    stamp = session.get("last_activity_at")
    if stamp is None:
        return False  # No activity evidence: the definition cannot call it live.
    try:
        return float(stamp) > cutoff
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# The durable turn fence
# ---------------------------------------------------------------------------


def fence_payload(execution_id: str, profile: str | None, anchor: int) -> dict:
    return {
        "worker_execution_id": execution_id,
        "profile": profile,
        "anchor": int(anchor),
    }


def read_turn_fence(meta: dict | None) -> dict | None:
    """The task's recorded turn fence, or ``None`` without a well-formed one."""
    if not isinstance(meta, dict):
        return None
    fence = meta.get(TURN_FENCE_KEY)
    if not isinstance(fence, dict):
        return None
    execution_id = fence.get("worker_execution_id")
    anchor = fence.get("anchor")
    if not isinstance(execution_id, str) or not execution_id:
        return None
    if type(anchor) is not int or anchor <= 0:
        return None
    profile = fence.get("profile")
    return fence_payload(
        execution_id, profile if isinstance(profile, str) else None, anchor
    )


def _cas_write_turn_fence(cursor: sqlite3.Cursor, task_id: str, mutate) -> None:
    """Apply ``mutate`` to the row's metadata behind a compare-and-set."""
    try:
        row = cursor.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    except sqlite3.Error:
        return
    if row is None:
        return
    raw = row["metadata"] if isinstance(row, sqlite3.Row) else row[0]
    try:
        current = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return
    if not isinstance(current, dict):
        return
    mutate(current)
    with suppress(sqlite3.Error):
        cursor.execute(
            "UPDATE tasks SET metadata = ? WHERE id = ? AND metadata IS ?",
            (json.dumps(current), task_id, raw),
        )


def set_turn_fence(cursor: sqlite3.Cursor, task_id: str, fence: dict) -> None:
    """Record the fence as task metadata (compare-and-set; caller commits)."""
    _cas_write_turn_fence(
        cursor, task_id, lambda current: current.__setitem__(TURN_FENCE_KEY, fence)
    )


def clear_turn_fence_in_db(db_path: Path | str | None, task_id: str) -> None:
    """Drop the fence through its own connection (the spawn guard's path)."""
    if db_path is None:
        return
    try:
        with closing(sqlite3.connect(str(db_path), timeout=2.0)) as conn, conn:
            _cas_write_turn_fence(
                conn.cursor(),
                task_id,
                lambda current: current.pop(TURN_FENCE_KEY, None),
            )
    except sqlite3.Error as exc:
        _log.warning("Could not clear the turn fence for task %s: %s", task_id, exc)


# ---------------------------------------------------------------------------
# The gateway stop
# ---------------------------------------------------------------------------


def stop_execution_turn(execution_id: str, profile: str | None) -> bool | None:
    """Stop the execution's live session turn where it runs, and confirm it.

    Dials the worker profile's own gateway and issues the owner-side
    ``session.interrupt`` RPC, then confirms the session no longer reports a
    running turn. ``True``: confirmed over. ``None``: unknown — callers fall
    back to the bounded wait. ``False``: delivered but the turn kept running.
    """
    verdict, session = scan_execution_turn(execution_id, profile)
    if verdict == TURN_CLEAR:
        return True
    if verdict == TURN_UNVERIFIED or session is None:
        return None
    if not profile:
        return None
    state_db = resolve_profile_state_db(profile)
    if state_db is None:
        return None
    return _run_gateway_stop(
        Path(state_db).expanduser().resolve().parent, session["id"]
    )


def _run_gateway_stop(profile_home: Path, session_id: str) -> bool | None:
    """Dial the gateway on a dedicated thread so callers never host a loop."""
    outcome: dict[str, bool | None] = {}

    def _dial() -> None:
        try:
            outcome["verdict"] = asyncio.run(
                _interrupt_via_gateway(profile_home, session_id)
            )
        except BaseException as exc:  # A thread boundary must never leak.
            _log.warning(
                "Gateway stop for session %s did not confirm: %s", session_id, exc
            )
            outcome["verdict"] = None

    thread = threading.Thread(target=_dial, name="zf-turn-stop", daemon=True)
    thread.start()
    thread.join(_STOP_JOIN_TIMEOUT_SECONDS)
    if thread.is_alive():
        _log.warning("Gateway stop for session %s timed out", session_id)
        return None
    return outcome.get("verdict")


async def _interrupt_via_gateway(profile_home: Path, session_id: str) -> bool | None:
    """Interrupt one session through the profile gateway, confirming the stop."""
    from hermes_cli.gateway_client import connect_gateway

    import hermes_scope

    scope_token = hermes_scope.push_state(home=str(profile_home))
    try:
        async with connect_gateway() as client:
            snapshot = await client.rpc(
                "session.resume",
                session_id=session_id,
                omit_messages=True,
                _timeout=_RPC_TIMEOUT_SECONDS,
            )
            if not snapshot.get("running"):
                return True
            # ``session.resume`` resolves a transcript segment to its logical
            # owner and names that owner in the reply; the interrupt and the
            # confirmation must address the returned owner, not the transcript
            # id this lookup asked about.
            owner_id = snapshot.get("session_id") or session_id
            generation = snapshot.get("execution_generation")
            _log.info(
                "Interrupting live session turn %s (execution generation %s)",
                owner_id,
                generation,
            )
            await client.rpc(
                "session.interrupt",
                session_id=owner_id,
                execution_generation=generation,
                _timeout=_RPC_TIMEOUT_SECONDS,
            )
            for _ in range(_STOP_CONFIRM_POLLS):
                await asyncio.sleep(1)
                snapshot = await client.rpc(
                    "session.resume",
                    session_id=owner_id,
                    omit_messages=True,
                    _timeout=_RPC_TIMEOUT_SECONDS,
                )
                if not snapshot.get("running"):
                    return True
            return False
    finally:
        hermes_scope.pop_state(scope_token)
