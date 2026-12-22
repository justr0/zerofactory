import json

import pytest

from dispatcher.native_intake_alerts import evaluate, validate_state

_BASE = "a" * 40
_NEXT_BASE = "b" * 40
_TASK = "native-task"
_PROFILE = "native-profile"
_GRACE = 600


def _request(status, *, base=_BASE, profile=_PROFILE, reason=None):
    row = {"task_id": _TASK, "profile": profile, "base_sha": base, "status": status}
    if status in {"enrolled", "starting", "running", "held", "packaged"}:
        row["drained"] = status in {"held", "packaged"}
    if reason is not None:
        row["reason"] = reason
    return row


def _profile(status, *, base=_BASE, branch="main"):
    return {
        "profile": _PROFILE,
        "target_branch": branch,
        "base_sha": base,
        "target_sha": (
            base if status == "current" else _NEXT_BASE if status == "stale" else None
        ),
        "base_status": status,
        **(
            {"reason": "public GitHub target head unavailable"}
            if status == "unknown"
            else {}
        ),
    }


def _tick(previous, now, *, request=None, profile=None, health=None):
    report = {
        "requests": [] if request is None else [request],
        "profiles": [] if profile is None else [profile],
    }
    return evaluate(previous, report, health or {}, now, _GRACE)


def _lifecycle(events):
    return [(event["event"], event["kind"], event["subject"]) for event in events]


@pytest.mark.parametrize("phase", ["queued", "attempted"])
def test_queue_or_reservation_alerts_only_after_observed_grace(phase):
    request = _request(phase)
    state, events = _tick({}, 1_000, request=request)
    assert events == []
    state, events = _tick(state, 1_599, request=request)
    assert events == []
    _, events = _tick(state, 1_599, request=_request("enrolled"))
    assert events == []

    # The transient progression above was a separate drill. The uninterrupted
    # path survives independent invocations using the JSON checkpoint.
    state = json.loads(json.dumps(state))
    validate_state(state)
    state, events = _tick(state, 1_600, request=request)
    assert _lifecycle(events) == [("alert", phase, _TASK)]
    state, events = _tick(state, 2_500, request=request)
    assert events == []
    _, events = _tick(state, 2_600, request=_request("running"))
    assert _lifecycle(events) == [("resolved", phase, _TASK)]


def test_enrollment_and_starting_have_separate_timeouts():
    state, _ = _tick({}, 1_000, request=_request("enrolled"))
    state, events = _tick(state, 1_600, request=_request("enrolled"))
    assert _lifecycle(events) == [("alert", "enrolled", _TASK)]
    state, events = _tick(state, 1_650, request=_request("starting"))
    assert _lifecycle(events) == [("resolved", "enrolled", _TASK)]
    state, events = _tick(state, 2_249, request=_request("starting"))
    assert events == []
    state, events = _tick(state, 2_250, request=_request("starting"))
    assert _lifecycle(events) == [("alert", "starting", _TASK)]
    _, events = _tick(state, 2_251, request=_request("running"))
    assert _lifecycle(events) == [("resolved", "starting", _TASK)]


@pytest.mark.parametrize("replacement", [{"base": _NEXT_BASE}, {"profile": "other"}])
def test_replacement_request_does_not_inherit_the_same_phase_age(replacement):
    state, _ = _tick({}, 1_000, request=_request("queued"))
    state, events = _tick(state, 1_600, request=_request("queued"))
    assert _lifecycle(events) == [("alert", "queued", _TASK)]

    new_request = _request("queued", **replacement)
    state, events = _tick(state, 1_601, request=new_request)
    assert _lifecycle(events) == [("unwatched", "queued", _TASK)]
    state, events = _tick(state, 2_200, request=new_request)
    assert events == []
    _, events = _tick(state, 2_201, request=new_request)
    assert _lifecycle(events) == [("alert", "queued", _TASK)]


