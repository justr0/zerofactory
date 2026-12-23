"""Durable writer-admission ledger for a trusted, provider-neutral checkout broker."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4


TERMINAL_ROLE = "terminal"


@dataclass(frozen=True, slots=True)
class Generation:
    """The exact incarnation, generation and backend authorized for a checkout."""

    checkout_id: str
    incarnation: str
    number: int
    backend: str


@dataclass(frozen=True, slots=True)
class SuccessorIntent:
    """The exact backend, role and attempt; terminal grants admit no writers."""

    backend: str
    role: str
    attempt_id: str


@dataclass(frozen=True, slots=True)
class Seal:
    """A closed generation and its only eligible successor intent."""

    predecessor: Generation
    successor: SuccessorIntent


class HandoffRefused(RuntimeError):
    """The requested admission or transition is not authorized."""


class SealConflict(HandoffRefused):
    """The current generation's pending seal did not match the requested transition."""


def _encode_intent(intent: SuccessorIntent) -> str:
    if type(intent) is not SuccessorIntent or any(
        type(value) is not str or not value
        for value in (intent.backend, intent.role, intent.attempt_id)
    ):
        raise HandoffRefused("successor intent requires a backend, role and attempt ID")
    return json.dumps(
        {
            "backend": intent.backend,
            "role": intent.role,
            "attempt_id": intent.attempt_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


class _State(NamedTuple):
    generation: Generation
    legacy_successor: str | None
    pending_intent: str | None
    granted_intent: str | None

    def require_bound(self) -> None:
        if self.generation.number == 1:
            if self.granted_intent is None:
                return
        elif self.granted_intent is not None:
            try:
                intent = SuccessorIntent(**json.loads(self.granted_intent))
            except (ValueError, TypeError) as error:
                raise HandoffRefused("invalid durable successor grant") from error
            if (
                intent.backend == self.generation.backend
                and _encode_intent(intent) == self.granted_intent
            ):
                return
        raise HandoffRefused("generation has no valid durable successor grant")


class CheckoutHandoff:
    """Use one durable database authority and one canonical ID per checkout.

    Keep the journal across restarts; do not replace it or restore an older
    copy. The trusted broker must register every writer before launch and
    retire it only after irrevocable exit or cancellation. The journal does
    not enforce or certify OS containment.

    A verifier runs outside the database transaction and must return literal
    True only after all enrolled writers for the exact sealed predecessor
    are gone and backend-originated new admissions are permanently revoked
    for that scope. An idle or empty snapshot alone does not suffice.
    Verifiers may be invoked concurrently or retried for the same seal.
    """

    def __init__(
        self, db_path: Path, drain_verifiers: Mapping[str, Callable[[Seal], bool]]
    ) -> None:
        self._db_path = db_path.absolute()
        self._drain_verifiers = dict(drain_verifiers)
        with self._mutate() as db:
            columns = {
                column[1] for column in db.execute("PRAGMA table_info(checkouts)")
            }
            if "successor_backend" in columns:
                # Even status must not fence the only executable that can
                # finish a legacy seal, live registration, or successor.
                in_flight = db.execute(
                    "SELECT 1 FROM checkouts WHERE successor_backend IS NOT NULL "
                    "OR number <> 1 UNION ALL "
                    "SELECT 1 FROM writers WHERE active = 1 LIMIT 1"
                ).fetchone()
                if in_flight is not None:
                    raise HandoffRefused(
                        "legacy handoff requires the original executable; "
                        "use fresh state for new work"
                    )
                db.execute(
                    "ALTER TABLE checkouts RENAME COLUMN successor_backend "
                    "TO legacy_successor_backend"
                )
                db.execute("ALTER TABLE checkouts ADD COLUMN pending_intent TEXT")
                db.execute("ALTER TABLE checkouts ADD COLUMN granted_intent TEXT")
            db.execute(
                """CREATE TABLE IF NOT EXISTS checkouts (
                    checkout_id TEXT NOT NULL PRIMARY KEY,
                    incarnation TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    backend TEXT NOT NULL,
                    legacy_successor_backend TEXT,
                    pending_intent TEXT,
                    granted_intent TEXT
                )"""
            )
            # Writer registrations and tombstones belong to the current
            # generation; grant removes them in the transaction that advances it.
            db.execute(
                """CREATE TABLE IF NOT EXISTS writers (
                    checkout_id TEXT NOT NULL REFERENCES checkouts(checkout_id),
                    writer_id TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
                    PRIMARY KEY (checkout_id, writer_id)
                )"""
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS active_writers ON writers(checkout_id) WHERE active = 1"
            )

    @contextmanager
    def _mutate(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._db_path, isolation_level=None)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA synchronous = EXTRA")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _verifier(self, backend: str) -> Callable[[Seal], bool]:
        verifier = self._drain_verifiers.get(backend)
        if not callable(verifier):
            raise HandoffRefused(f"no drain verifier for backend {backend!r}")
        return verifier

    @staticmethod
    def _state(db: sqlite3.Connection, checkout_id: str) -> _State:
        row = db.execute(
            "SELECT incarnation, number, backend, legacy_successor_backend, "
            "pending_intent, granted_intent FROM checkouts WHERE checkout_id = ?",
            (checkout_id,),
        ).fetchone()
        if row is None:
            raise HandoffRefused(f"unknown checkout {checkout_id!r}")
        incarnation, number, backend, legacy, pending, granted = row
        generation = Generation(checkout_id, incarnation, number, backend)
        return _State(generation, legacy, pending, granted)

    @classmethod
    def _expect_generation(
        cls, db: sqlite3.Connection, generation: Generation
    ) -> _State:
        state = cls._state(db, generation.checkout_id)
        if state.generation != generation:
            raise HandoffRefused("generation is not current")
        return state

    def provision(self, checkout_id: str, backend: str) -> Generation:
        """Create the initial generation for a checkout not already enrolled."""
        self._verifier(backend)
        generation = Generation(checkout_id, uuid4().hex, 1, backend)
        with self._mutate() as db:
            inserted = db.execute(
                "INSERT INTO checkouts (checkout_id, incarnation, number, backend) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(checkout_id) DO NOTHING",
                (
                    generation.checkout_id,
                    generation.incarnation,
                    generation.number,
                    generation.backend,
                ),
            )
            if not inserted.rowcount:
                raise HandoffRefused(f"checkout {checkout_id!r} is already enrolled")
        return generation

    def current(self, checkout_id: str) -> Generation:
        """Read the current generation, including a sealed one; this admits no writer."""
        with closing(sqlite3.connect(self._db_path)) as db:
            return self._state(db, checkout_id).generation

    def writer_registered(self, generation: Generation, writer_id: str) -> bool:
        """Check for an admission or tombstone in the exact current generation."""
        with self._mutate() as db:
            self._expect_generation(db, generation)
            return (
                db.execute(
                    "SELECT 1 FROM writers WHERE checkout_id = ? AND writer_id = ?",
                    (generation.checkout_id, writer_id),
                ).fetchone()
                is not None
            )

    def begin_writer(
        self,
        generation: Generation,
        writer_id: str,
        *,
        intent: SuccessorIntent | None = None,
    ) -> None:
        """Admit a launch once per writer ID; only provisioned writers omit intent."""
        encoded = _encode_intent(intent) if intent is not None else None
        with self._mutate() as db:
            state = self._expect_generation(db, generation)
            if state.legacy_successor is not None or state.pending_intent is not None:
                raise HandoffRefused("generation is sealed")
            if intent is None:
                authorized = generation.number == 1 and state.granted_intent is None
            else:
                authorized = (
                    generation.number > 1
                    and intent.role != TERMINAL_ROLE
                    and intent.backend == generation.backend
                    and state.granted_intent == encoded
                )
            if not authorized:
                raise HandoffRefused("writer lacks the exact successor grant")
            inserted = db.execute(
                "INSERT INTO writers (checkout_id, writer_id) "
                "VALUES (?, ?) ON CONFLICT(checkout_id, writer_id) DO NOTHING",
                (generation.checkout_id, writer_id),
            )
            if not inserted.rowcount:
                raise HandoffRefused(
                    f"writer ID {writer_id!r} has already been used for this generation"
                )

    def finish_writer(self, generation: Generation, writer_id: str) -> None:
        """Retire a writer after irrevocable exit or cancellation, even after sealing."""
        with self._mutate() as db:
            self._expect_generation(db, generation)
            retired = db.execute(
                "UPDATE writers SET active = 0 WHERE checkout_id = ? AND writer_id = ?",
                (generation.checkout_id, writer_id),
            )
            if not retired.rowcount:
                raise HandoffRefused(
                    f"writer ID {writer_id!r} was not registered for this generation"
                )

    def seal(
        self,
        generation: Generation,
        successor: SuccessorIntent,
        *,
        supersede: SuccessorIntent | None = None,
    ) -> Seal:
        """Close admissions or downgrade an exact pending seal to terminal."""
        encoded = _encode_intent(successor)
        replace_intent = None
        if supersede is not None:
            replace_intent = _encode_intent(supersede)
            if (
                successor.role != TERMINAL_ROLE
                or supersede.role == TERMINAL_ROLE
                or (supersede.backend, supersede.attempt_id)
                != (successor.backend, successor.attempt_id)
            ):
                raise HandoffRefused(
                    "only a matching pending intent can become terminal"
                )
        with self._mutate() as db:
            state = self._expect_generation(db, generation)
            if state.legacy_successor is not None:
                raise HandoffRefused(
                    "generation has a legacy seal without exact intent"
                )
            state.require_bound()
            if state.pending_intent != encoded:
                if state.pending_intent != replace_intent:
                    raise SealConflict(
                        "pending seal does not match the requested successor intent"
                    )
                self._verifier(successor.backend)
                db.execute(
                    "UPDATE checkouts SET pending_intent = ? WHERE checkout_id = ?",
                    (encoded, generation.checkout_id),
                )
        return Seal(generation, successor)

    @classmethod
    def _expect_drained(
        cls, db: sqlite3.Connection, predecessor: Generation, encoded: str
    ) -> None:
        state = cls._expect_generation(db, predecessor)
        if state.legacy_successor is not None or state.pending_intent != encoded:
            raise HandoffRefused("no matching durable seal")
        state.require_bound()
        active = db.execute(
            "SELECT 1 FROM writers WHERE checkout_id = ? AND active = 1 LIMIT 1",
            (predecessor.checkout_id,),
        ).fetchone()
        if active is not None:
            raise HandoffRefused("checkout still has active writer registrations")

    def grant(self, seal: Seal) -> Generation:
        """Reserve the successor only after exact, irreversible drain proof."""
        predecessor = seal.predecessor
        encoded = _encode_intent(seal.successor)
        backend = seal.successor.backend
        with self._mutate() as db:
            self._expect_drained(db, predecessor, encoded)
        self._verifier(backend)
        if self._verifier(predecessor.backend)(seal) is not True:
            raise HandoffRefused("backend did not prove permanent drain")

        successor = Generation(
            predecessor.checkout_id,
            predecessor.incarnation,
            predecessor.number + 1,
            backend,
        )
        with self._mutate() as db:
            self._expect_drained(db, predecessor, encoded)
            db.execute(
                "DELETE FROM writers WHERE checkout_id = ?", (successor.checkout_id,)
            )
            db.execute(
                "UPDATE checkouts SET number = ?, backend = ?, "
                "pending_intent = NULL, granted_intent = ? WHERE checkout_id = ?",
                (successor.number, successor.backend, encoded, successor.checkout_id),
            )
        return successor
