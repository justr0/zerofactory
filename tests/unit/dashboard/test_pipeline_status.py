import json
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from multiprocessing import get_context
from pathlib import Path

import pytest

from dispatcher import pipeline_observation as observation


def _packaging_child(rows, db, channel):
    with sqlite3.connect(db) as conn:
        finishes = [observation.begin_packaging(row, db, conn) for row in rows]
        channel.send(all(finish is not None for finish in finishes))
        if not channel.recv():
            os._exit(17)
        for finish in finishes:
            if finish is not None:
                finish()


def _packaging_pre_replace_child(row, db, channel):
    from unittest.mock import patch

    def exit_before_replace(temp, pointer):
        assert pointer == temp.with_name("current")
        channel.send(temp.name)
        channel.recv()
        os._exit(17)

    with (
        closing(sqlite3.connect(db)) as conn,
        patch.object(Path, "replace", exit_before_replace),
    ):
        observation.begin_packaging(row, db, conn)


@pytest.mark.skipif(os.name not in ("posix", "nt"), reason="requires platform locks")
@pytest.mark.parametrize(
    ("crash", "attempt_count"),
    [(False, 1), (True, 1), (True, observation._PACKAGING_SWEEP_BATCH + 1)],
)
def test_packaging_attempt_across_processes(initialized_db, crash, attempt_count):
    from dispatcher.scheduler import run_dispatch_cycle

    context = get_context("spawn")
    parent, child = context.Pipe()
    rows = [
        dict(id=f"test-packaging-{i}", status="running", metadata={"awaiting_pr": True})
        for i in range(attempt_count)
    ]
    row = rows[0]
    folders = [observation._attempt_dir(row["id"], initialized_db) for row in rows]
    folder = folders[0]
    pointer = folder / "current"
    process = context.Process(
        target=_packaging_child, args=(rows, initialized_db, child)
    )
    process.start()
    child.close()
    try:
        assert parent.poll(10) and parent.recv()
        with ThreadPoolExecutor(4) as executor:
            assert all(
                executor.map(
                    lambda _: observation.packaging_active(
                        row, initialized_db, [], None
                    ),
                    range(8),
                )
            )
        assert not observation.packaging_active(
            dict(row, status="todo"), initialized_db, [], None
        )
        assert not observation.packaging_active(
            row, initialized_db.with_name("other.db"), [], None
        )
        assert not observation.packaging_active(
            row, initialized_db, [{"id": 500}], None
        )
        payload = pointer.read_bytes()
        leaf = folder / json.loads(payload)["nonce"]
        result = run_dispatch_cycle(initialized_db)
        assert result["ok"] and result["dispatched"] == 0, result
        assert pointer.read_bytes() == payload
        assert leaf.is_file()

        parent.send(not crash)
        process.join(10)
        assert process.exitcode == (17 if crash else 0)
        assert not observation.packaging_active(row, initialized_db, [], None)
        if crash:
            assert all((folder / "current").is_file() for folder in folders)
            assert pointer.read_bytes() == payload
            assert leaf.is_file()
            result = run_dispatch_cycle(initialized_db)
            assert result["ok"] and result["dispatched"] == 0, result
            if attempt_count > 1:
                assert 0 < sum(folder.exists() for folder in folders) < attempt_count
                for _ in range(2):
                    result = run_dispatch_cycle(initialized_db)
                    assert result["ok"] and result["dispatched"] == 0, result
        assert not any(folder.exists() for folder in folders)
    finally:
        if process.is_alive():
            process.terminate()
            process.join(10)
        parent.close()


