"""Durable writer-admission ledger for a trusted, provider-neutral checkout broker."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4


@dataclass(frozen=True, slots=True)
class Generation:
    """The exact incarnation, generation and backend authorized for a checkout."""

    checkout_id: str
    incarnation: str
    number: int
    backend: str


@dataclass(frozen=True, slots=True)
class Seal:
    """A closed generation and its sole eligible successor backend."""

    predecessor: Generation
    successor_backend: str


class HandoffRefused(RuntimeError):
    """The requested admission or transition is not authorized."""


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
            db.execute(
                """CREATE TABLE IF NOT EXISTS checkouts (
                    checkout_id TEXT NOT NULL PRIMARY KEY,
                    incarnation TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    backend TEXT NOT NULL,
                    successor_backend TEXT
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
    def _state(
        db: sqlite3.Connection, checkout_id: str
    ) -> tuple[Generation, str | None]:
        row = db.execute(
            "SELECT checkout_id, incarnation, number, backend, successor_backend "
            "FROM checkouts WHERE checkout_id = ?",
            (checkout_id,),
        ).fetchone()
        if row is None:
            raise HandoffRefused(f"unknown checkout {checkout_id!r}")
        checkout_id, incarnation, number, backend, successor_backend = row
        return Generation(checkout_id, incarnation, number, backend), successor_backend

    @classmethod
    def _expect_generation(
        cls, db: sqlite3.Connection, generation: Generation
    ) -> str | None:
        current, successor_backend = cls._state(db, generation.checkout_id)
        if current != generation:
            raise HandoffRefused("generation is not current")
        return successor_backend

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
            return self._state(db, checkout_id)[0]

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

    def begin_writer(self, generation: Generation, writer_id: str) -> None:
        """Admit a launch once per writer ID in this generation, before starting it."""
        with self._mutate() as db:
            if self._expect_generation(db, generation) is not None:
                raise HandoffRefused("generation is sealed")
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

    def seal(self, generation: Generation, successor_backend: str) -> Seal:
        """Close admissions permanently and bind the exact successor backend."""
        with self._mutate() as db:
            existing = self._expect_generation(db, generation)
            if existing is None:
                self._verifier(successor_backend)
                db.execute(
                    "UPDATE checkouts SET successor_backend = ? WHERE checkout_id = ?",
                    (successor_backend, generation.checkout_id),
                )
            elif existing != successor_backend:
                raise HandoffRefused(
                    "generation is sealed for a different successor backend"
                )
        return Seal(generation, successor_backend)

    @classmethod
    def _expect_drained(cls, db: sqlite3.Connection, seal: Seal) -> None:
        existing = cls._expect_generation(db, seal.predecessor)
        if existing is None or existing != seal.successor_backend:
            raise HandoffRefused("no matching durable seal")
        active = db.execute(
            "SELECT 1 FROM writers WHERE checkout_id = ? AND active = 1 LIMIT 1",
            (seal.predecessor.checkout_id,),
        ).fetchone()
        if active is not None:
            raise HandoffRefused("checkout still has active writer registrations")

    def grant(self, seal: Seal) -> Generation:
        """Reserve the successor only after exact, irreversible drain proof."""
        predecessor = seal.predecessor
        with self._mutate() as db:
            self._expect_drained(db, seal)
        self._verifier(seal.successor_backend)
        if self._verifier(predecessor.backend)(seal) is not True:
            raise HandoffRefused("backend did not prove permanent drain")

        successor = Generation(
            predecessor.checkout_id,
            predecessor.incarnation,
            predecessor.number + 1,
            seal.successor_backend,
        )
        with self._mutate() as db:
            self._expect_drained(db, seal)
            db.execute(
                "DELETE FROM writers WHERE checkout_id = ?", (successor.checkout_id,)
            )
            db.execute(
                "UPDATE checkouts SET number = ?, backend = ?, successor_backend = NULL WHERE checkout_id = ?",
                (successor.number, successor.backend, successor.checkout_id),
            )
        return successor
