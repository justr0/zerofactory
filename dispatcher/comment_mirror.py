"""Persist GitHub review mirrors independently of review routing."""

import sqlite3


def mirror_github_review_comment(
    cursor: sqlite3.Cursor,
    task_id: str,
    github_item_id: str,
    author: str,
    body: str,
    created_at: int,
    *,
    activity_details: str | None = None,
    activity_actor: str | None = None,
) -> bool:
    """Mirror an item once, without committing the caller's transaction."""
    # Releasing an outermost savepoint would commit the mirror immediately.
    if not cursor.connection.in_transaction:
        cursor.execute("BEGIN")
    cursor.execute("SAVEPOINT zf_github_review_mirror")
    try:
        cursor.execute(
            "INSERT INTO github_review_mirrors (task_id, github_item_id) VALUES (?, ?) "
            "ON CONFLICT(task_id, github_item_id) DO NOTHING",
            (task_id, github_item_id),
        )
        inserted = cursor.rowcount == 1
        if inserted:
            cursor.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) "
                "VALUES (?, ?, ?, ?)",
                (task_id, author, body, created_at),
            )
            if activity_details is not None:
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                    "VALUES (?, ?, 'review_comment', ?, ?)",
                    (
                        task_id,
                        author if activity_actor is None else activity_actor,
                        activity_details,
                        created_at,
                    ),
                )
    except BaseException:
        if cursor.connection.in_transaction:
            cursor.execute("ROLLBACK TO zf_github_review_mirror")
            cursor.execute("RELEASE zf_github_review_mirror")
        raise
    cursor.execute("RELEASE zf_github_review_mirror")
    return inserted