@pytest.mark.skipif(os.name not in ("posix", "nt"), reason="requires platform locks")
@pytest.mark.parametrize("with_replacement", [False, True])
def test_idle_dispatch_reaps_packaging_crash_before_replace(
    initialized_db, with_replacement
):
    from dispatcher.scheduler import run_dispatch_cycle

    row = dict(id="test-unpublished-packaging", status="running")
    folder = observation._attempt_dir(row["id"], initialized_db)
    pointer = folder / "current"
    context = get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(
        target=_packaging_pre_replace_child, args=(row, initialized_db, child)
    )
    process.start()
    child.close()
    replacement_finish = None
    try:
        assert parent.poll(10)
        temp = folder / parent.recv()
        leaf = temp.with_suffix("")
        assert temp.is_file()
        assert leaf.is_file()
        assert not pointer.exists()

        result = run_dispatch_cycle(initialized_db)
        assert result["ok"] and result["dispatched"] == 0, result
        assert temp.is_file()
        assert leaf.is_file()
        assert not pointer.exists()

        parent.send(None)
        process.join(10)
        assert process.exitcode == 17
        assert temp.is_file()
        assert leaf.is_file()
        assert not pointer.exists()

        if with_replacement:
            with closing(sqlite3.connect(initialized_db)) as conn:
                replacement_finish = observation.begin_packaging(
                    row, initialized_db, conn
                )
            assert replacement_finish is not None
            replacement = pointer.read_bytes()

        for _ in range(3):
            result = run_dispatch_cycle(initialized_db)
            assert result["ok"] and result["dispatched"] == 0, result
        assert not temp.exists()
        assert not leaf.exists()
        if with_replacement:
            assert pointer.read_bytes() == replacement
            assert observation.packaging_active(row, initialized_db, [], None)
        else:
            assert not folder.exists()
    finally:
        if process.is_alive():
            process.terminate()
            process.join(10)
        parent.close()
        if replacement_finish is not None:
            replacement_finish()


@pytest.mark.skipif(os.name not in ("posix", "nt"), reason="requires platform locks")
def test_packaging_sweep_resumes_large_folder_without_blocking_later_folder(
    initialized_db,
):
    root = observation._attempt_dir("first", initialized_db).parent
    root.mkdir(mode=0o700, parents=True)
    for task in ("first", "second"):
        observation._attempt_dir(task, initialized_db).mkdir(mode=0o700)
    with observation._try_packaging_store_lock(root):
        large, later = (path for path in root.iterdir() if path.is_dir())
    for folder, count in ((large, observation._PACKAGING_SWEEP_BATCH * 2), (later, 1)):
        for i in range(count):
            nonce = f"{i:032x}"
            (folder / nonce).touch()
            (folder / f"{nonce}.tmp").touch()

    observation.sweep_retired_packaging_pointers()
    assert not later.exists()
    assert any(large.iterdir())

    for _ in range(5):
        observation.sweep_retired_packaging_pointers()
    assert not large.exists()


@pytest.mark.skipif(os.name not in ("posix", "nt"), reason="requires platform locks")
def test_packaging_sweep_requires_unpublished_attempt_leaf_to_be_unlocked(
    initialized_db,
):
    folder = observation._attempt_dir("locked-unpublished", initialized_db)
    folder.parent.mkdir(mode=0o700, parents=True)
    folder.mkdir(mode=0o700)
    leaf = folder / ("1" * 32)
    temp = leaf.with_suffix(".tmp")
    release = observation._open_leaf(leaf, publish=True)
    try:
        # Leave the store lock available to exercise the leaf probe itself.
        temp.touch()
        observation.sweep_retired_packaging_pointers()
        assert leaf.is_file()
        assert temp.is_file()
    finally:
        release()

    observation.sweep_retired_packaging_pointers()
    assert not folder.exists()


