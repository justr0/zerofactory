import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Event

import pytest

from checkout_handoff import (
    CheckoutHandoff,
    Generation,
    HandoffRefused,
    Seal,
    SuccessorIntent,
)


SOURCE = "local-process"
TARGET = "remote-runner"
ALTERNATE = "container-runner"
CHECKOUT = "checkout-a"
TARGET_INTENT = SuccessorIntent(TARGET, "builder", "attempt-1")
ALTERNATE_INTENT = SuccessorIntent(ALTERNATE, "reviewer", "attempt-2")


def _drained(_seal):
    # A broker-supplied test outcome, not a check of actual containment.
    return True


def test_in_flight_writer_blocks_grant_until_retired(tmp_path):
    verified = []

    def verify(seal):
        verified.append(seal)
        return True

    path = tmp_path / "authority.db"
    verifiers = {SOURCE: verify, TARGET: _drained}
    authority = CheckoutHandoff(path, verifiers)
    predecessor = authority.provision(CHECKOUT, SOURCE)
    assert not authority.writer_registered(predecessor, "writer-1")
    authority.begin_writer(predecessor, "writer-1")
    with pytest.raises(HandoffRefused):
        authority.begin_writer(predecessor, "writer-1")

    reopened = CheckoutHandoff(path, verifiers)
    pending = reopened.seal(predecessor, TARGET_INTENT)
    assert reopened.writer_registered(predecessor, "writer-1")
    assert not reopened.writer_registered(predecessor, "never-admitted")
    with pytest.raises(HandoffRefused):
        reopened.grant(pending)
    assert not verified

    authority.finish_writer(predecessor, "writer-1")
    reopened.finish_writer(predecessor, "writer-1")
    assert reopened.writer_registered(predecessor, "writer-1")
    wrong_incarnation = replace(predecessor, incarnation="wrong-incarnation")
    with pytest.raises(HandoffRefused):
        reopened.writer_registered(wrong_incarnation, "writer-1")

    successor = reopened.grant(pending)
    assert successor.backend == TARGET
    assert verified == [pending]
    assert not reopened.writer_registered(successor, "writer-1")
    reopened.begin_writer(successor, "writer-1", intent=TARGET_INTENT)
    with pytest.raises(HandoffRefused):
        reopened.writer_registered(predecessor, "writer-1")


def test_retired_writer_id_cannot_be_readmitted_in_same_generation(tmp_path):
    authority = CheckoutHandoff(tmp_path / "authority.db", {SOURCE: _drained})
    generation = authority.provision(CHECKOUT, SOURCE)
    authority.begin_writer(generation, "writer-1")
    authority.finish_writer(generation, "writer-1")

    with pytest.raises(HandoffRefused):
        authority.begin_writer(generation, "writer-1")
    authority.begin_writer(generation, "writer-2")


@pytest.mark.parametrize(
    "proof", [False, 1, None], ids=["false", "truthy", "unavailable"]
)
def test_grant_requires_literal_true_from_predecessor_verifier(tmp_path, proof):
    checked = []

    def verify(seal):
        checked.append(seal)
        return proof

    path = tmp_path / "authority.db"
    authority = CheckoutHandoff(path, {SOURCE: _drained, TARGET: _drained})
    predecessor = authority.provision(CHECKOUT, SOURCE)
    pending = authority.seal(predecessor, TARGET_INTENT)

    verifiers = {TARGET: _drained}
    if proof is not None:
        verifiers[SOURCE] = verify
    reopened = CheckoutHandoff(path, verifiers)
    with pytest.raises(HandoffRefused):
        reopened.grant(pending)
    assert reopened.current(CHECKOUT) == predecessor
    assert checked == ([] if proof is None else [pending])
    with pytest.raises(HandoffRefused):
        reopened.begin_writer(predecessor, "after-denial")

    assert authority.grant(pending).backend == TARGET


