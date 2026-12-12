"""Live-turn detection, the turn fence, and the gateway stop for worker sessions.

A worker session's turn can keep running after the dispatcher declared that
worker failed (incident 2026-12-10, task zf-jz-3c534604). The supported
interrupt is the owner-side ``session.interrupt`` RPC via ``connect_gateway``
with the Hermes home at the worker profile directory, addressed to the owner
id ``session.resume`` returns and confirmed by the session reporting it
stopped. ONE definition of "may still be live" decides every check
(``scan_execution_turn``); a live turn is recorded as the durable fence
(``TURN_FENCE_KEY``), bound to the task snapshot its check was authorized
against.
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

#: The dispatcher cycle interval: a failure is recorded up to one cycle late.
LIVE_TURN_ACTIVITY_MARGIN_SECONDS = DISPATCH_INTERVAL_SECONDS

LIVE_TURN_WAIT_SECONDS = 600

#: The turn fence: token, profile and a fixed anchor, apart from the retry budget.
TURN_FENCE_KEY = "previous_execution_turn"

#: Scan verdicts; anything unverifiable reads as live, never permission.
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


#: Refusal text shared by the spawn boundaries.
LIVE_TURN_REFUSAL = (
    "the previous execution's session turn is still live in its profile "
    "transcript; the gateway stop did not confirm it ended, and attaching "
    "another worker would put two writers into the worktree"
)


def ensure_previous_turn_is_over(
    task_id, task_meta, assignee, *, now=None, fence=None
) -> str:
    """The shared fixed-anchor stop/wait/park decision at worker boundaries.

    Returns ``"clear"``, ``"wait"`` inside the bounded wait, or ``"park"`` past
    it. ``fence`` overrides the metadata's fence for callers that have already
    ensured it against their own snapshot; this guard never writes task metadata.
    """
    fence = fence if fence is not None else read_turn_fence(task_meta)
    if fence is None:
        return "clear"
    execution_id = fence["worker_execution_id"]
    profile = fence["profile"] or assignee
    settled, _stopped = settle_execution_turn(
        execution_id, profile, anchor_ts=fence["anchor"]
    )
    if settled:
        return "clear"
    if turn_wait_expired(fence["anchor"], now=now):
        _log.error(
            "Refusing to attach worker for task %s: its previous execution's "
            "session turn (failed execution %s) outlived the %ss bounded wait",
            task_id,
            execution_id,
            LIVE_TURN_WAIT_SECONDS,
        )
        return "park"
    _log.error(
        "Refusing to attach worker for task %s: %s (failed execution %s)",
        task_id,
        LIVE_TURN_REFUSAL,
        execution_id,
    )
    return "wait"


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

    An open session whose newest valid dispatch header carries the token, the
    ``anchor_ts`` cutoff applied before a match counts as live and before
    matches are called ambiguous. ``clear`` is only a successful no-live-match
    check or an execution that cannot have a Hermes session; anything else is
    unverifiable and reads as live.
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
            "SELECT s.id, s.last_activity_at FROM sessions s "
            "WHERE s.ended_at IS NULL AND EXISTS ("
            "SELECT 1 FROM messages m WHERE m.session_id = s.id "
            "AND m.role = 'user' AND instr(m.content, ?) > 0)",
            (execution_id,),
        ).fetchall()
        for session_id, stamp in candidates:
            # Newest valid header wins: malformed header-like messages never
            # hide one; a headerless token-bearing candidate is unresolved.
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
                return TURN_UNVERIFIED, None
            if token != execution_id:
                continue
            if anchor_ts is None or (
                isinstance(stamp, (int, float))
                and stamp > anchor_ts - LIVE_TURN_ACTIVITY_MARGIN_SECONDS
            ):
                fresh += 1
                live = (session_id, stamp)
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


def execution_may_have_started(meta, worker_pid=None, started_at=None) -> bool:
    """A reservation alone is not evidence that this execution could write."""
    return (
        worker_pid is not None
        or started_at is not None
        or any(
            meta.get(key) not in (None, "")
            for key in ("worker_pid", "worker_process_identity", "session_id")
        )
    )


def ensure_retired_execution_fence(
    meta, execution_id, profile, now, *, may_have_started=True
):
    """Bind an execution the recover route retires to the turn fence.

    Recovery retires the execution before the first reaper pass and its turn
    may still be live: the fence keeps the token and original profile so no
    worker or git write precedes its stop. Returns the fence written, or
    ``None`` without a token or when already bound.
    """
    if not may_have_started or not isinstance(execution_id, str) or not execution_id:
        return None
    fence = read_turn_fence(meta)
    if fence is not None and fence["worker_execution_id"] == execution_id:
        return None
    fence = fence_payload(
        execution_id,
        profile if isinstance(profile, str) and profile.startswith("zf-") else None,
        now,
    )
    meta[TURN_FENCE_KEY] = fence
    return fence


def settle_execution_turn(
    execution_id, profile, *, anchor_ts=None
) -> tuple[bool, bool]:
    """One scan per boundary: classify the execution's turn, then stop it.

    Returns ``(settled, stopped)``. ``settled`` — no live turn, or the stop
    confirmed it ended. ``stopped`` — a live turn was stopped through the
    gateway, so the caller must recheck task ownership before its next write;
    otherwise callers wait or park.
    """
    if type(anchor_ts) is not int or anchor_ts <= 0:
        return True, False
    verdict, session = scan_execution_turn(execution_id, profile, anchor_ts=anchor_ts)
    if verdict == TURN_CLEAR:
        return True, False
    if verdict == TURN_UNVERIFIED or session is None or not profile:
        return False, False
    state_db = resolve_profile_state_db(profile)
    if state_db is None:
        return False, False
    state_home = Path(state_db).expanduser().resolve().parent
    if _run_gateway_stop(state_home, session["id"]) is True:
        return True, True
    return False, False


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
