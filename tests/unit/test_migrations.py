"""Unit tests for the migration runner."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from migrations.runner import (
    get_applied_migrations,
    get_migration_status,
    run_migrations,
)


def test_migration_status_does_not_create_missing_database(tmp_path: Path):
    """Inspecting status for a missing database leaves the filesystem unchanged."""
    db_path = tmp_path / "missing.db"
    mdir = tmp_path / "migrations"
    mdir.mkdir()
    (mdir / "0001_first.sql").write_text("CREATE TABLE t (id INTEGER PRIMARY KEY);")

    status = get_migration_status(db_path=db_path, migrations_dir=mdir)

    assert [(item["version"], item["applied"]) for item in status] == [
        ("0001_first", False)
    ]
    assert not db_path.exists()


def test_migration_status_does_not_create_tracking_table(tmp_path: Path):
    """Untracked legacy databases report migrations pending without writes."""
    db_path = tmp_path / "legacy.db"
    mdir = tmp_path / "migrations"
    mdir.mkdir()
    (mdir / "0001_first.sql").write_text("CREATE TABLE t (id INTEGER PRIMARY KEY);")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE legacy (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    status = get_migration_status(db_path=db_path, migrations_dir=mdir)

    assert [(item["version"], item["applied"]) for item in status] == [
        ("0001_first", False)
    ]
    conn = sqlite3.connect(db_path)
    try:
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
            ).fetchone()
            is None
        )
    finally:
        conn.close()


def test_run_migrations_applies_pending_in_order_and_once(tmp_path: Path):
    """Pending migrations apply oldest-first and are recorded for idempotency."""
    mdir = tmp_path / "migrations"
    mdir.mkdir()
    (mdir / "0001_first.sql").write_text("CREATE TABLE t (id INTEGER PRIMARY KEY);")
    (mdir / "0002_second.sql").write_text("INSERT INTO t (id) VALUES (1);")

    conn = sqlite3.connect(tmp_path / "m.db")
    try:
        applied = run_migrations(conn, migrations_dir=mdir)
        assert applied == ["0001_first", "0002_second"]

        # Recorded in schema_migrations and idempotent on re-run.
        assert set(get_applied_migrations(conn)) == {"0001_first", "0002_second"}
        assert run_migrations(conn, migrations_dir=mdir) == []
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1
    finally:
        conn.close()


def test_run_migrations_preserves_semicolon_inside_sql_literal(tmp_path: Path):
    """Semicolons inside a quoted literal do not split a SQL migration."""
    mdir = tmp_path / "migrations"
    mdir.mkdir()
    (mdir / "0001_literal.sql").write_text(
        "CREATE TABLE sample (value TEXT);\nINSERT INTO sample VALUES ('alpha;beta');"
    )

    conn = sqlite3.connect(tmp_path / "literal.db")
    try:
        assert run_migrations(conn, migrations_dir=mdir) == ["0001_literal"]
        assert conn.execute("SELECT value FROM sample").fetchone()[0] == "alpha;beta"
    finally:
        conn.close()


def test_run_migrations_skips_initial_schema_for_untracked_existing_database(
    tmp_path: Path,
):
    """An existing tasks table is treated as the baseline before pending migrations."""
    mdir = tmp_path / "migrations"
    mdir.mkdir()
    (mdir / "0001_initial_schema.sql").write_text(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, repo_alias TEXT);"
    )
    (mdir / "0002_pending.sql").write_text(
        "CREATE TABLE migration_marker (id INTEGER PRIMARY KEY);"
    )

    conn = sqlite3.connect(tmp_path / "existing.db")
    try:
        conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY)")
        assert run_migrations(conn, migrations_dir=mdir) == ["0002_pending"]
        assert "0001_initial_schema" in get_applied_migrations(conn)
        assert "0002_pending" in get_applied_migrations(conn)
        assert run_migrations(conn, migrations_dir=mdir) == []
    finally:
        conn.close()


def test_migration_0001_initial_schema(tmp_path: Path):
    """Verify 0001 initial schema creates boards, board_repositories, tasks, and task_links with unified multi-repo structure."""
    from migrations import run_migrations

    conn = sqlite3.connect(tmp_path / "actual.db")
    try:
        applied = run_migrations(conn)
        assert "0001_initial_schema" in applied

        cur = conn.cursor()
        cur.execute("PRAGMA table_info(boards)")
        board_cols = {row[1] for row in cur.fetchall()}
        assert {
            "slug",
            "description",
            "architecture",
            "max_concurrent_running",
            "auto_record_memory",
            "automerge",
        }.issubset(board_cols)

        cur.execute("PRAGMA table_info(board_repositories)")
        repo_cols = {row[1] for row in cur.fetchall()}
        assert {
            "id",
            "board_slug",
            "repo_alias",
            "git_url",
            "target_branch",
            "additional_reviewer_usernames",
        }.issubset(repo_cols)

        cur.execute("PRAGMA table_info(tasks)")
        task_cols = {row[1] for row in cur.fetchall()}
        assert {
            "repo_alias",
            "worker_pid",
            "started_at",
            "blocked_reason",
        }.issubset(task_cols)

        cur.execute("PRAGMA table_info(task_links)")
        link_cols = {row[1] for row in cur.fetchall()}
        assert "link_type" in link_cols
    finally:
        conn.close()


_NATIVE_RESTART_MIGRATION = "0006_native_runner_start_intent"


@pytest.fixture
def native_0005_db(tmp_path):
    source = Path(__file__).parents[2] / "migrations"
    older = tmp_path / "migrations"
    older.mkdir()
    for path in source.glob("*.sql"):
        if path.stem < _NATIVE_RESTART_MIGRATION:
            (older / path.name).write_bytes(path.read_bytes())

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        run_migrations(conn, migrations_dir=older)
        conn.execute(
            "INSERT INTO boards (slug, created_at, updated_at) VALUES ('test', 1, 1)"
        )
        yield conn


def test_native_runner_start_intent_upgrades_existing_jobs(native_0005_db):
    conn = native_0005_db
    phases = ("queued", "starting", "running")
    conn.executemany(
        "INSERT INTO tasks (id, title, board_slug, status, assignee, "
        "created_at, updated_at) VALUES (?, ?, 'test', 'blocked', 'human', 1, 1)",
        ((name, name) for name in (*phases, "unreserved")),
    )
    conn.executemany(
        "INSERT INTO native_jobs (task_id, board_slug, workspace, state, cgroup, "
        "incarnation, generation, builder_argv, check_argv, phase, created_at) "
        "VALUES (?, 'test', ?, ?, ?, ?, 1, '[]', '[]', ?, 1)",
        (
            (
                phase,
                f"/ws/{phase}",
                f"/state/{phase}",
                f"/cg/{phase}",
                phase,
                "starting" if phase == "running" else phase,
            )
            for phase in phases
        ),
    )
    old_admit = (
        "UPDATE native_jobs SET phase = 'running' WHERE task_id = ? "
        "AND phase = 'starting' AND cancel_requested = 0"
    )
    assert conn.execute(old_admit, ("running",)).rowcount == 1
    conn.commit()
    assert run_migrations(conn) == [_NATIVE_RESTART_MIGRATION]
    assert run_migrations(conn) == []

    jobs = conn.execute(
        "SELECT task_id, phase, reason, drained, runner_admission_version "
        "FROM native_jobs ORDER BY task_id"
    ).fetchall()
    assert jobs == [
        ("queued", "queued", None, 0, 0),
        ("running", "running", None, 0, 0),
        ("starting", "held", "runner_start_unconfirmed", 0, 0),
    ]
    task = conn.execute(
        "SELECT status, assignee FROM tasks WHERE id = 'starting'"
    ).fetchone()
    assert task == ("blocked", "human")

    with pytest.raises(sqlite3.IntegrityError, match="marker must follow reservation"):
        conn.execute(
            "INSERT INTO native_jobs (task_id, board_slug, workspace, state, cgroup, "
            "incarnation, generation, builder_argv, check_argv, phase, created_at, "
            "runner_admission_version) VALUES ('unreserved', 'test', '/ws/unreserved', "
            "'/state/unreserved', '/cg/unreserved', 'unreserved', 1, '[]', '[]', "
            "'queued', 1, 1)"
        )

    read = (
        "SELECT phase, runner_start_deadline_ns, runner_start_lock, "
        "runner_admission_version FROM native_jobs WHERE task_id = 'queued'"
    )
    record = '["boot", 1, 2, "0123456789abcdef0123456789abcdef"]'
    issue = (
        "UPDATE native_jobs SET runner_start_deadline_ns = 10, "
        "runner_start_lock = ? WHERE task_id = 'queued'"
    )

    def update_job(update):
        return conn.execute(f"UPDATE native_jobs SET {update} WHERE task_id = 'queued'")

    assert conn.execute(read).fetchone() == ("queued", None, None, 0)
    with pytest.raises(sqlite3.IntegrityError, match="start intent cannot be changed"):
        conn.execute(issue, (record,))
    with pytest.raises(sqlite3.IntegrityError, match="requires a fresh marker"):
        update_job("runner_admission_version = 1")
    update_job("phase = 'starting'")
    with pytest.raises(sqlite3.IntegrityError):
        update_job("runner_start_deadline_ns = 10")
    conn.execute(issue, (record,))
    with pytest.raises(sqlite3.IntegrityError, match="requires a fresh marker"):
        conn.execute(old_admit, ("queued",))
    for update in (
        "runner_admission_version = 1",
        "phase = 'running', runner_admission_version = 2",
        "phase = 'running', runner_admission_version = 1, cancel_requested = 1",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="requires a fresh marker"):
            update_job(update)

    admit = "phase = 'running', runner_admission_version = 1"
    update_job("cancel_requested = 1")
    with pytest.raises(sqlite3.IntegrityError, match="requires a fresh marker"):
        update_job(f"{admit}, cancel_requested = 0")
    update_job("cancel_requested = 0")
    assert conn.execute(read).fetchone() == ("starting", 10, record, 0)
    assert update_job(admit).rowcount == 1

    for update in (
        "runner_start_deadline_ns = 11",
        "runner_start_lock = 'other'",
        "runner_start_deadline_ns = NULL, runner_start_lock = NULL",
    ):
        with pytest.raises(
            sqlite3.IntegrityError, match="start intent cannot be changed"
        ):
            update_job(update)
    with pytest.raises(sqlite3.IntegrityError, match="requires a fresh marker"):
        update_job("runner_admission_version = 0")
    assert conn.execute(read).fetchone() == ("running", 10, record, 1)

    update_job("phase = 'starting'")
    with pytest.raises(sqlite3.IntegrityError, match="requires a fresh marker"):
        update_job(admit)
    assert conn.execute(read).fetchone() == ("starting", 10, record, 1)

    update_job("phase = 'cancelled', drained = 1")
    archive = (
        "INSERT INTO native_retired_jobs (task_id, board_slug, workspace, state, "
        "cgroup, incarnation, generation, builder_argv, check_argv, phase, "
        "cancel_requested, drained, reason, created_at, broker_number, broker_phase, "
        "retired_at) SELECT task_id, board_slug, workspace, state, cgroup, "
        "incarnation, generation, builder_argv, check_argv, phase, cancel_requested, "
        "drained, reason, created_at, 2, 'cancelled', 2 FROM native_jobs "
        "WHERE task_id = 'queued'"
    )
    with pytest.raises(sqlite3.IntegrityError, match="exact runner start intent"):
        conn.execute(archive)


def test_native_publication_cutover_preserves_read_only_receipts(native_0005_db):
    conn = native_0005_db
    receipts = {}
    for number, task_id in enumerate(("previous", "current"), start=1):
        branch = f"task/{task_id}"
        url = f"https://github.com/owner/repo/pull/{number}"
        conn.execute(
            "INSERT INTO tasks (id, title, board_slug, repo_alias, status, assignee, "
            "created_at, updated_at) VALUES (?, ?, 'test', 'repo', 'blocked', "
            "'human', 1, 1)",
            (task_id, task_id),
        )
        conn.execute(
            "INSERT INTO native_jobs (task_id, board_slug, workspace, state, cgroup, "
            "incarnation, generation, builder_argv, check_argv, phase, drained, "
            "created_at) VALUES (?, 'test', ?, ?, ?, ?, 1, '[]', '[]', 'packaged', 1, 1)",
            (task_id, f"/ws/{task_id}", f"/state/{task_id}", f"/cg/{task_id}", task_id),
        )
        conn.execute(
            "INSERT INTO native_retired_jobs (task_id, board_slug, workspace, state, "
            "cgroup, incarnation, generation, builder_argv, check_argv, phase, "
            "cancel_requested, drained, reason, created_at, broker_number, broker_phase, "
            "retired_at) SELECT task_id, board_slug, workspace, state, cgroup, "
            "incarnation, generation, builder_argv, check_argv, phase, cancel_requested, "
            "drained, reason, created_at, 3, 'packaged', 2 FROM native_jobs "
            "WHERE task_id = ?",
            (task_id,),
        )
        conn.execute("DELETE FROM native_jobs WHERE task_id = ?", (task_id,))
        conn.execute(
            "UPDATE tasks SET status = 'todo', assignee = 'zf-reviewer', "
            "branch_name = ?, pr_url = ? WHERE id = ?",
            (branch, url, task_id),
        )
        receipts[task_id] = (
            task_id,
            "test",
            "repo",
            "owner/repo",
            "main",
            branch,
            "a" * 40,
            "b" * 40,
            "c" * 64,
            url,
        )

    def insert_receipt(table, receipt, *, replace=False):
        verb = "INSERT OR REPLACE" if replace else "INSERT"
        return conn.execute(
            f"{verb} INTO {table} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", receipt
        )

    old_name = "native_publications"
    new_name = "native_publication_receipts"
    previous, current = receipts["previous"], receipts["current"]
    insert_receipt(old_name, previous)
    conn.commit()
    assert run_migrations(conn) == [_NATIVE_RESTART_MIGRATION]

    relation = conn.execute(
        "SELECT type FROM sqlite_master WHERE name = ?", (old_name,)
    ).fetchone()
    assert relation == ("view",)
    read = "SELECT * FROM native_publications ORDER BY task_id"
    assert conn.execute(read).fetchall() == [previous]
    with pytest.raises(sqlite3.OperationalError, match="because it is a view"):
        insert_receipt(old_name, current)
    with pytest.raises(sqlite3.IntegrityError, match="exact archived and routed task"):
        insert_receipt(new_name, (*current[:-1], previous[-1]))
    insert_receipt(new_name, current)
    with pytest.raises(sqlite3.IntegrityError, match="exact archived and routed task"):
        insert_receipt(new_name, previous, replace=True)

    for statement in ("UPDATE {} SET pr_url = 'other'", "DELETE FROM {}"):
        with pytest.raises(sqlite3.OperationalError, match="because it is a view"):
            conn.execute(statement.format(old_name))
        with pytest.raises(sqlite3.IntegrityError, match="receipt is immutable"):
            conn.execute(statement.format(new_name))
    assert conn.execute(read).fetchall() == [current, previous]


def test_init_db_applies_pending_migration_to_existing_database(
    tmp_path: Path, monkeypatch
):
    """Normal initialization migrates populated databases and remains idempotent."""
    import dashboard.db as dashboard_db

    db_path = tmp_path / "existing.db"
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    source_migrations = Path(__file__).parents[2] / "migrations"
    (migrations_dir / "0001_initial_schema.sql").write_text(
        (source_migrations / "0001_initial_schema.sql").read_text()
    )
    conn = sqlite3.connect(db_path)
    try:
        from migrations import runner

        runner.run_migrations(conn, migrations_dir=migrations_dir)
        conn.commit()
    finally:
        conn.close()
    (migrations_dir / "0002_pending.sql").write_text(
        "CREATE TABLE migration_marker (id INTEGER PRIMARY KEY);"
    )

    monkeypatch.setenv("ZEROFACTORY_DB", str(db_path))
    dashboard_db._DB_INITIALIZED_PATHS.discard(db_path.resolve())
    monkeypatch.setattr(
        "migrations.run_migrations",
        lambda conn: runner.run_migrations(conn, migrations_dir=migrations_dir),
    )

    dashboard_db.init_db()
    dashboard_db.init_db(force=True)

    conn = sqlite3.connect(db_path)
    try:
        assert "0002_pending" in get_applied_migrations(conn)
        assert conn.execute("SELECT COUNT(*) FROM migration_marker").fetchone()[0] == 0
    finally:
        conn.close()
