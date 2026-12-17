from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest

from checkout_handoff import CheckoutHandoff, HandoffRefused


SOURCE = "local-process"
TARGET = "remote-runner"
ALTERNATE = "container-runner"
CHECKOUT = "checkout-a"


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
    pending = reopened.seal(predecessor, TARGET)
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
    reopened.begin_writer(successor, "writer-1")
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
    pending = authority.seal(predecessor, TARGET)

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


def test_only_original_seal_can_grant_its_checkout_to_the_new_backend(tmp_path):
    path = tmp_path / "authority.db"
    verifiers = {backend: _drained for backend in (SOURCE, TARGET, ALTERNATE)}
    authority = CheckoutHandoff(path, verifiers)
    predecessor = authority.provision(CHECKOUT, SOURCE)
    assert predecessor.number == 1
    other = authority.provision("checkout-b", SOURCE)
    pending = authority.seal(predecessor, TARGET)
    other_pending = authority.seal(other, TARGET)

    reopened = CheckoutHandoff(path, verifiers)
    assert reopened.current(CHECKOUT) == predecessor
    assert reopened.seal(predecessor, TARGET) == pending
    with pytest.raises(HandoffRefused):
        reopened.provision(CHECKOUT, ALTERNATE)
    with pytest.raises(HandoffRefused):
        reopened.seal(predecessor, ALTERNATE)
    with pytest.raises(HandoffRefused):
        reopened.grant(replace(pending, successor_backend=ALTERNATE))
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
    assert authority.seal(other, TARGET) == other_pending
    with pytest.raises(HandoffRefused):
        authority.grant(pending)
    with pytest.raises(HandoffRefused):
        authority.seal(predecessor, TARGET)
    with pytest.raises(HandoffRefused):
        authority.begin_writer(predecessor, "stale-writer")

    authority.begin_writer(successor, "writer-1")
    with pytest.raises(HandoffRefused):
        authority.finish_writer(predecessor, "writer-1")
    newer_pending = authority.seal(successor, ALTERNATE)
    with pytest.raises(HandoffRefused):
        authority.grant(newer_pending)
    authority.finish_writer(successor, "writer-1")
    assert authority.grant(newer_pending) == replace(
        successor, number=3, backend=ALTERNATE
    )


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
    pending = authority.seal(predecessor, TARGET)
    reopened = CheckoutHandoff(path, {SOURCE: _drained, TARGET: _drained})
    with pytest.raises(HandoffRefused):
        reopened.begin_writer(predecessor, "before-verifier")

    with ThreadPoolExecutor(max_workers=1) as executor:
        paused_grant = executor.submit(authority.grant, pending)
        # Unblock the test if grant exits without reaching the verifier.
        paused_grant.add_done_callback(lambda _future: ready.set())
        try:
            ready.wait()
            assert not paused_grant.done()
            with pytest.raises(HandoffRefused):
                reopened.begin_writer(predecessor, "during-verifier")
            successor = reopened.grant(pending)
        finally:
            release_verifier.set()
        with pytest.raises(HandoffRefused):
            paused_grant.result()

    assert reopened.current(CHECKOUT) == successor
    reopened.begin_writer(successor, "successor-writer")
