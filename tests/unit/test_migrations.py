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
_NATIVE_REPAIR_MIGRATION = "0007_repair_native_runner_start_intent"
_MIGRATIONS = Path(__file__).parents[2] / "migrations"
_DRAFT_RECEIPT_TIMESTAMP = 123456789
_RUNNER_START_LOCK = '["boot", 1, 2, "0123456789abcdef0123456789abcdef"]'
_INTENT_COLUMNS = ", runner_start_deadline_ns, runner_start_lock"


@pytest.fixture
def native_0005_db(tmp_path):
    older = tmp_path / "migrations"
    older.mkdir()
    for path in _MIGRATIONS.glob("*.sql"):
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
    assert run_migrations(conn) == [_NATIVE_RESTART_MIGRATION, _NATIVE_REPAIR_MIGRATION]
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
    record = _RUNNER_START_LOCK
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
    with pytest.raises(sqlite3.IntegrityError, match="exact runner start intent"):
        _archive_job(conn, "queued", 2, "cancelled")


def _insert_native_job(conn, task_id, phase):
    conn.execute(
        "INSERT INTO tasks (id, title, board_slug, repo_alias, status, assignee, "
        "blocked_reason, created_at, updated_at) VALUES (?, ?, 'test', 'repo', "
        "'blocked', 'human', 'native hold', 1, 1)",
        (task_id, task_id),
    )
    conn.execute(
        "INSERT INTO native_jobs (task_id, board_slug, workspace, state, cgroup, "
        "incarnation, generation, builder_argv, check_argv, phase, created_at) "
        "VALUES (?, 'test', ?, ?, ?, ?, 1, '[\"builder\"]', '[\"check\"]', ?, 1)",
        (
            task_id,
            f"/ws/{task_id}",
            f"/state/{task_id}",
            f"/cg/{task_id}",
            task_id,
            phase,
        ),
    )


def _issue_native_start_intent(conn, task_id):
    conn.execute(
        "UPDATE native_jobs SET runner_start_deadline_ns = 10, runner_start_lock = ? "
        "WHERE task_id = ?",
        (_RUNNER_START_LOCK, task_id),
    )


def _archive_job(
    conn, task_id, broker_number, broker_phase, *, intent_columns="", marker=None
):
    columns = (
        "task_id, board_slug, workspace, state, cgroup, incarnation, generation, "
        "builder_argv, check_argv, phase, cancel_requested, drained, reason, created_at"
    )
    marker_column = ", runner_admission_version" if marker is not None else ""
    marker_value = ", ?" if marker is not None else ""
    params = (broker_number, broker_phase)
    if marker is not None:
        params += (marker,)
    conn.execute(
        f"INSERT INTO native_retired_jobs ({columns}, broker_number, broker_phase, "
        f"retired_at{intent_columns}{marker_column}) "
        f"SELECT {columns}, ?, ?, 2{intent_columns}{marker_value} FROM native_jobs "
        "WHERE task_id = ?",
        (*params, task_id),
    )


