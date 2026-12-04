"""Resolve and record changes to a task's active blocked reason."""

from __future__ import annotations

import sqlite3


def keeps_block_reason(
    previous_status: str, next_status: str, requested_reason: str | None
) -> bool:
    """A bookkeeping write to an existing park keeps its current reason."""
    return previous_status == next_status == "blocked" and requested_reason is None


def resolve_block_reason(
    previous_status: str,
    previous_reason: str | None,
    next_status: str,
    requested_reason: str | None = None,
) -> str | None:
    """Set an explicit reason, keep it while parked, or clear it on exit."""
    if keeps_block_reason(previous_status, next_status, requested_reason):
        return previous_reason
    return requested_reason if next_status == "blocked" else None


def record_block_reason_change(
    cursor: sqlite3.Cursor,
    task_id: str,
    *,
    actor: str,
    now: int,
    previous_status: str,
    previous_reason: str | None,
    next_status: str,
    next_reason: str | None,
    action: str = "blocked",
    explicit_block: bool = False,
) -> bool:
    """Append block history in the caller's transaction, including explicit re-blocks."""
    if next_status != "blocked":
        return False
    if (
        not explicit_block
        and previous_status == "blocked"
        and previous_reason == next_reason
    ):
        return False
    cursor.execute(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            task_id,
            actor,
            action,
            "No reason provided" if next_reason is None else next_reason,
            now,
        ),
    )
    return True


def park_task_with_reason(
    cursor: sqlite3.Cursor,
    task_id: str,
    *,
    actor: str,
    now: int,
    previous_status: str,
    previous_reason: str | None,
    reason: str,
    metadata_json: str,
    explicit_block: bool = False,
) -> bool:
    """Park a task with human ownership and preserve its reason in the same write."""
    cursor.execute(
        "UPDATE tasks SET status = 'blocked', assignee = 'human', "
        "blocked_reason = ?, metadata = ?, updated_at = ? WHERE id = ?",
        (reason, metadata_json, now, task_id),
    )
    if cursor.rowcount != 1:
        return False
    record_block_reason_change(
        cursor,
        task_id,
        actor=actor,
        now=now,
        previous_status=previous_status,
        previous_reason=previous_reason,
        next_status="blocked",
        next_reason=reason,
        explicit_block=explicit_block,
    )
    return True