@pytest.mark.skipif(os.name not in ("posix", "nt"), reason="requires platform locks")
@pytest.mark.parametrize(
    "corruption", ["malformed", "invalid_fingerprint", "oversized", "unreadable"]
)
def test_packaging_sweep_reaps_only_abandoned_nonces_with_corrupt_current(
    initialized_db, monkeypatch, corruption
):
    folder = observation._attempt_dir("corrupt-packaging-pointer", initialized_db)
    folder.parent.mkdir(mode=0o700, parents=True)
    folder.mkdir(mode=0o700)
    pointer = folder / "current"
    locked = folder / ("1" * 32)
    abandoned = folder / ("2" * 32)
    orphan_temp = (folder / ("3" * 32)).with_suffix(".tmp")
    payload = json.dumps(
        dict(
            version=1,
            nonce=abandoned.name,
            fingerprint="invalid" if corruption == "invalid_fingerprint" else "a" * 64,
            audit_watermark=0,
        )
    ).encode()
    if corruption == "malformed":
        payload = b"not a packaging pointer"
    elif corruption == "oversized":
        payload = payload.ljust(513)
    elif corruption == "unreadable":
        read_pointer = observation._read_pointer

        def deny_pointer(path):
            if path == pointer:
                raise PermissionError(path)
            return read_pointer(path)

        monkeypatch.setattr(observation, "_read_pointer", deny_pointer)
    pointer.write_bytes(payload)
    locked_temp = locked.with_suffix(".tmp")
    abandoned_temp = abandoned.with_suffix(".tmp")
    abandoned.touch()
    abandoned_temp.touch()
    orphan_temp.touch()
    release = observation._open_leaf(locked, publish=True)
    try:
        locked_temp.touch()
        observation.sweep_retired_packaging_pointers()

        assert pointer.read_bytes() == payload
        assert locked.is_file()
        assert locked_temp.is_file()
        assert not abandoned.exists()
        assert not abandoned_temp.exists()
        assert not orphan_temp.exists()
    finally:
        release()


@pytest.mark.skipif(os.name not in ("posix", "nt"), reason="requires platform locks")
@pytest.mark.parametrize("with_pointer", [False, True])
def test_packaging_sweep_reaps_artifacts_without_attempt_leaf(
    initialized_db, with_pointer
):
    row = dict(id="missing-packaging-leaf", status="running")
    folder = observation._attempt_dir(row["id"], initialized_db)
    folder.parent.mkdir(mode=0o700, parents=True)
    folder.mkdir(mode=0o700)
    nonce = "1" * 32
    payload = json.dumps(
        dict(
            version=1,
            nonce=nonce,
            fingerprint=observation.digest(row),
            audit_watermark=0,
        )
    )
    (folder / f"{nonce}.tmp").write_text(payload, encoding="utf-8")
    if with_pointer:
        (folder / "current").write_text(payload, encoding="utf-8")

    observation.sweep_retired_packaging_pointers()

    assert not folder.exists()


@pytest.mark.skipif(os.name not in ("posix", "nt"), reason="requires platform locks")
def test_packaging_finish_preserves_replacement_published_during_teardown(
    initialized_db, monkeypatch
):
    row = dict(id="test-packaging", status="running")
    folder = observation._attempt_dir(row["id"], initialized_db)
    pointer = folder / "current"
    open_leaf = observation._open_leaf
    replacement_finish = replacement_payload = None

    with closing(sqlite3.connect(initialized_db)) as conn:

        def open_first_leaf(path, *, publish):
            release = open_leaf(path, publish=publish)
            if not publish:
                return release

            def release_and_replace():
                nonlocal replacement_finish, replacement_payload
                release()
                replacement_finish = observation.begin_packaging(
                    row, initialized_db, conn
                )
                replacement_payload = pointer.read_bytes()

            return release_and_replace

        with monkeypatch.context() as patch:
            patch.setattr(observation, "_open_leaf", open_first_leaf)
            finish = observation.begin_packaging(row, initialized_db, conn)
        assert finish is not None
        old_payload = pointer.read_bytes()
        try:
            finish()
            assert replacement_finish is not None
            assert pointer.read_bytes() == replacement_payload != old_payload
            assert observation.packaging_active(row, initialized_db, [], None)
        finally:
            if replacement_finish is not None:
                replacement_finish()
        assert not folder.exists()