def _prepare_native_publication(conn, task_id, number, *, intent_columns=""):
    branch = f"task/{task_id}"
    url = f"https://github.com/owner/repo/pull/{number}"
    _insert_native_job(conn, task_id, "starting" if intent_columns else "packaged")
    if intent_columns:
        _issue_native_start_intent(conn, task_id)
    conn.execute(
        "UPDATE native_jobs SET phase = 'packaged', drained = 1 WHERE task_id = ?",
        (task_id,),
    )
    _archive_job(conn, task_id, 3, "packaged", intent_columns=intent_columns)
    conn.execute("DELETE FROM native_jobs WHERE task_id = ?", (task_id,))
    conn.execute(
        "UPDATE tasks SET status = 'todo', assignee = 'zf-reviewer', "
        "branch_name = ?, pr_url = ? WHERE id = ?",
        (branch, url, task_id),
    )
    return (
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


def _insert_receipt(conn, table, receipt, *, replace=False):
    verb = "INSERT OR REPLACE" if replace else "INSERT"
    return conn.execute(
        f"{verb} INTO {table} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", receipt
    )


def test_native_publication_cutover_preserves_read_only_receipts(native_0005_db):
    conn = native_0005_db
    old_name = "native_publications"
    new_name = "native_publication_receipts"
    previous = _prepare_native_publication(conn, "previous", 1)
    current = _prepare_native_publication(conn, "current", 2)
    _insert_receipt(conn, old_name, previous)
    conn.commit()
    assert run_migrations(conn) == [_NATIVE_RESTART_MIGRATION, _NATIVE_REPAIR_MIGRATION]

    relation = conn.execute(
        "SELECT type FROM sqlite_master WHERE name = ?", (old_name,)
    ).fetchone()
    assert relation == ("view",)
    read = "SELECT * FROM native_publications ORDER BY task_id"
    assert conn.execute(read).fetchall() == [previous]
    with pytest.raises(sqlite3.OperationalError, match="because it is a view"):
        _insert_receipt(conn, old_name, current)
    with pytest.raises(sqlite3.IntegrityError, match="exact archived and routed task"):
        _insert_receipt(conn, new_name, (*current[:-1], previous[-1]))
    _insert_receipt(conn, new_name, current)
    with pytest.raises(sqlite3.IntegrityError, match="exact archived and routed task"):
        _insert_receipt(conn, new_name, previous, replace=True)

    for statement in ("UPDATE {} SET pr_url = 'other'", "DELETE FROM {}"):
        with pytest.raises(sqlite3.OperationalError, match="because it is a view"):
            conn.execute(statement.format(old_name))
        with pytest.raises(sqlite3.IntegrityError, match="receipt is immutable"):
            conn.execute(statement.format(new_name))
    assert conn.execute(read).fetchall() == [current, previous]


def _record_native_0006(conn):
    conn.execute(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
        (_NATIVE_RESTART_MIGRATION, _DRAFT_RECEIPT_TIMESTAMP),
    )
    conn.commit()


def _install_native_0006_draft(conn, *, historical_archive=False):
    # The live draft installed only these columns and triggers. 56ca20c additionally
    # archived both intent fields, but did not authenticate an admission marker.
    prefixes = (
        "ALTER TABLE native_jobs ADD COLUMN runner_start_",
        "CREATE TRIGGER native_jobs_runner_start_intent_",
    )
    if historical_archive:
        prefixes += (
            "ALTER TABLE native_retired_jobs ADD COLUMN runner_start_",
            "CREATE TRIGGER native_retired_jobs_exact_start_intent ",
        )
    frozen = _MIGRATIONS / f"{_NATIVE_RESTART_MIGRATION}.sql"
    admission_match = "AND job.runner_admission_version IS NEW.runner_admission_version"
    statement = ""
    for line in frozen.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("--"):
            continue
        if historical_archive and line.strip() == admission_match:
            continue
        statement += line + "\n"
        if sqlite3.complete_statement(statement):
            if statement.startswith(prefixes):
                conn.execute(statement)
            statement = ""
    _record_native_0006(conn)


def _schema(conn):
    # Ignore whitespace, not the constraints and trigger bodies.
    return [
        (kind, name, table, " ".join(sql.split()) if sql is not None else None)
        for kind, name, table, sql in conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"
        )
    ]


def _apply_only_native_repair(conn):
    applied = get_applied_migrations(conn)
    assert applied[_NATIVE_RESTART_MIGRATION] == _DRAFT_RECEIPT_TIMESTAMP
    assert run_migrations(conn) == [_NATIVE_REPAIR_MIGRATION]
    after = get_applied_migrations(conn)
    assert after.pop(_NATIVE_REPAIR_MIGRATION) > 0
    assert after == applied
    assert run_migrations(conn) == []


def test_native_repair_is_noop_on_complete_0006_with_active_jobs(native_0005_db):
    conn = native_0005_db
    conn.executescript((_MIGRATIONS / f"{_NATIVE_RESTART_MIGRATION}.sql").read_text())
    _record_native_0006(conn)
    receipt = _prepare_native_publication(
        conn, "published", 1, intent_columns=_INTENT_COLUMNS
    )
    _insert_receipt(conn, "native_publication_receipts", receipt)
    for phase in ("starting", "running"):
        _insert_native_job(conn, phase, "starting")
        _issue_native_start_intent(conn, phase)
    conn.execute(
        "UPDATE native_jobs SET phase = 'running', runner_admission_version = 1 "
        "WHERE task_id = 'running'"
    )
    conn.commit()

    def snapshot():
        return tuple(
            conn.execute(statement).fetchall()
            for statement in (
                "PRAGMA schema_version",
                "SELECT * FROM sqlite_schema ORDER BY type, name",
                "SELECT * FROM native_jobs ORDER BY task_id",
                "SELECT * FROM native_retired_jobs ORDER BY task_id",
                "SELECT * FROM native_publication_receipts ORDER BY task_id",
                "SELECT * FROM tasks ORDER BY id",
            )
        )

    before = snapshot()
    _apply_only_native_repair(conn)
    assert snapshot() == before