def test_only_original_seal_can_grant_its_checkout_to_the_new_intent(tmp_path):
    path = tmp_path / "authority.db"
    verifiers = {backend: _drained for backend in (SOURCE, TARGET, ALTERNATE)}
    authority = CheckoutHandoff(path, verifiers)
    predecessor = authority.provision(CHECKOUT, SOURCE)
    assert predecessor.number == 1
    other = authority.provision("checkout-b", SOURCE)
    pending = authority.seal(predecessor, TARGET_INTENT)
    other_pending = authority.seal(other, TARGET_INTENT)

    reopened = CheckoutHandoff(path, verifiers)
    assert reopened.current(CHECKOUT) == predecessor
    assert reopened.seal(predecessor, TARGET_INTENT) == pending
    with pytest.raises(HandoffRefused):
        reopened.provision(CHECKOUT, ALTERNATE)
    with pytest.raises(HandoffRefused):
        reopened.seal(predecessor, ALTERNATE_INTENT)
    with pytest.raises(HandoffRefused):
        reopened.grant(replace(pending, successor=ALTERNATE_INTENT))
    wrong_checkout = replace(predecessor, checkout_id=other.checkout_id)
    with pytest.raises(HandoffRefused):
        reopened.grant(replace(pending, predecessor=wrong_checkout))
    wrong_incarnation = replace(predecessor, incarnation=other.incarnation)
    with pytest.raises(HandoffRefused):
        reopened.grant(replace(pending, predecessor=wrong_incarnation))

    successor = reopened.grant(pending)
    assert successor == replace(predecessor, number=2, backend=TARGET)
    assert authority.current(CHECKOUT) == successor
    assert authority.current(other.checkout_id) == other
    assert authority.seal(other, TARGET_INTENT) == other_pending
    with pytest.raises(HandoffRefused):
        authority.grant(pending)
    with pytest.raises(HandoffRefused):
        authority.seal(predecessor, TARGET_INTENT)
    with pytest.raises(HandoffRefused):
        authority.begin_writer(predecessor, "stale-writer")

    authority.begin_writer(successor, "writer-1", intent=TARGET_INTENT)
    with pytest.raises(HandoffRefused):
        authority.finish_writer(predecessor, "writer-1")
    newer_pending = authority.seal(successor, ALTERNATE_INTENT)
    with pytest.raises(HandoffRefused):
        authority.grant(newer_pending)
    authority.finish_writer(successor, "writer-1")
    assert authority.grant(newer_pending) == replace(
        successor, number=3, backend=ALTERNATE
    )


@pytest.mark.parametrize(
    "different_intent",
    [
        pytest.param(replace(TARGET_INTENT, role="reviewer"), id="different-role"),
        pytest.param(
            replace(TARGET_INTENT, attempt_id="attempt-2"), id="different-attempt"
        ),
    ],
)
def test_same_backend_does_not_authorize_a_different_successor(
    tmp_path, different_intent
):
    verified = []

    def verify(seal):
        verified.append(seal)
        return True

    path = tmp_path / "authority.db"
    verifiers = {SOURCE: verify, TARGET: _drained}
    authority = CheckoutHandoff(path, verifiers)
    predecessor = authority.provision(CHECKOUT, SOURCE)
    pending = authority.seal(predecessor, TARGET_INTENT)

    reopened = CheckoutHandoff(path, verifiers)
    with pytest.raises(HandoffRefused):
        reopened.seal(predecessor, different_intent)
    with pytest.raises(HandoffRefused):
        reopened.grant(Seal(predecessor, different_intent))
    assert not verified
    assert reopened.seal(predecessor, TARGET_INTENT) == pending

    successor = reopened.grant(pending)
    assert verified == [pending]
    reopened = CheckoutHandoff(path, verifiers)
    assert reopened.current(CHECKOUT) == successor
    with pytest.raises(HandoffRefused):
        reopened.begin_writer(successor, "writer")
    with pytest.raises(HandoffRefused):
        reopened.begin_writer(successor, "writer", intent=different_intent)
    assert not reopened.writer_registered(successor, "writer")
    reopened.begin_writer(successor, "writer", intent=TARGET_INTENT)
    assert reopened.writer_registered(successor, "writer")


def test_prior_intent_does_not_admit_a_later_generation_on_the_same_backend(tmp_path):
    path = tmp_path / "authority.db"
    verifiers = {SOURCE: _drained, TARGET: _drained}
    authority = CheckoutHandoff(path, verifiers)
    predecessor = authority.provision(CHECKOUT, SOURCE)
    first_grant = authority.grant(authority.seal(predecessor, TARGET_INTENT))

    next_intent = replace(TARGET_INTENT, attempt_id="attempt-2")
    next_grant = authority.grant(authority.seal(first_grant, next_intent))
    reopened = CheckoutHandoff(path, verifiers)
    with pytest.raises(HandoffRefused):
        reopened.begin_writer(next_grant, "writer", intent=TARGET_INTENT)
    reopened.begin_writer(next_grant, "writer", intent=next_intent)
    assert reopened.writer_registered(next_grant, "writer")


