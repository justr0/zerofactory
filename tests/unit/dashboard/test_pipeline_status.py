import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import get_context

import pytest

from dispatcher import pipeline_observation as observation


def _packaging_child(row, db, channel):
    with sqlite3.connect(db) as conn:
        finish = observation.begin_packaging(row, db, conn)
        channel.send(finish is not None)
        if channel.recv() and finish is not None:
            finish()


@pytest.mark.skipif(os.name not in ("posix", "nt"), reason="requires platform locks")
@pytest.mark.parametrize("crash", [False, True])
def test_packaging_attempt_across_processes(initialized_db, crash):
    context = get_context("spawn")
    parent, child = context.Pipe()
    row = dict(id="test-packaging", status="running", metadata={"awaiting_pr": True})
    process = context.Process(
        target=_packaging_child, args=(row, initialized_db, child)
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
        if crash:
            process.terminate()
        else:
            parent.send(True)
        process.join(10)
        assert not process.is_alive()
        assert not observation.packaging_active(row, initialized_db, [], None)
    finally:
        if process.is_alive():
            process.terminate()
            process.join(10)
        parent.close()
