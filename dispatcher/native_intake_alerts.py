"""Evaluate native intake observations without performing I/O or taking action."""

from __future__ import annotations

import math

_HEALTH = {"timer", "consumer", "dispatcher", "status"}
_TIMEOUTS = {
    "queued": "request remained queued past the observation grace period",
    "attempted": "attempt remained without enrollment past the observation grace period",
    "enrolled": "enrollment remained queued past the observation grace period",
    "starting": "enrollment remained starting past the observation grace period",
}
_REQUEST_BINDING = ("profile", "base_sha")
_BASE_BINDING = ("target_branch", "base_sha")
_IDLE_REQUESTS = {"running", "packaged", "cancelled", "retired", "rejected"}
_BASE_STATUSES = {"current", "unchecked", "stale", "unknown"}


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


def validate_state(state):
    """Reject a malformed persisted checkpoint rather than silently resetting it."""
    if not (
        isinstance(state, dict)
        and state.keys() == {"health", "requests", "profiles"}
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
    requests = {}
    for subject, kind, row in _rows(
        report,
        "requests",
        "task_id",
        "status",
        {*_TIMEOUTS, "held", *_IDLE_REQUESTS},
        _REQUEST_BINDING,
        unbound="rejected",
    ):
        if kind in _IDLE_REQUESTS:
            continue
        entry = {"kind": kind, **{key: row[key] for key in _REQUEST_BINDING}}
        old = previous.get(subject)
        same = old is not None and all(old[key] == val for key, val in entry.items())
        since = old["since"] if same else now
        reason = old["reason"] if same else None
        if kind == "held":
            reason = (row.get("reason") or "").strip() or reason or "enrollment is held"
        elif reason is None and now - since >= grace_seconds:
            reason = _TIMEOUTS[kind]
        requests[subject] = dict(entry, since=since, reason=reason)
    return requests


def _observe_profiles(previous, report):
    profiles = {}
    for subject, kind, row in _rows(
        report,
        "profiles",
        "profile",
        "base_status",
        _BASE_STATUSES,
        _BASE_BINDING,
        unbound="unknown",
    ):
        if kind == "current":
            continue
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
        if alarms:
            profiles[subject] = dict(entry, alarms=alarms)
    return profiles


def _alarms(state):
    alarms = {
        (kind, kind): ((), reason) for kind, reason in state.get("health", {}).items()
    }
    for subject, entry in state.get("requests", {}).items():
        if entry["reason"] is not None:
            alarms[entry["kind"], subject] = (
                tuple(entry[key] for key in _REQUEST_BINDING),
                entry["reason"],
            )
    for subject, entry in state.get("profiles", {}).items():
        binding = tuple(entry[key] for key in _BASE_BINDING)
        for kind, reason in entry["alarms"].items():
            if reason is not None:
                alarms[kind, subject] = (binding, reason)
    return alarms


def evaluate(previous, report, health, now, grace_seconds):
    """Return a JSON-compatible checkpoint and lifecycle events for one observation.

    An empty previous dict starts a new watch. A missing report is not a healthy
    empty report: request and profile observations remain unchanged when the
    status probe fails. Grace measures time since first observing this phase
    and binding, not the age of a task or the time since a monitor invocation.
    """
    if previous != {}:
        validate_state(previous)
    if not (_health_valid(health) and _timestamp(now) and _timestamp(grace_seconds)):
        raise ValueError("invalid native intake observation")
    requests = previous.get("requests", {})
    profiles = previous.get("profiles", {})
    if report is not None:
        requests = _observe_requests(requests, report, now, grace_seconds)
        profiles = _observe_profiles(profiles, report)
    state = {"health": dict(health), "requests": requests, "profiles": profiles}
    before, after = _alarms(previous), _alarms(state)
    events = []
    for (kind, subject), (binding, _) in sorted(before.items()):
        active = after.get((kind, subject))
        if active is None or binding != active[0]:
            events.append(
                {
                    "event": "resolved",
                    "kind": kind,
                    "subject": subject,
                    "reason": "condition cleared"
                    if active is None
                    else "observation binding changed",
                }
            )
    for (kind, subject), (binding, reason) in sorted(after.items()):
        active = before.get((kind, subject))
        if (
            active is None
            or binding != active[0]
            or (kind == "held" and reason != active[1])
        ):
            events.append(
                {"event": "alert", "kind": kind, "subject": subject, "reason": reason}
            )
    return state, events