@pytest.mark.parametrize(
    "report_row",
    [
        None,
        _request("running", profile="other"),
        _request("packaged", base=_NEXT_BASE),
        _request("rejected"),
        _request("rejected", profile=None, base=None),
    ],
)
def test_unproven_request_binding_is_unwatched_not_resolved(report_row):
    state, _ = _tick({}, 1_000, request=_request("held", reason="operator review"))
    state, events = _tick(state, 1_001, request=report_row)
    assert _lifecycle(events) == [("unwatched", "held", _TASK)]
    assert events[0]["reason"].startswith("no longer watched")
    assert "operator review" in events[0]["reason"]
    _, events = _tick(state, 1_002, request=report_row)
    assert events == []


def test_held_is_immediate_keeps_reason_and_does_not_realert_on_repeat():
    request = _request("held", reason="operator review required")
    state, events = _tick({}, 1_000, request=request)
    assert events == [
        {
            "event": "alert",
            "kind": "held",
            "subject": _TASK,
            "reason": "operator review required",
        }
    ]
    state, events = _tick(state, 1_001, request=request)
    assert events == []
    state, events = _tick(state, 2_500, request=request)
    assert events == []
    state, events = _tick(state, 2_501, request=_request("retired"))
    assert _lifecycle(events) == [("resolved", "held", _TASK)]
    _, events = _tick(state, 2_502, request=_request("retired"))
    assert events == []


def test_held_reason_updates_once_without_resolving_the_hold():
    state, events = _tick({}, 1_000, request=_request("held"))
    assert _lifecycle(events) == [("alert", "held", _TASK)]
    assert events[0]["reason"] == "enrollment is held"
    state, events = _tick(
        state, 1_001, request=_request("held", reason="requires review")
    )
    assert _lifecycle(events) == [("alert", "held", _TASK)]
    assert events[0]["reason"] == "requires review"
    state, events = _tick(state, 1_002, request=_request("held"))
    assert events == []
    _, events = _tick(state, 1_003, request=_request("held", reason="requires review"))
    assert events == []


@pytest.mark.parametrize("binding_readable", [True, False])
def test_stale_stays_active_across_unknown_until_known_current(binding_readable):
    state, events = _tick({}, 1_000, profile=_profile("stale"))
    assert _lifecycle(events) == [("alert", "stale", _PROFILE)]
    state, events = _tick(state, 1_001, profile=_profile("stale"))
    assert events == []
    unknown = _profile("unknown")
    if not binding_readable:
        unknown.update(
            base_sha=None, target_branch=None, reason="invalid native intake profile"
        )
    state, events = _tick(state, 1_002, profile=unknown)
    assert events == []
    state, events = _tick(state, 1_003, profile=unknown)
    assert _lifecycle(events) == [("alert", "unknown", _PROFILE)]
    assert events[0]["reason"] == unknown["reason"]
    state, events = _tick(state, 1_004, profile=unknown)
    assert events == []
    _, events = _tick(state, 1_005, profile=_profile("current"))
    assert _lifecycle(events) == [
        ("resolved", "stale", _PROFILE),
        ("resolved", "unknown", _PROFILE),
    ]


@pytest.mark.parametrize(
    ("replacement", "new_events"),
    [
        (_profile("unknown", base=_NEXT_BASE), []),
        (_profile("current", branch="release"), []),
        (_profile("stale", branch="release"), [("alert", "stale", _PROFILE)]),
    ],
)
def test_replacement_profile_unwatches_old_stale_alarm(replacement, new_events):
    state, _ = _tick({}, 1_000, profile=_profile("stale"))
    _, events = _tick(state, 1_001, profile=replacement)
    assert _lifecycle(events) == [("unwatched", "stale", _PROFILE), *new_events]


def test_unchecked_profile_cannot_clear_active_unknown_alarm():
    state, _ = _tick({}, 1_000, profile=_profile("unknown"))
    state, events = _tick(state, 1_001, profile=_profile("unknown"))
    assert _lifecycle(events) == [("alert", "unknown", _PROFILE)]
    state, events = _tick(state, 1_002, profile=_profile("unchecked"))
    assert events == []
    _, events = _tick(state, 1_003, profile=_profile("current"))
    assert _lifecycle(events) == [("resolved", "unknown", _PROFILE)]