@pytest.mark.skipif(os.name not in ("posix", "nt"), reason="requires platform locks")
@pytest.mark.parametrize(
    ("with_replacement", "retry_finish"),
    [(False, True), (False, False), (True, True), (True, False)],
)
def test_packaging_marker_operations_skip_contended_store_lock(
    initialized_db, with_replacement, retry_finish
):
    from dispatcher.process_manager import _stop_marker_lock
    from dispatcher.scheduler import run_dispatch_cycle

    row = dict(id="test-packaging", status="running")
    folder = observation._attempt_dir(row["id"], initialized_db)
    pointer = folder / "current"

    def try_publish(row):
        with closing(sqlite3.connect(initialized_db)) as conn:
            new_finish = observation.begin_packaging(row, initialized_db, conn)
        if new_finish is not None:
            new_finish()
        return new_finish is not None

    with closing(sqlite3.connect(initialized_db)) as conn:
        finish = observation.begin_packaging(row, initialized_db, conn)
        assert finish is not None
        replacement_finish = None
        try:
            old_leaf = folder / json.loads(pointer.read_bytes())["nonce"]
            if with_replacement:
                replacement_finish = observation.begin_packaging(
                    row, initialized_db, conn
                )
                assert replacement_finish is not None
            payload = pointer.read_bytes()
            assert observation.packaging_active(row, initialized_db, [], None)
            assert old_leaf.is_file()

            # Release the lock before joining the executor if a regression blocks.
            with ThreadPoolExecutor(1) as executor, _stop_marker_lock(folder.parent):
                assert executor.submit(try_publish, row).result(timeout=3) is False
                executor.submit(finish).result(timeout=3)

                assert pointer.read_bytes() == payload
                assert not old_leaf.exists()
                assert (
                    observation.packaging_active(row, initialized_db, [], None)
                    is with_replacement
                )
                result = executor.submit(run_dispatch_cycle, initialized_db).result(
                    timeout=3
                )
                assert result["ok"] and result["dispatched"] == 0, result
                assert pointer.read_bytes() == payload

            if retry_finish:
                finish()
                if with_replacement:
                    assert pointer.read_bytes() == payload
                else:
                    assert not folder.exists()

            result = run_dispatch_cycle(initialized_db)
            assert result["ok"] and result["dispatched"] == 0, result
            if with_replacement:
                assert pointer.read_bytes() == payload
                assert observation.packaging_active(row, initialized_db, [], None)
            else:
                assert not pointer.exists()
                assert not folder.exists()
        finally:
            finish()
            if replacement_finish is not None:
                replacement_finish()

    assert not folder.exists()


@pytest.mark.skipif(os.name not in ("posix", "nt"), reason="requires platform locks")
def test_packaging_finish_does_not_unlink_unrecognized_pointer(initialized_db):
    row = dict(id="test-packaging", status="running")
    folder = observation._attempt_dir(row["id"], initialized_db)
    pointer = folder / "current"
    with closing(sqlite3.connect(initialized_db)) as conn:
        finish = observation.begin_packaging(row, initialized_db, conn)
    assert finish is not None
    leaf = folder / json.loads(pointer.read_bytes())["nonce"]
    try:
        pointer.write_bytes(b"not a packaging pointer")
    finally:
        finish()
    assert pointer.read_bytes() == b"not a packaging pointer"
    assert not leaf.exists()


