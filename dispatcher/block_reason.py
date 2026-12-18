"""Resolve and record changes to a task's active blocked reason."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any

from . import review_cap_arbitration as _cap_arb


def take_review_park_cleanup(metadata: dict[str, Any]) -> tuple[bool, bool]:
    """Return whether metadata changed and whether an actual intent was retired."""
    removed = retired_intent = False
    for key in ("review_park_cleanup", "pending_review_park_cleanup"):
        if key in metadata:
            removed = True
            retired_intent |= isinstance(metadata.pop(key), dict)
    if removed:
        metadata.setdefault("terminal_pr_cleanup", False)
    removed_selector = "legacy_review_park_pr" in metadata
    metadata.pop("legacy_review_park_pr", None)
    return (
        removed or removed_selector,
        retired_intent and metadata.get("terminal_pr_cleanup") is False,
    )


_LEGACY_REVIEW_CAP_CHECKOUT = "review_cap_checkout"

_OPERATOR_PR_REVIEW = "operator_pr_review"


def _legacy_operator_review_hold(cursor, task_id, row, meta) -> bool:
    """Recognize old Human moves only when the row still has operator audit proof."""
    if (
        row["status"] != "blocked"
        or row["assignee"] != "human"
        or not row["pr_url"]
        or meta.get("blocked_reason_type") not in ("human-gate", "changes-requested")
        or not row["blocked_reason"]
        or row["blocked_reason"] == "AI session stopped by user"
        or meta.get("zf_bug_report")
        or meta.get("review_cap_reached")
        or meta.get("reviewer_handoff_pending")
        or meta.get("reviewer_handoff_worker_stop_unconfirmed")
        or _LEGACY_REVIEW_CAP_CHECKOUT in meta
    ):
        return False
    with closing(
        cursor.connection.execute(
            "SELECT actor, action, details FROM task_activity WHERE task_id = ? "
            "AND action IN ('blocked', 'status_change', 'move', 'update', 'recover_task', "
            "'changes_requested', 'stop_session') ORDER BY id DESC",
            (task_id,),
        )
    ) as events:
        for actor, action, details in events:
            if action == "update" and details in (
                "title updated; checkout ownership unchanged",
                "description updated; checkout ownership unchanged",
                "title updated; description updated; checkout ownership unchanged",
            ):
                continue
            operator = (
                actor
                and not actor.startswith("zf-")
                and actor not in ("dispatcher", "system")
            )
            if (
                operator
                and action == "move"
                and details
                in (
                    "Moved from todo to blocked",
                    "Moved from running to blocked",
                )
            ):
                continue
            return bool(
                operator and action == "blocked" and details == row["blocked_reason"]
            )
    return False


def _take_legacy_review_cap_checkout(metadata: dict[str, Any], *, now: int) -> bool:
    """Release the old routing hold without granting removal authority."""
    if _LEGACY_REVIEW_CAP_CHECKOUT not in metadata:
        return False
    del metadata[_LEGACY_REVIEW_CAP_CHECKOUT]
    metadata["review_checkout_journal_retired_at"] = {"legacy": True, "at": now}
    metadata["terminal_pr_cleanup"] = False
    return True


def _legacy_review_checkout_retired(metadata: dict[str, Any]) -> bool:
    retirement = metadata.get("review_checkout_journal_retired_at")
    return isinstance(retirement, dict) and retirement.get("legacy") is True


def take_terminal_checkout_cleanup(
    metadata: dict[str, Any], *, previous_metadata: dict[str, Any] | None = None
) -> bool:
    """Revoke terminal actions and any provisioning proof from before this write."""
    # A retained checkout may have newer provisioning proof even when the
    # cleanup marker is already false. A later departure revokes that too.
    retire = "terminal_pr_cleanup" in metadata or bool(metadata.get("close_pr"))
    if previous_metadata is not None:
        retire = (
            retire
            or "terminal_pr_cleanup" in previous_metadata
            or bool(previous_metadata.get("close_pr"))
        )
    metadata.pop("close_pr", None)
    if retire:
        metadata["terminal_pr_cleanup"] = False
    return retire


def record_terminal_checkout_cleanup_retirement(
    cursor: sqlite3.Cursor, task_id: str, *, actor: str, now: int
) -> None:
    cursor.execute(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
        "VALUES (?, ?, 'terminal_checkout_cleanup_retired', ?, ?)",
        (task_id, actor, "Terminal checkout cleanup retired", now),
    )


def take_pending_review_park_fix(
    metadata: dict[str, Any], *, now: int, hold_pr: bool
) -> bool:
    """Void an accepted FIX whose checkout has not been handed to the builder."""
    pending = metadata.get(_cap_arb.STATE_KEY)
    if (
        not isinstance(pending, dict)
        or pending.get("status") != _cap_arb.STATUS_FIX_REQUESTED
        or "decision_pr_url" not in pending
    ):
        return False

    state = _cap_arb.voided(pending, "fix-park-replaced", now)
    for key in ("decision_pr_url", "decision_builder", "decision_checkout_source"):
        state.pop(key, None)
    metadata[_cap_arb.STATE_KEY] = state
    metadata.pop("review_cap_reached", None)
    if "review_fix_checkout_journal" in metadata:
        del metadata["review_fix_checkout_journal"]
        if not _legacy_review_checkout_retired(metadata):
            metadata["review_checkout_journal_retired_at"] = now
    metadata["terminal_pr_cleanup"] = False
    if hold_pr:
        # Keep the replacement human hold terminal-only until deliberately released.
        metadata["operator_pr_hold"] = True
    return True


def record_pending_review_park_fix_retirement(
    cursor: sqlite3.Cursor, task_id: str, *, actor: str, now: int
) -> None:
    cursor.execute(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
        "VALUES (?, ?, 'review_cap_arbitration_void', ?, ?)",
        (task_id, actor, "Accepted FIX voided because its review park changed", now),
    )
    record_terminal_checkout_cleanup_retirement(cursor, task_id, actor=actor, now=now)


def record_review_park_cleanup_retirement(
    cursor: sqlite3.Cursor, task_id: str, *, actor: str, now: int
) -> None:
    cursor.execute(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
        "VALUES (?, ?, 'review_park_cleanup_retired', ?, ?)",
        (task_id, actor, "Review park checkout cleanup retired", now),
    )


def retire_review_park_cleanup(
    cursor: sqlite3.Cursor,
    task_id: str,
    metadata: dict[str, Any],
    *,
    actor: str,
    now: int,
) -> bool:
    """Retire removal authority in the same transaction as the task update."""
    removed, retired_intent = take_review_park_cleanup(metadata)
    if retired_intent:
        record_review_park_cleanup_retirement(cursor, task_id, actor=actor, now=now)
    return removed


def retire_review_park(
    cursor: sqlite3.Cursor,
    task_id: str,
    metadata: dict[str, Any],
    *,
    actor: str,
    now: int,
    hold_pr: bool = False,
) -> bool:
    """Retire the park's checkout and pending FIX in the caller's transaction."""
    changed = retire_review_park_cleanup(cursor, task_id, metadata, actor=actor, now=now)
    if take_pending_review_park_fix(metadata, now=now, hold_pr=hold_pr):
        record_pending_review_park_fix_retirement(cursor, task_id, actor=actor, now=now)
        return True
    return changed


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