def test_durable_seal_denies_late_admissions_even_during_grant_verification(tmp_path):
    ready = Event()
    release_verifier = Event()

    def verify(_seal):
        ready.set()
        release_verifier.wait()
        return True

    path = tmp_path / "authority.db"
    authority = CheckoutHandoff(path, {SOURCE: verify, TARGET: _drained})
    predecessor = authority.provision(CHECKOUT, SOURCE)
    pending = authority.seal(predecessor, TARGET_INTENT)
    reopened = CheckoutHandoff(path, {SOURCE: _drained, TARGET: _drained})
    with pytest.raises(HandoffRefused):
        reopened.begin_writer(predecessor, "before-verifier")

    with ThreadPoolExecutor(max_workers=1) as executor:
        paused_grant = executor.submit(authority.grant, pending)
        # Unblock the test if grant exits without reaching the verifier.
        paused_grant.add_done_callback(lambda _future: ready.set())
        try:
            assert ready.wait(timeout=5)
            assert not paused_grant.done()
            with pytest.raises(HandoffRefused):
                reopened.begin_writer(predecessor, "during-verifier")
            successor = reopened.grant(pending)
            reopened.begin_writer(successor, "successor-writer", intent=TARGET_INTENT)
        finally:
            release_verifier.set()
        with pytest.raises(HandoffRefused):
            paused_grant.result()

    assert reopened.current(CHECKOUT) == successor
    with pytest.raises(HandoffRefused):
        reopened.grant(pending)
    assert reopened.writer_registered(successor, "successor-writer")


def test_terminal_supersession_invalidates_a_grant_during_verification(tmp_path):
    path = tmp_path / "authority.db"
    verifiers = {backend: _drained for backend in (SOURCE, TARGET, ALTERNATE)}
    authority = CheckoutHandoff(path, verifiers)
    predecessor = authority.provision(CHECKOUT, SOURCE)
    terminal = replace(TARGET_INTENT, role="terminal")
    with pytest.raises(HandoffRefused):
        authority.seal(predecessor, terminal, supersede=TARGET_INTENT)
    pending = authority.seal(predecessor, TARGET_INTENT)
    terminal_seal = Seal(predecessor, terminal)
    different_role = replace(TARGET_INTENT, role="reviewer")

    for successor, claimed_pending in (
        (terminal, None),
        (terminal, different_role),
        (replace(terminal, backend=ALTERNATE), TARGET_INTENT),
        (replace(terminal, attempt_id="attempt-2"), TARGET_INTENT),
        (different_role, TARGET_INTENT),
    ):
        with pytest.raises(HandoffRefused):
            authority.seal(predecessor, successor, supersede=claimed_pending)
    assert authority.seal(predecessor, TARGET_INTENT) == pending

    def verify(seal):
        assert seal == pending
        replacement = authority.seal(predecessor, terminal, supersede=TARGET_INTENT)
        assert replacement == terminal_seal
        return True

    racing_grant = CheckoutHandoff(path, {**verifiers, SOURCE: verify})
    with pytest.raises(HandoffRefused):
        racing_grant.grant(pending)

    reopened = CheckoutHandoff(path, verifiers)
    assert reopened.current(CHECKOUT) == predecessor
    assert reopened.seal(predecessor, terminal) == terminal_seal
    retry = reopened.seal(predecessor, terminal, supersede=TARGET_INTENT)
    assert retry == terminal_seal
    with pytest.raises(HandoffRefused):
        reopened.seal(predecessor, TARGET_INTENT, supersede=terminal)
    with pytest.raises(HandoffRefused):
        reopened.grant(pending)

    successor = reopened.grant(terminal_seal)
    assert successor == replace(predecessor, number=2, backend=TARGET)
    with pytest.raises(HandoffRefused):
        reopened.begin_writer(successor, "writer", intent=terminal)
    assert not reopened.writer_registered(successor, "writer")