@pytest.mark.parametrize("historical_archive", [False, True], ids=["live", "56ca20c"])
def test_native_repair_restores_exact_schema_and_preserves_draft_evidence(
    native_0005_db, historical_archive
):
    conn = native_0005_db
    _install_native_0006_draft(conn, historical_archive=historical_archive)
    intent_columns = _INTENT_COLUMNS if historical_archive else ""
    receipt = _prepare_native_publication(
        conn, "published", 1, intent_columns=intent_columns
    )
    _insert_receipt(conn, "native_publications", receipt)
    # The publication must survive even if today's task status no longer
    # satisfies the original receipt-insertion trigger.
    conn.execute(
        "UPDATE tasks SET status = 'blocked', assignee = 'human', "
        "blocked_reason = 'operator hold' WHERE id = 'published'"
    )
    _insert_native_job(conn, "held", "starting")
    _issue_native_start_intent(conn, "held")
    conn.execute("UPDATE native_jobs SET phase = 'held', reason = 'operator hold'")
    _insert_native_job(conn, "ready", "queued")
    conn.commit()

    jobs = conn.execute("SELECT * FROM native_jobs ORDER BY task_id").fetchall()
    retired = conn.execute("SELECT * FROM native_retired_jobs").fetchone()
    tasks = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
    with closing(sqlite3.connect(":memory:")) as fresh:
        fresh.execute("PRAGMA foreign_keys = ON")
        assert run_migrations(fresh)[-2:] == [
            _NATIVE_RESTART_MIGRATION,
            _NATIVE_REPAIR_MIGRATION,
        ]
        expected_schema = _schema(fresh)

    conn.execute("BEGIN")
    _apply_only_native_repair(conn)
    assert not conn.in_transaction
    assert _schema(conn) == expected_schema
    assert conn.execute("SELECT * FROM native_jobs ORDER BY task_id").fetchall() == [
        (*row, 0) for row in jobs
    ]
    added_fields = (0,) if historical_archive else (None, None, 0)
    assert conn.execute("SELECT * FROM native_retired_jobs").fetchall() == [
        (*retired, *added_fields)
    ]
    assert conn.execute("SELECT * FROM tasks ORDER BY id").fetchall() == tasks
    for table in ("native_publications", "native_publication_receipts"):
        assert conn.execute(f"SELECT * FROM {table}").fetchall() == [receipt]
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()

    conn.execute("UPDATE native_jobs SET phase = 'starting' WHERE task_id = 'ready'")
    _issue_native_start_intent(conn, "ready")
    with pytest.raises(sqlite3.IntegrityError, match="requires a fresh marker"):
        conn.execute("UPDATE native_jobs SET phase = 'running' WHERE task_id = 'ready'")
    conn.execute(
        "UPDATE native_jobs SET phase = 'running', runner_admission_version = 1 "
        "WHERE task_id = 'ready'"
    )
    conn.execute(
        "UPDATE native_jobs SET phase = 'cancelled', drained = 1 WHERE task_id = 'ready'"
    )
    with pytest.raises(sqlite3.IntegrityError, match="exact runner start intent"):
        _archive_job(
            conn, "ready", 2, "cancelled", intent_columns=_INTENT_COLUMNS, marker=0
        )
    _archive_job(
        conn, "ready", 2, "cancelled", intent_columns=_INTENT_COLUMNS, marker=1
    )
    conn.execute("DELETE FROM native_jobs WHERE task_id = 'ready'")
    assert conn.execute(
        "SELECT runner_start_deadline_ns, runner_start_lock, runner_admission_version "
        "FROM native_retired_jobs WHERE task_id = 'ready'"
    ).fetchone() == (10, _RUNNER_START_LOCK, 1)