def test_pr_observations_preserve_audit_and_reject_stale_polls(
    initialized_db, api_client
):
    task_id = "approved-pr"
    now = int(time.time())
    api = "/api/plugins/zerofactory"

    def audit_view():
        task_response = api_client.get(f"{api}/tasks/{task_id}")
        stats_response = api_client.get(
            f"{api}/activities", params={"actor": "dispatcher"}
        )
        task_response.raise_for_status()
        stats_response.raise_for_status()
        feed = task_response.json()["task"]["activity"]
        stats = stats_response.json()
        dispatcher = next(
            agent for agent in stats["agents"] if agent["id"] == "dispatcher"
        )
        return (
            feed,
            stats["activities"],
            dispatcher["last_activity"],
            dispatcher["actions_today"],
        )

    with closing(sqlite3.connect(initialized_db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            conn.execute(
                "INSERT INTO boards (slug, created_at, updated_at) VALUES ('test', ?, ?)",
                (now - 51, now - 51),
            )
            conn.execute(
                "INSERT INTO tasks (id, board_slug, title, status, assignee, metadata, created_at, updated_at) "
                "VALUES (?, 'test', 'Approved PR', 'running', 'zf-builder', "
                "'{\"awaiting_pr\":true}', ?, ?)",
                (task_id, now - 51, now - 51),
            )
            retry_row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            retry_meta = {"awaiting_pr": True, "packaging_retries": 1}
            conn.execute(
                "UPDATE tasks SET metadata = ?, updated_at = ? WHERE id = ?",
                (json.dumps(retry_meta), now - 50, task_id),
            )
            observation.record_packaging_retry(
                conn.cursor(), retry_row, retry_meta, now - 50
            )
            conn.execute(
                "UPDATE tasks SET status = 'blocked', assignee = 'human', pr_url = ?, "
                'metadata = \'{"blocked_reason_type":"approved"}\', updated_at = ? WHERE id = ?',
                ("https://github.com/example/repo/pull/1", now - 49, task_id),
            )
            conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES (?, 'dispatcher', 'approved', 'Approval parked', ?)",
                (task_id, now - 49),
            )
            conn.executemany(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES (?, 'user', 'comment', ?, ?)",
                [(task_id, f"Added comment #{i}", now - 49 + i) for i in range(1, 49)],
            )

        original = audit_view()
        feed, _, last_action, actions_today = original
        assert len(feed) == 50
        assert feed[-1]["action"] == "pipeline_packaging_retry"
        assert feed[-2] == last_action
        assert last_action["action"] == "approved"
        assert actions_today == 2
        watermark = feed[0]["id"]
        parked = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

        def begin_poll():
            fence = observation.begin_pr_observation(parked, initialized_db)
            assert fence is not None
            return fence

        def publish(fence, fact):
            observation.publish_pr_observation(task_id, initialized_db, fence, fact)

        def evidence():
            result = conn.execute(
                "SELECT revision, audit_watermark, details "
                "FROM task_pr_observations WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            return (
                result["revision"],
                result["audit_watermark"],
                json.loads(result["details"]),
            )

        manual = {
            "result": "manual",
            "reason": "clean",
            "pr": ["example", "repo", 1],
            "node": "PR_example",
            "head": "a" * 40,
        }

        # Even the first unknown publication supersedes a concurrent known probe.
        stale_revision = begin_poll()
        publish(begin_poll(), {"result": "unknown"})
        first_unknown = evidence()
        assert first_unknown[:2] == (1, watermark)
        assert first_unknown[2]["result"] == "unknown"
        publish(stale_revision, manual)
        assert evidence() == first_unknown

        for _ in range(55):
            publish(begin_poll(), manual)
        revision, after, details = evidence()
        assert (revision, after) == (56, watermark)
        assert {key: details[key] for key in manual} == manual

        changed = dict(manual, result="blocked", reason="github_hold", head="b" * 40)
        publish(begin_poll(), changed)
        revision, after, details = evidence()
        assert (revision, after) == (57, watermark)
        assert {key: details[key] for key in changed} == changed

        stale_revision = begin_poll()
        publish(begin_poll(), {"result": "unknown"})
        unknown = evidence()
        assert unknown[:2] == (58, watermark)
        assert unknown[2]["result"] == "unknown"
        publish(stale_revision, changed)
        assert evidence() == unknown
        assert audit_view() == original
        assert [
            dict(event)
            for event in conn.execute(
                "SELECT * FROM task_activity WHERE task_id = ? ORDER BY id DESC",
                (task_id,),
            )
        ] == feed

        stale_audit = begin_poll()
        with conn:
            new_audit = conn.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                "VALUES (?, 'user', 'comment', 'Added comment #49', ?)",
                (task_id, now),
            ).lastrowid
        publish(stale_audit, manual)
        assert evidence() == unknown

        publish(begin_poll(), manual)
        revision, after, details = evidence()
        assert (revision, after) == (59, new_audit)
        assert {key: details[key] for key in manual} == manual