@pytest.mark.parametrize("known", ["current", "stale"])
def test_known_base_resets_the_unknown_streak(known):
    state, _ = _tick({}, 1_000, profile=_profile("unknown"))
    state, _ = _tick(state, 1_001, profile=_profile(known))
    state, events = _tick(state, 1_002, profile=_profile("unknown"))
    assert events == []
    _, events = _tick(state, 1_003, profile=_profile("unknown"))
    assert _lifecycle(events) == [("alert", "unknown", _PROFILE)]


@pytest.mark.parametrize("replacement", [{"base": _NEXT_BASE}, {"branch": "release"}])
def test_replacement_profile_does_not_inherit_unknown_count(replacement):
    state, _ = _tick({}, 1_000, profile=_profile("unknown"))
    profile = _profile("unknown", **replacement)
    state, events = _tick(state, 1_001, profile=profile)
    assert events == []
    _, events = _tick(state, 1_002, profile=profile)
    assert _lifecycle(events) == [("alert", "unknown", _PROFILE)]


def test_status_failure_retains_item_alerts_until_a_successful_observation():
    request = _request("held", reason="requires review")
    profile = _profile("stale")
    state, _ = _tick({}, 1_000, request=request, profile=profile)
    failed = {"status": "could not read intake status inputs"}
    state, events = evaluate(state, None, failed, 1_001, _GRACE)
    assert _lifecycle(events) == [("alert", "status", "status")]
    state, events = evaluate(state, None, failed, 1_002, _GRACE)
    assert events == []
    state, events = _tick(state, 1_003, request=request, profile=profile)
    assert _lifecycle(events) == [("resolved", "status", "status")]
    _, events = _tick(state, 1_004)
    assert _lifecycle(events) == [
        ("unwatched", "held", _TASK),
        ("unwatched", "stale", _PROFILE),
    ]


def test_status_failure_preserves_unalerted_observations():
    request = _request("attempted")
    profile = _profile("unknown")
    state, _ = _tick({}, 1_000, request=request, profile=profile)
    state, _ = evaluate(state, None, {"status": "probe failed"}, 1_500, _GRACE)
    _, events = _tick(state, 1_600, request=request, profile=profile)
    assert _lifecycle(events) == [
        ("resolved", "status", "status"),
        ("alert", "attempted", _TASK),
        ("alert", "unknown", _PROFILE),
    ]


@pytest.mark.parametrize("kind", ["timer", "consumer", "dispatcher"])
def test_unit_health_is_immediate_deduped_and_rearmed(kind):
    state, events = _tick({}, 1_000, health={kind: "failed"})
    assert _lifecycle(events) == [("alert", kind, kind)]
    state, events = _tick(state, 1_001, health={kind: "still failing"})
    assert events == []
    state, events = _tick(state, 1_002)
    assert _lifecycle(events) == [("resolved", kind, kind)]
    _, events = _tick(state, 1_003, health={kind: "failed"})
    assert _lifecycle(events) == [("alert", kind, kind)]


@pytest.mark.parametrize(
    "report",
    [
        {"profiles": []},
        {"requests": [_request("queued"), _request("running")], "profiles": []},
        {"requests": [_request("unrecognized")], "profiles": []},
        {"requests": [], "profiles": [{"profile": _PROFILE, "base_status": "stale"}]},
    ],
)
def test_malformed_report_cannot_clear_existing_alarms(report):
    request = _request("held", reason="requires review")
    state, _ = _tick({}, 1_000, request=request)
    with pytest.raises(ValueError, match="invalid native intake status"):
        evaluate(state, report, {}, 1_001, _GRACE)
    _, events = _tick(state, 1_002, request=request)
    assert events == []


def test_invalid_checkpoint_cannot_distort_request_grace():
    state, _ = _tick({}, 1_000, request=_request("queued"))
    state["requests"][_TASK]["since"] = float("nan")
    with pytest.raises(ValueError, match="invalid native intake alert state"):
        _tick(state, 1_600, request=_request("queued"))
