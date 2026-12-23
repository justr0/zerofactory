"""Evaluate native intake observations without performing I/O or taking action."""

from __future__ import annotations

import math
from os.path import isabs

from .native_intake_systemd import _BOOT

_HEALTH = {"timer", "consumer", "dispatcher", "status"}
_TIMEOUTS = {
    "queued": "request remained queued past the observation grace period",
    "attempted": "attempt remained without enrollment past the observation grace period",
    "enrolled": "enrollment remained queued past the observation grace period",
    "starting": "enrollment remained starting past the observation grace period",
}
_REQUEST_BINDING = ("profile", "base_sha")
_BASE_BINDING = ("target_branch", "base_sha")
_IDLE_REQUESTS = {"running", "packaged", "cancelled", "retired"}
_BASE_STATUSES = {"current", "unchecked", "stale", "unknown"}
_STATE_FIELDS = {"health", "requests", "profiles"}
_OPTIONAL_STATE_FIELDS = {"scope", "consumer_observation"}


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _optional_text(value):
    return value is None or _text(value)


def _timestamp(value):
    return type(value) in (int, float) and 0 <= value < math.inf


def _health_valid(health):
    return (
        isinstance(health, dict)
        and health.keys() <= _HEALTH
        and all(_text(reason) for reason in health.values())
    )


def _valid_entries(entries, binding, fields, check):
    return isinstance(entries, dict) and all(
        _text(subject)
        and isinstance(entry, dict)
        and entry.keys() == fields
        and all(_optional_text(entry[key]) for key in binding)
        and check(entry)
        for subject, entry in entries.items()
    )


def _valid_request(entry):
    return (
        isinstance(entry["kind"], str)
        and (entry["kind"] == "held" or entry["kind"] in _TIMEOUTS)
        and _optional_text(entry["reason"])
        and (entry["kind"] != "held" or entry["reason"] is not None)
        and _timestamp(entry["since"])
    )


def _valid_profile(entry):
    alarms = entry["alarms"]
    return (
        isinstance(alarms, dict)
        and bool(alarms)
        and alarms.keys() <= {"stale", "unknown"}
        and ("stale" not in alarms or _text(alarms["stale"]))
        and _optional_text(alarms.get("unknown"))
    )


def _valid_scope(scope):
    return (
        isinstance(scope, (list, tuple))
        and len(scope) == 4
        and all(_text(path) and isabs(path) for path in scope)
    )


def _valid_consumer_observation(observation):
    if not isinstance(observation, dict) or observation.keys() != {
        "boot",
        "unit",
        "completed",
        "failure",
        "exit_usec",
    }:
        return False
    boot = observation["boot"]
    return (
        isinstance(boot, str)
        and bool(_BOOT.fullmatch(boot))
        and bool(boot.strip("0-"))
        and _text(observation["unit"])
        and type(observation["completed"]) is bool
        and _optional_text(observation["failure"])
        and type(observation["exit_usec"]) is int
        and observation["exit_usec"] >= 0
        and (observation["completed"] or observation["failure"] is not None)
    )


def validate_state(state):
    """Reject a malformed persisted checkpoint rather than silently resetting it."""
    if not (
        isinstance(state, dict)
        and _STATE_FIELDS <= state.keys() <= _STATE_FIELDS | _OPTIONAL_STATE_FIELDS
        and (
            "scope" not in state
            or (isinstance(state["scope"], list) and _valid_scope(state["scope"]))
        )
        and (
            "consumer_observation" not in state
            or _valid_consumer_observation(state["consumer_observation"])
        )
        and _health_valid(state["health"])
        and _valid_entries(
            state["requests"],
            _REQUEST_BINDING,
            {"kind", "reason", "since", *_REQUEST_BINDING},
            _valid_request,
        )
        and _valid_entries(
            state["profiles"], _BASE_BINDING, {"alarms", *_BASE_BINDING}, _valid_profile
        )
    ):
        raise ValueError("invalid native intake alert state")


def _rows(report, section, subject_key, status_key, statuses, binding, *, unbound):
    if not isinstance(report, dict) or not isinstance(report.get(section), list):
        raise ValueError(f"invalid native intake status {section}")
    seen = set()
    for row in report[section]:
        if not isinstance(row, dict):
            raise ValueError(f"invalid native intake status {section} entry")
        subject, kind = row.get(subject_key), row.get(status_key)
        if not (
            _text(subject)
            and subject not in seen
            and isinstance(kind, str)
            and kind in statuses
            and all(key in row and _optional_text(row[key]) for key in binding)
            and (kind == unbound or all(row[key] is not None for key in binding))
            and (row.get("reason") is None or isinstance(row["reason"], str))
        ):
            raise ValueError(f"invalid native intake status {section} entry")
        seen.add(subject)
        yield subject, kind, row


