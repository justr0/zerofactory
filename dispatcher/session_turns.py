"""Live-turn detection, the turn fence, and the gateway stop for worker sessions.

A worker session's turn can keep running after the dispatcher declared that
worker failed (incident 2026-12-10, task zf-jz-3c534604): a follow-up turn
from a background notification keeps editing the worktree. The supported
interrupt is the owner-side ``session.interrupt`` RPC via ``connect_gateway``
with the Hermes home at the worker profile directory, addressed to the owner
id ``session.resume`` returns and confirmed by the session reporting it
stopped.

ONE definition of "may still be live" decides every check: an open row of the
worker profile's ``sessions`` table carrying the execution-id token whose
``last_activity_at`` is later than the anchor minus the dispatcher cycle
interval — never the task's ``metadata.sessions`` entry; an open row with
only older activity is idle. The lookup fails closed: a read error, an
ambiguous transcript, or any other unverifiable state reads as live, never
as permission to write. A positively-live turn is recorded as the durable
turn fence (``TURN_FENCE_KEY``) — token, profile, fixed anchor — separate
from ``last_worker_failure`` and the retry budget; its anchor bounds the
wait. The fence survives requeues and accepted completions for the life of
the execution: a clear scan or confirmed stop ends the observation, not the
identity; only a later execution or a finished task replaces it. Every fence
write is bound to the task snapshot its check was authorized against.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from pathlib import Path

from .config import DISPATCH_INTERVAL_SECONDS
from .worker_handoff import HEADER_INSTRUCTION, token_from_prompt

if __package__ == "dispatcher":
    from paths import resolve_profile_state_db  # type: ignore
else:
    from ..paths import resolve_profile_state_db  # type: ignore

#: An open row older than the anchor minus this is idle: the dispatcher cycle
#: interval, since a failure is recorded up to one cycle after the exit.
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
    execution_id, profile, *, anchor_ts=None, state_db=None
) -> tuple[str, dict | None]:
    """Classify the execution's session turn: live, clear, or unverifiable.

    An open session whose newest valid dispatch header carries the token,
    with the ``anchor_ts`` cutoff applied before a match counts as live and
    before matches are called ambiguous. ``clear`` is only a successful
    no-live-match check or an execution that cannot have a Hermes session;
    anything unverifiable (unreadable or ambiguous transcript, a headerless
    token-bearing candidate) reads as live.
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
        # A missing transcript cannot host the session; unreadable is unknown.
        if not Path(state_db).expanduser().resolve().is_file():
            return TURN_CLEAR, None
        return TURN_UNVERIFIED, None
    live: tuple[str, object] | None = None
    fresh = 0
    try:
        # No transcript schema: a successful no-match, not unreadable.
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
            # Newest valid header wins, as the established stop lookup
            # resolves it: malformed header-like messages never hide one.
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
            if token is None:
                # Token without a header: unresolved, never a proven non-match.
                return TURN_UNVERIFIED, None
            if token != execution_id:
                continue
            row = conn.execute(
                "SELECT id, last_activity_at FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return TURN_UNVERIFIED, None
            stamp = row[1]
            if anchor_ts is None or (
                isinstance(stamp, (int, float))
                and stamp > anchor_ts - LIVE_TURN_ACTIVITY_MARGIN_SECONDS
            ):
                fresh += 1
                live = row
    except sqlite3.Error:
        return TURN_UNVERIFIED, None
    finally:
        conn.close()
    if fresh > 1:
        return TURN_UNVERIFIED, None  # Ambiguous: fail closed.
    if fresh == 1 and live is not None:
        return TURN_LIVE, {
            "id": live[0],
            "ended_at": None,
            "last_activity_at": live[1],
        }
    return TURN_CLEAR, None


def execution_turn_is_live(
    execution_id, profile, anchor_ts, *, now=None, state_db=None
) -> bool:
    """The one live-turn definition every check shares; unverifiable is live."""
    if type(anchor_ts) is not int or anchor_ts <= 0:
        return False
    verdict, _session = scan_execution_turn(
        execution_id, profile, anchor_ts=anchor_ts, state_db=state_db
    )
    return verdict != TURN_CLEAR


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


def stop_execution_turn(execution_id, profile, *, anchor_ts=None) -> bool | None:
    """Stop the execution's live session turn where it runs, and confirm it.

    Dials the worker profile's own gateway and issues the owner-side
    ``session.interrupt`` RPC, then confirms the session no longer reports a
    running turn. ``True``: confirmed over. ``None``: unknown — callers fall
    back to the bounded wait. ``False``: delivered but the turn kept running.
    """
    verdict, session = scan_execution_turn(execution_id, profile, anchor_ts=anchor_ts)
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
