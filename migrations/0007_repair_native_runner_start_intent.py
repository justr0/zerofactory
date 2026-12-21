"""Finish the frozen 0006 migration on databases that recorded its earlier draft."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import Path

from .runner import _execute_sql_file, _sql_statements

_BASE_SQL = (
    "0001_initial_schema.sql",
    "0002_task_pr_observations.sql",
    "0003_native_jobs.sql",
    "0004_native_retired_jobs.sql",
    "0005_native_publications.sql",
)
_FROZEN_0006 = "0006_native_runner_start_intent.sql"
_ARCHIVE_TRIGGER = ("CREATE", "TRIGGER", "native_retired_jobs_exact_start_intent")
_PRODUCTION_DDL = (
    ("ALTER", "TABLE", "native_jobs", "ADD", "COLUMN", "runner_start_deadline_ns"),
    ("ALTER", "TABLE", "native_jobs", "ADD", "COLUMN", "runner_start_lock"),
    ("CREATE", "TRIGGER", "native_jobs_runner_start_intent_insert"),
    ("CREATE", "TRIGGER", "native_jobs_runner_start_intent_immutable"),
)
_HISTORICAL_DDL = (
    (
        "ALTER",
        "TABLE",
        "native_retired_jobs",
        "ADD",
        "COLUMN",
        "runner_start_deadline_ns",
    ),
    ("ALTER", "TABLE", "native_retired_jobs", "ADD", "COLUMN", "runner_start_lock"),
    _ARCHIVE_TRIGGER,
)
_ADMISSION_PREDICATE = (
    "AND job.runner_admission_version IS NEW.runner_admission_version"
)

# Compare tokens, not compacted strings: token boundaries, quoted identifiers,
# and all literal contents must survive removal of presentation whitespace/comments.
_SQL_TOKEN = re.compile(
    r"""
    (?P<trivia>[\t\n\f\r ]+|--[^\n]*|/\*.*?(?:\*/|\Z))
    | [xX]?'(?:[^']|'')*' | "(?:[^"]|"")*" | `(?:[^`]|``)*` | \[[^\]]*\]
    | [a-zA-Z_\x80-\U0010ffff][a-zA-Z_0-9$\x80-\U0010ffff]*
    | 0[xX][0-9a-fA-F_]+
    | (?:[0-9][0-9_]*(?:\.[0-9_]*)?|\.[0-9][0-9_]*)(?:[eE][+-]?[0-9][0-9_]*)?
    | ->> | -> | \|\| | << | >> | <= | >= | == | != | <>
    | .
    """,
    re.VERBOSE | re.DOTALL,
)

_Object = tuple[str, str]
_Tokens = tuple[str, ...] | None
_Schema = dict[_Object, tuple[str, str | None]]
_Fingerprint = dict[_Object, tuple[str, _Tokens]]


def _tokens(sql: str | None) -> _Tokens:
    if sql is None:
        return None  # SQLite-generated indexes have no stored CREATE statement.
    return tuple(
        match[0] for match in _SQL_TOKEN.finditer(sql) if match.lastgroup is None
    )


def _native_schema(conn: sqlite3.Connection) -> _Schema:
    return {
        (kind, name): (owner, sql)
        for kind, name, owner, sql in conn.execute(
            """
            SELECT type, name, tbl_name, sql FROM main.sqlite_schema
            WHERE lower(name) GLOB 'native_*' OR lower(tbl_name) GLOB 'native_*'
            """
        )
    }


def _fingerprint(schema: _Schema) -> _Fingerprint:
    return {key: (owner, _tokens(sql)) for key, (owner, sql) in schema.items()}


def _differences(actual: _Fingerprint, expected: _Fingerprint) -> str:
    return ", ".join(
        f"{kind} {name}"
        for kind, name in sorted(actual.keys() | expected.keys())
        if actual.get((kind, name)) != expected.get((kind, name))
    )


def _reference_fingerprints(
    frozen_sql: Path,
) -> tuple[_Fingerprint, _Fingerprint, _Fingerprint]:
    """Build the complete schema and the two known drafts from the frozen SQL."""
    with closing(sqlite3.connect(":memory:")) as reference:
        for filename in _BASE_SQL:
            _execute_sql_file(reference, frozen_sql.with_name(filename))

        # Build the complete reference independently of the draft whitelist.
        reference.execute("SAVEPOINT complete_0006")
        _execute_sql_file(reference, frozen_sql)
        complete = _fingerprint(_native_schema(reference))
        reference.execute("ROLLBACK TO complete_0006")
        reference.execute("RELEASE complete_0006")

        openers = _PRODUCTION_DDL + _HISTORICAL_DDL
        selected = {}
        for statement in _sql_statements(frozen_sql):
            tokens = _tokens(statement)
            if tokens is not None:
                for opener in openers:
                    if tokens[: len(opener)] == opener:
                        selected[opener] = statement
                        break

        for opener in _PRODUCTION_DDL:
            reference.execute(selected[opener])
        production_draft = _fingerprint(_native_schema(reference))

        # The historical 56ca20c draft also had the retired intent columns and
        # the exact-start trigger, but did not check the admission marker.
        for opener in _HISTORICAL_DDL:
            statement = selected[opener]
            if opener == _ARCHIVE_TRIGGER:
                statement = statement.replace(_ADMISSION_PREDICATE, "", 1)
            reference.execute(statement)
        historical_draft = _fingerprint(_native_schema(reference))

    return complete, production_draft, historical_draft


def up(conn: sqlite3.Connection) -> None:
    frozen_sql = Path(__file__).resolve().with_name(_FROZEN_0006)
    expected, production_draft, historical_draft = _reference_fingerprints(frozen_sql)

    # run_migrations() owns commit and rollback, including the 0007 receipt.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    actual = _fingerprint(_native_schema(conn))
    if actual == expected:
        return

    historical = actual == historical_draft
    if not historical and actual != production_draft:
        raise RuntimeError(
            "unexpected native schema: not a known migration 0006 draft; "
            f"production draft differs in {_differences(actual, production_draft)}; "
            f"historical draft differs in {_differences(actual, historical_draft)}"
        )
    if (
        conn.execute(
            "SELECT 1 FROM main.native_jobs WHERE phase IN ('starting', 'running') LIMIT 1"
        ).fetchone()
        is not None
    ):
        raise RuntimeError(
            "cannot repair native schema while native jobs are starting or running; "
            "quiesce and reconcile under the original code first"
        )

    if historical:
        conn.execute("DROP TRIGGER main.native_retired_jobs_exact_start_intent")

    _execute_sql_file(conn, frozen_sql)
    repaired = _fingerprint(_native_schema(conn))
    if repaired != expected:
        raise RuntimeError(
            f"unexpected native schema: {_differences(repaired, expected)}"
        )