def _observe_requests(previous, report, now, grace_seconds):
    requests, matched = {}, set()
    for subject, kind, row in _rows(
        report,
        "requests",
        "task_id",
        "status",
        {*_TIMEOUTS, "held", "rejected", *_IDLE_REQUESTS},
        _REQUEST_BINDING,
        unbound="rejected",
    ):
        if kind == "rejected":
            continue  # Readable request fields do not prove a rejected binding.
        old = previous.get(subject)
        same = old is not None and all(old[key] == row[key] for key in _REQUEST_BINDING)
        if same:
            matched.add(subject)
        if kind in _IDLE_REQUESTS:
            continue
        same_phase = same and old["kind"] == kind
        since = old["since"] if same_phase else now
        reason = old["reason"] if same_phase else None
        if kind == "held":
            reason = (row.get("reason") or "").strip() or reason or "enrollment is held"
        elif reason is None and now - since >= grace_seconds:
            reason = _TIMEOUTS[kind]
        requests[subject] = {
            "kind": kind,
            "since": since,
            "reason": reason,
            **{key: row[key] for key in _REQUEST_BINDING},
        }
    return requests, matched


def _observe_profiles(previous, report):
    profiles, matched = {}, set()
    for subject, kind, row in _rows(
        report,
        "profiles",
        "profile",
        "base_status",
        _BASE_STATUSES,
        _BASE_BINDING,
        unbound="unknown",
    ):
        entry = {key: row[key] for key in _BASE_BINDING}
        old = previous.get(subject)
        if (
            kind == "unknown"
            and old is not None
            and "stale" in old["alarms"]
            and all(value is None for value in entry.values())
        ):
            # A profile that cannot be loaded does not establish a new binding.
            entry = {key: old[key] for key in _BASE_BINDING}
        same = old is not None and all(old[key] == val for key, val in entry.items())
        if same:
            matched.add(subject)
        if kind == "current":
            continue
        prior_alarms = old["alarms"] if same else {}
        alarms = {}
        if kind == "stale":
            alarms["stale"] = "public target head differs from saved base"
        elif "stale" in prior_alarms:
            # An unavailable check cannot establish that this base is current.
            alarms["stale"] = prior_alarms["stale"]
        if kind == "unknown":
            alarms["unknown"] = None
            if "unknown" in prior_alarms:
                alarms["unknown"] = (
                    prior_alarms["unknown"]
                    or (row.get("reason") or "").strip()
                    or "public target head is unknown"
                )
        elif kind == "unchecked" and "unknown" in prior_alarms:
            alarms["unknown"] = prior_alarms["unknown"]
        if alarms:
            profiles[subject] = dict(entry, alarms=alarms)
    return profiles, matched


def _alarms(state):
    alarms = {(kind, kind): reason for kind, reason in state.get("health", {}).items()}
    for subject, entry in state.get("requests", {}).items():
        if entry["reason"] is not None:
            alarms[entry["kind"], subject] = entry["reason"]
    for subject, entry in state.get("profiles", {}).items():
        for kind, reason in entry["alarms"].items():
            if reason is not None:
                alarms[kind, subject] = reason
    return alarms


def evaluate(
    previous,
    report,
    health,
    now,
    grace_seconds,
    *,
    scope=None,
    consumer_observation=None,
):
    """Return a JSON-compatible checkpoint and lifecycle events for one observation.

    An empty previous dict starts a new watch. A missing report is not a healthy
    empty report: request and profile observations remain unchanged when the
    status probe fails. Grace measures time since first observing this phase
    and binding, not the age of a task or the time since a monitor invocation.
    Scope identifies the DB, queue, profiles and attempts paths, in that order.
    A legacy checkpoint learns its scope from the first successful report.
    Consumer observation evidence is supplied separately from its current alarm.
    """
    if previous != {}:
        validate_state(previous)
    if not (
        _health_valid(health)
        and _timestamp(now)
        and _timestamp(grace_seconds)
        and (scope is None or _valid_scope(scope))
        and (
            consumer_observation is None
            or _valid_consumer_observation(consumer_observation)
        )
    ):
        raise ValueError("invalid native intake observation")
    requests = previous.get("requests", {})
    profiles = previous.get("profiles", {})
    saved_scope = previous.get("scope")
    if report is not None:
        if scope is not None:
            scope = list(scope)
            if saved_scope is not None and saved_scope != scope:
                requests, profiles = {}, {}
            saved_scope = scope
        requests, matched_requests = _observe_requests(
            requests, report, now, grace_seconds
        )
        profiles, matched_profiles = _observe_profiles(profiles, report)

    def still_watched(kind, subject):
        if kind in _HEALTH or report is None:
            return True
        matches = matched_profiles if kind in {"stale", "unknown"} else matched_requests
        return subject in matches

    state = {"health": dict(health), "requests": requests, "profiles": profiles}
    if saved_scope is not None:
        state["scope"] = saved_scope
    if consumer_observation is not None:
        state["consumer_observation"] = consumer_observation
    before, after = _alarms(previous), _alarms(state)
    events = []
    for (kind, subject), reason in sorted(before.items()):
        watched = still_watched(kind, subject)
        if not watched or (kind, subject) not in after:
            events.append(
                {
                    "event": "resolved" if watched else "unwatched",
                    "kind": kind,
                    "subject": subject,
                    "reason": (
                        "condition cleared"
                        if watched
                        else "no longer watched; previous condition not confirmed clear: "
                        f"{reason}"
                    ),
                }
            )
    for (kind, subject), reason in sorted(after.items()):
        active = before.get((kind, subject))
        if (
            active is None
            or not still_watched(kind, subject)
            or (kind == "held" and reason != active)
        ):
            events.append(
                {"event": "alert", "kind": kind, "subject": subject, "reason": reason}
            )
    return state, events