@pytest.fixture
def legacy_ledger(tmp_path):
    path = tmp_path / "authority.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS checkouts (
                checkout_id TEXT NOT NULL PRIMARY KEY,
                incarnation TEXT NOT NULL,
                number INTEGER NOT NULL,
                backend TEXT NOT NULL,
                successor_backend TEXT
            );
            CREATE TABLE IF NOT EXISTS writers (
                checkout_id TEXT NOT NULL REFERENCES checkouts(checkout_id),
                writer_id TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
                PRIMARY KEY (checkout_id, writer_id)
            );
            CREATE INDEX IF NOT EXISTS active_writers
                ON writers(checkout_id) WHERE active = 1;
            """
        )
        db.execute(
            "INSERT INTO checkouts VALUES (?, ?, ?, ?, ?)",
            ("open", "open-incarnation", 1, SOURCE, None),
        )
        db.execute("INSERT INTO writers VALUES ('open', 'retired-writer', 0)")
    return path


def _legacy_state(db, checkout_id):
    # Used by the old executable both for status and to authorize writes.
    return db.execute(
        "SELECT checkout_id, incarnation, number, backend, successor_backend "
        "FROM checkouts WHERE checkout_id = ?",
        (checkout_id,),
    ).fetchone()


def _legacy_evidence(db):
    return (
        db.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall(),
        db.execute("SELECT * FROM checkouts ORDER BY checkout_id").fetchall(),
        db.execute("SELECT * FROM writers ORDER BY checkout_id, writer_id").fetchall(),
    )


@pytest.mark.parametrize(
    "number, backend, successor_backend, active",
    [
        pytest.param(1, SOURCE, TARGET, 0, id="sealed"),
        pytest.param(1, SOURCE, None, 1, id="active-writer"),
        pytest.param(2, TARGET, None, 0, id="already-granted"),
    ],
)
def test_migration_refusal_preserves_legacy_schema_and_evidence(
    legacy_ledger, number, backend, successor_backend, active
):
    blocked = ("blocked", "blocked-incarnation", number, backend, successor_backend)
    with closing(sqlite3.connect(legacy_ledger)) as db:
        with db:
            db.execute("INSERT INTO checkouts VALUES (?, ?, ?, ?, ?)", blocked)
            db.execute("INSERT INTO writers VALUES ('blocked', 'writer', ?)", (active,))
        original = _legacy_evidence(db)

    verifiers = {SOURCE: _drained, TARGET: _drained}
    with pytest.raises(HandoffRefused):
        CheckoutHandoff(legacy_ledger, verifiers)

    with closing(sqlite3.connect(legacy_ledger)) as old_reader:
        assert _legacy_state(old_reader, "blocked") == blocked
        assert _legacy_evidence(old_reader) == original


def test_old_broker_can_retire_writer_after_migration_refusal(legacy_ledger):
    verifiers = {SOURCE: _drained}
    with closing(sqlite3.connect(legacy_ledger)) as old_broker, old_broker:
        old_broker.execute("INSERT INTO writers VALUES ('open', 'active-writer', 1)")

    with pytest.raises(HandoffRefused):
        CheckoutHandoff(legacy_ledger, verifiers)

    with closing(sqlite3.connect(legacy_ledger)) as old_broker, old_broker:
        assert _legacy_state(old_broker, "open") == (
            "open",
            "open-incarnation",
            1,
            SOURCE,
            None,
        )
        updated = old_broker.execute(
            "UPDATE writers SET active = 0 WHERE checkout_id = ? AND writer_id = ?",
            ("open", "active-writer"),
        )
        assert updated.rowcount == 1

    migrated = CheckoutHandoff(legacy_ledger, verifiers)
    existing = Generation("open", "open-incarnation", 1, SOURCE)
    assert migrated.writer_registered(existing, "active-writer")
    with pytest.raises(HandoffRefused):
        migrated.begin_writer(existing, "active-writer")


def test_migration_preserves_generation_one_and_rejects_old_readers(legacy_ledger):
    authority = CheckoutHandoff(legacy_ledger, {SOURCE: _drained})
    existing = Generation("open", "open-incarnation", 1, SOURCE)
    fresh = authority.provision("fresh", SOURCE)
    assert fresh.number == 1

    assert authority.current(existing.checkout_id) == existing
    assert authority.writer_registered(existing, "retired-writer")
    with pytest.raises(HandoffRefused):
        authority.begin_writer(existing, "retired-writer")

    unexpected_intent = replace(TARGET_INTENT, backend=SOURCE)
    for generation in (existing, fresh):
        with pytest.raises(HandoffRefused):
            authority.begin_writer(generation, "new-writer", intent=unexpected_intent)
        authority.begin_writer(generation, "new-writer")
        assert authority.writer_registered(generation, "new-writer")

    with closing(sqlite3.connect(legacy_ledger)) as old_reader:
        with pytest.raises(sqlite3.OperationalError, match="successor_backend"):
            _legacy_state(old_reader, existing.checkout_id)