def _assert_native_repair_refused(conn, error, message):
    conn.commit()
    before = tuple(conn.iterdump())
    schema_version = conn.execute("PRAGMA schema_version").fetchone()
    with pytest.raises(error, match=message):
        run_migrations(conn)
    assert not conn.in_transaction
    assert conn.execute("PRAGMA schema_version").fetchone() == schema_version
    assert tuple(conn.iterdump()) == before


@pytest.mark.parametrize("phase", ["starting", "running"])
def test_native_repair_requires_quiescent_draft_jobs(native_0005_db, phase):
    conn = native_0005_db
    _install_native_0006_draft(conn)
    _insert_native_job(conn, "active", "starting")
    _issue_native_start_intent(conn, "active")
    conn.execute("UPDATE native_jobs SET phase = ?", (phase,))
    _assert_native_repair_refused(
        conn, RuntimeError, "native jobs are starting or running"
    )

    conn.execute("UPDATE native_jobs SET phase = 'held', reason = 'operator hold'")
    conn.commit()
    _apply_only_native_repair(conn)
    assert conn.execute(
        "SELECT phase, reason, runner_start_deadline_ns, runner_start_lock, "
        "runner_admission_version FROM native_jobs"
    ).fetchone() == ("held", "operator hold", 10, _RUNNER_START_LOCK, 0)


@pytest.mark.parametrize("damage", ["trigger", "constraint"])
def test_native_repair_refuses_unrecognized_schema(native_0005_db, damage):
    conn = native_0005_db
    _install_native_0006_draft(conn, historical_archive=True)
    if damage == "trigger":
        conn.execute("DROP TRIGGER native_retired_jobs_exact_start_intent")
        conn.execute(
            "CREATE TRIGGER native_retired_jobs_exact_start_intent "
            "BEFORE INSERT ON native_retired_jobs BEGIN SELECT 1; END"
        )
        name = "native_retired_jobs_exact_start_intent"
    else:
        conn.execute(
            "ALTER TABLE native_jobs ADD COLUMN runner_admission_version "
            "INTEGER NOT NULL DEFAULT 0"
        )
        name = "native_jobs"
    _assert_native_repair_refused(conn, RuntimeError, name)


def test_native_repair_refuses_partial_archive_intent(native_0005_db):
    conn = native_0005_db
    _install_native_0006_draft(conn)
    conn.execute(
        "ALTER TABLE native_retired_jobs ADD COLUMN runner_start_deadline_ns INTEGER"
    )
    receipt = _prepare_native_publication(
        conn, "published", 1, intent_columns=", runner_start_deadline_ns"
    )
    _insert_receipt(conn, "native_publications", receipt)

    # Replaying 0006 could add the missing lock column and canonical trigger,
    # while preserving an archived deadline with no matching lock.
    _assert_native_repair_refused(conn, RuntimeError, "native_retired_jobs")


@pytest.mark.skipif(
    not hasattr(sqlite3.Connection, "autocommit"),
    reason="requires sqlite3.Connection.autocommit",
)
def test_native_repair_refuses_autocommit_connection(native_0005_db):
    _install_native_0006_draft(native_0005_db)
    with closing(sqlite3.connect(":memory:", autocommit=True)) as conn:
        native_0005_db.backup(conn)
        conn.execute("PRAGMA foreign_keys = ON")
        changes = conn.total_changes
        _assert_native_repair_refused(conn, ValueError, "autocommit=True")
        assert conn.total_changes == changes


def test_native_repair_rolls_back_all_ddl_if_receipt_insertion_fails(native_0005_db):
    conn = native_0005_db
    _install_native_0006_draft(conn)
    receipt = _prepare_native_publication(conn, "published", 1)
    _insert_receipt(conn, "native_publications", receipt)
    conn.execute(
        "CREATE TRIGGER reject_repair_receipt BEFORE INSERT ON schema_migrations "
        f"WHEN NEW.version = '{_NATIVE_REPAIR_MIGRATION}' "
        "BEGIN SELECT RAISE(ABORT, 'repair receipt rejected'); END"
    )
    _assert_native_repair_refused(
        conn, sqlite3.IntegrityError, "repair receipt rejected"
    )

    conn.execute("DROP TRIGGER reject_repair_receipt")
    conn.commit()
    _apply_only_native_repair(conn)
    assert conn.execute("SELECT * FROM native_publication_receipts").fetchall() == [
        receipt
    ]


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
