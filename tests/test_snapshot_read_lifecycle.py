"""Owner, freshness, cancellation and capacity fences for retained SQLite reads."""

from asyncio import CancelledError
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import fields, replace
import sqlite3
from threading import Event, get_ident
from time import monotonic

import pytest

from schemii.common.backends import TargetOperation
from schemii.common.connections.operations import TargetChangedError
from schemii.common.sqlite import reader, snapshots
from schemii.common.sqlite.errors import SnapshotError
from schemii.common.sqlite.reader import (
    ReadBudget,
    ReadCancellation,
    ReadResult,
    SnapshotReader,
    SnapshotReadError,
)
from schemii.common.sqlite.snapshots import SnapshotRegistry
from schemii.schemii.console import snapshot_reads as lifecycle
from schemii.schemii.console.snapshot_reads import (
    ReadPublication,
    ReadScope,
    RetainedRead,
    SnapshotReads,
)
from tests.test_sqlite_reader import (
    _EXPENSIVE,
    _ID,
    _OTHER,
    _binding,
    _fails,
    _publish,
    root as root,
)

_BROWSE = TargetOperation.BROWSE_ROWS
_QUERY = TargetOperation.CONSOLE_READ
_EXPORT = TargetOperation.CSV_EXPORT
_SCOPE = ReadScope("sw_" + "1" * 32, _binding(profile="sqlite_" + "b" * 32), "c" * 64)
_OWNER = (_SCOPE.binding.actor_id, _SCOPE.workspace_id)
_PEER = replace(_SCOPE, binding=replace(_SCOPE.binding, actor_id="peer"))
_DATA = RetainedRead(ReadResult(("private column",), ((b"private data",),)))


@pytest.fixture
def reads():
    service = SnapshotReads()
    yield service
    service.close()
    assert not service._handles
    assert not reader._actors
    assert not reader._resources
    assert not snapshots._descriptors


@pytest.fixture
def clock(monkeypatch):
    now = monotonic()

    def advance(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(lifecycle, "monotonic", lambda: now)
    monkeypatch.setattr(reader, "monotonic", lambda: now)
    return advance


def _check(operation, budget):
    return _SCOPE


def _run(scope, budget):
    return _DATA


def _reserve(reads, scope=_SCOPE):
    return reads.reserve(
        scope.binding.actor_id, scope.workspace_id, _QUERY, check=lambda *_: scope
    ).read_id


def _ready(reads, scope=_SCOPE):
    key = _reserve(reads, scope)
    reads.execute(
        scope.binding.actor_id,
        scope.workspace_id,
        key,
        _QUERY,
        check=lambda *_: scope,
        run=_run,
    )
    return key


def _page(reads, key, **kwargs):
    with reads.delivery(*_OWNER, key, check=_check, **kwargs) as retained:
        return retained


def _gone(reads, key):
    with _fails("snapshot_stale"):
        _page(reads, key)
    with _fails("snapshot_stale"):
        reads.execute(*_OWNER, key, _QUERY, check=_check, run=_run)
    assert not reads.cancel(*_OWNER, key)


def test_real_browse_reuses_exact_closed_result_including_blobs(reads, root, tmp_path):
    digest = _publish(root)
    registry = SnapshotRegistry(root)
    worker = SnapshotReader(registry)
    operations, results = [], []
    blob = b"\x00\xff" * 12000

    def check(operation, budget):
        operations.append(operation)
        with budget.admit(_OWNER[0], _ID):
            current = registry.fingerprint(
                _ID, 1, deadline=budget.deadline, check=budget.check
            )
            if current != digest:
                raise SnapshotError("snapshot_stale")
        return _SCOPE

    def run(scope, budget):
        result = worker.read(
            lambda: scope.binding,
            'SELECT id AS "private column", label, ?, ?, NULL FROM items ORDER BY id LIMIT 1',
            (blob, -(2**63)),
            expected_sha256=digest,
            cancel=budget.cancel,
            deadline=budget.deadline,
        )
        results.append(result)
        return RetainedRead(result, truncated=True, stable_key=True)

    reserved = reads.reserve(*_OWNER, _BROWSE, check=check)
    key = reserved.read_id
    with _fails("snapshot_stale"):
        _page(reads, key)
    ready = reads.execute(*_OWNER, key, _BROWSE, check=check, run=run)
    assert ready.read_id == key and ready.expires_in_seconds > 0
    assert operations == [_BROWSE] * 3
    with _fails("snapshot_stale"):
        reads.execute(*_OWNER, key, _BROWSE, check=check, run=run)
    for export in (False, True):
        operations.clear()
        with reads.delivery(*_OWNER, key, check=check, export=export) as retained:
            assert retained.result is results[0]
            assert retained.result.rows == ((0, "café", blob, -(2**63), None),)
            assert retained.truncated and retained.stable_key
            assert not snapshots._descriptors and not reader._actors
        assert operations == ([_BROWSE, _EXPORT] if export else [_BROWSE]) * 2
    assert len(results) == 1
    assert {field.name for field in fields(ready)} == {"read_id", "expires_in_seconds"}
    diagnostic = repr(
        (reads, reads._handles[key], _SCOPE, reserved, ready, retained, results)
    )
    for private in (*_OWNER, digest, key, "private column", "café", _SCOPE.fingerprint):
        assert private not in diagnostic

    # Same schema, id and generation, different rows after a registry restart.
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    try:
        assert _publish(replacement, value="changed") != digest
        with (
            _fails("snapshot_stale"),
            reads.delivery(*_OWNER, key, check=check, export=True),
        ):
            registry = SnapshotRegistry(replacement)
    finally:
        replacement.chmod(0o700)
    _gone(reads, key)


@pytest.mark.parametrize(
    "operation", [_EXPORT, TargetOperation.INSPECT_CATALOG, "console_read", None]
)
def test_only_concrete_read_operations_can_be_reserved(reads, operation):
    with _fails("snapshot_denied"):
        reads.reserve(*_OWNER, operation, check=_check)
    assert not reads._handles


def test_wrong_operation_cannot_repurpose_a_reservation(reads):
    key = _reserve(reads)
    with _fails("snapshot_stale"):
        reads.execute(*_OWNER, key, _BROWSE, check=_check, run=_run)
    _gone(reads, key)


@pytest.mark.parametrize("foreign", [("peer", _OWNER[1]), (_OWNER[0], "other")])
def test_foreign_requests_cannot_claim_or_cancel_another_read(reads, foreign):
    def forbidden(*args):
        pytest.fail("foreign requests must not invoke callbacks")

    key = _reserve(reads)
    assert not reads.cancel(*foreign, key)
    with _fails("snapshot_stale"):
        reads.execute(*foreign, key, _QUERY, check=forbidden, run=forbidden)
    reads.execute(*_OWNER, key, _QUERY, check=_check, run=_run)
    with _fails("snapshot_stale"), reads.delivery(*foreign, key, check=forbidden):
        pytest.fail("foreign delivery")
    assert not reads.cancel(*foreign, key)
    assert _page(reads, key) is _DATA
    assert reads.cancel(*_OWNER, key)
    _gone(reads, key)


def _changed(**fields):
    identity = replace(_SCOPE.binding.identity, **fields)
    return replace(_SCOPE, binding=replace(_SCOPE.binding, identity=identity))


@pytest.mark.parametrize(
    "changed",
    [
        _PEER,
        replace(_SCOPE, workspace_id="other"),
        replace(_SCOPE, fingerprint="d" * 64),
        replace(_SCOPE, binding=replace(_SCOPE.binding, product="schemer")),
        _changed(profile_id="sqlite_" + "d" * 32),
        _changed(revision=2),
        _changed(role="admin"),
        _changed(owner_id="other"),
        _changed(resource=replace(_SCOPE.binding.identity.resource, parts=(_OTHER,))),
        _changed(resource=replace(_SCOPE.binding.identity.resource, generation=2)),
        # Equality alone treats True as generation 1.
        _changed(resource=replace(_SCOPE.binding.identity.resource, generation=True)),
    ],
)
def test_saved_identity_must_match_even_for_the_same_catalog(reads, changed):
    key = _reserve(reads)
    with _fails("snapshot_stale"):
        reads.execute(*_OWNER, key, _QUERY, check=lambda *_: changed, run=_run)
    _gone(reads, key)
    key = _ready(reads)
    with (
        _fails("snapshot_stale"),
        reads.delivery(*_OWNER, key, check=lambda *_: changed),
    ):
        pytest.fail("stale result")
    _gone(reads, key)


@pytest.mark.parametrize("stage", range(1, 8))
def test_revocation_at_every_boundary_discards_only_the_affected_read(reads, stage):
    peer = _ready(reads)
    calls = []
    formatted = False

    def recheck(operation, budget):
        calls.append(operation)
        if len(calls) == stage:
            raise PermissionError("private session or grant")
        return _SCOPE

    with _fails("snapshot_denied"):
        key = reads.reserve(*_OWNER, _QUERY, check=recheck).read_id
        reads.execute(*_OWNER, key, _QUERY, check=recheck, run=_run)
        with reads.delivery(*_OWNER, key, check=recheck, export=True):
            formatted = True
    assert formatted == (stage >= 6)
    assert calls == ([_QUERY] * 3 + [_QUERY, _EXPORT] * 2)[:stage]
    assert list(reads._handles) == [peer]
    assert _page(reads, peer) is _DATA


@pytest.mark.parametrize("export", [True, False])
def test_catalog_or_csv_target_changed_while_formatting(reads, export):
    key = _ready(reads)
    changed = False

    def check(operation, budget):
        if changed and (operation is _EXPORT) == export:
            return replace(_SCOPE, fingerprint="e" * 64)
        return _SCOPE

    with (
        _fails("snapshot_stale"),
        reads.delivery(*_OWNER, key, check=check, export=export),
    ):
        changed = True
    _gone(reads, key)


@pytest.mark.parametrize(
    "failure,code",
    [
        (RuntimeError("SELECT private data"), "snapshot_denied"),
        (SnapshotReadError("snapshot_limit"), "snapshot_limit"),
        (MemoryError("private data"), "snapshot_limit"),
        (SnapshotError("snapshot_stale"), "snapshot_stale"),
        (TargetChangedError(), "snapshot_stale"),
    ],
)
def test_reader_errors_retire_without_disclosing_diagnostics(
    reads, failure, code, caplog
):
    def fail(*args):
        raise failure

    key = _reserve(reads)
    with pytest.raises(SnapshotReadError) as caught:
        reads.execute(*_OWNER, key, _QUERY, check=_check, run=fail)
    assert caught.value.code == code
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert "private" not in repr(caught.value) + caplog.text
    _gone(reads, key)
    assert not reads._handles


@pytest.mark.parametrize(
    "bad",
    [
        ReadResult(("a",), ((1,),)),
        RetainedRead(ReadResult(("a",), ([1],))),
        RetainedRead(ReadResult(("a",), ((bytearray(),),))),
        RetainedRead(ReadResult(("a",), ((True,),))),
        RetainedRead(ReadResult(("a",), ((1, 2),))),
        RetainedRead(ReadResult((1,), ((1,),))),
        replace(_DATA, stable_key=1),
        replace(_DATA, truncated="yes"),
    ],
)
def test_never_adapt_or_cache_malformed_reader_results(reads, bad):
    key = _reserve(reads)
    with _fails("snapshot_denied"):
        reads.execute(*_OWNER, key, _QUERY, check=_check, run=lambda *_: bad)
    _gone(reads, key)


def test_formatter_error_and_cancelled_worker_always_unwind(reads):
    key = _ready(reads)
    with _fails("snapshot_denied"), reads.delivery(*_OWNER, key, check=_check):
        raise ValueError("private data")
    _gone(reads, key)
    key = _ready(reads)
    with pytest.raises(CancelledError), reads.delivery(*_OWNER, key, check=_check):
        raise CancelledError
    _gone(reads, key)


def test_expiry_is_absolute_for_both_reservations_and_results(reads, clock):
    receipt = reads.reserve(*_OWNER, _QUERY, check=_check)
    clock(receipt.expires_in_seconds)
    assert not reads.cancel(*_OWNER, receipt.read_id)
    _gone(reads, receipt.read_id)
    ready = reads.execute(*_OWNER, _reserve(reads), _QUERY, check=_check, run=_run)
    clock(ready.expires_in_seconds - 1)
    assert _page(reads, ready.read_id) is _DATA
    peer = _ready(reads)
    clock(1)
    reads.prune()
    _gone(reads, ready.read_id)
    assert _page(reads, peer) is _DATA


def test_caller_deadline_survives_authorization_and_never_extends_reader_limit(
    reads, clock
):
    budget = ReadBudget.start(reader.monotonic() + 1)
    seen = []

    def check(operation, active):
        seen.append(active)
        return _SCOPE

    def late(scope, active):
        seen.append(active)
        clock(1)
        return _DATA

    key = reads.reserve(*_OWNER, _QUERY, check=check, budget=budget).read_id
    with _fails("snapshot_timeout"):
        reads.execute(*_OWNER, key, _QUERY, check=check, run=late, budget=budget)
    assert seen == [budget] * 3
    _gone(reads, key)
    seen.clear()
    huge = ReadBudget(reader.monotonic() + 1000, ReadCancellation())
    key = _ready(reads)
    with (
        _fails("snapshot_timeout"),
        reads.delivery(*_OWNER, key, check=check, budget=huge),
    ):
        clock(reader._LIFETIME_SECONDS)
    assert seen[0].cancel is huge.cancel and seen[0].deadline < huge.deadline
    _gone(reads, key)


@pytest.mark.parametrize("deadline", [float("nan"), float("inf")])
def test_invalid_budget_cannot_silently_extend_a_request(reads, deadline):
    key = _reserve(reads)
    with _fails("snapshot_timeout"):
        reads.execute(
            *_OWNER,
            key,
            _QUERY,
            check=_check,
            run=_run,
            budget=ReadBudget(deadline, ReadCancellation()),
        )
    _gone(reads, key)


@pytest.mark.parametrize("stage", ["reserve", "execute", "delivery"])
def test_disconnect_before_or_during_a_request(reads, stage):
    budget = ReadBudget.start()

    def disconnect(operation, active):
        assert active.cancel is budget.cancel
        budget.cancel.cancel()
        return _SCOPE

    with _fails("snapshot_cancelled"):
        if stage == "reserve":
            reads.reserve(*_OWNER, _QUERY, check=disconnect, budget=budget)
        elif stage == "execute":
            key = _reserve(reads)
            budget.cancel.cancel()
            reads.execute(*_OWNER, key, _QUERY, check=_check, run=_run, budget=budget)
        else:
            with reads.delivery(*_OWNER, _ready(reads), check=_check, budget=budget):
                budget.cancel.cancel()
    assert not reads._handles


@contextmanager
def _blocked(work):
    """Run a request to a known barrier. Never rely on sleeps for the race."""
    entered, release = Event(), Event()

    def wait():
        entered.set()
        if not release.wait(5):
            pytest.fail("worker did not get released")

    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(work, wait)
        try:
            assert entered.wait(5)
            yield job
        finally:
            release.set()


def test_cancel_interrupts_sqlite_and_holds_admission_until_close(
    reads, root, monkeypatch
):
    digest = _publish(root)
    worker = SnapshotReader(SnapshotRegistry(root))
    key = _reserve(reads)
    peer = _ready(reads)
    budget = ReadBudget.start()
    monkeypatch.setattr(lifecycle, "_WORKERS", (1, 2))
    started, resume = Event(), Event()
    interrupts = []
    connect = sqlite3.connect

    def execute(wait):
        class Observed(sqlite3.Connection):
            def set_progress_handler(self, handler, interval):
                def pause():
                    started.set()
                    resume.wait(5)
                    return handler()

                super().set_progress_handler(pause if handler else None, interval)

            def interrupt(self):
                interrupts.append(get_ident())
                super().interrupt()
                resume.set()

            def close(self):
                wait()
                super().close()

        def run(scope, active):
            assert active.cancel is budget.cancel
            return RetainedRead(
                worker.read(
                    lambda: scope.binding,
                    _EXPENSIVE,
                    expected_sha256=digest,
                    deadline=active.deadline,
                    cancel=active.cancel,
                )
            )

        monkeypatch.setattr(
            sqlite3, "connect", lambda *a, **kw: connect(*a, **kw, factory=Observed)
        )
        reads.execute(*_OWNER, key, _QUERY, check=_check, run=run, budget=budget)

    closing, finish = Event(), Event()

    def wait_for_close():
        closing.set()
        finish.wait(5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(execute, wait_for_close)
        try:
            assert started.wait(5)
            assert not reads.cancel("peer", _OWNER[1], key)
            assert not reads.cancel(_OWNER[0], "other", key)
            assert not interrupts
            assert reads.cancel(*_OWNER, key)
            assert closing.wait(5)
            assert interrupts == [get_ident()]
            assert reader._actors == {_OWNER[0]: 1}
            assert reader._resources == {_ID: 1}
            assert snapshots._descriptors
            with _fails("snapshot_busy"):
                _reserve(reads)
            assert _page(reads, peer) is _DATA
        finally:
            resume.set()
            finish.set()
        with _fails("snapshot_cancelled"):
            job.result(timeout=5)
    assert not snapshots._descriptors and not reader._actors
    _gone(reads, key)
    assert _ready(reads)


@pytest.mark.parametrize("phase", ["check", "read", "post"])
@pytest.mark.parametrize("stop", ["cancel", "prune", "close"])
def test_late_worker_never_publishes_or_releases_capacity_early(
    reads, clock, monkeypatch, phase, stop
):
    key = _reserve(reads)
    monkeypatch.setattr(lifecycle, "_WORKERS", (1, 2))
    budget = ReadBudget.start()
    ran = []

    def work(wait):
        def check(operation, active):
            if phase == ("post" if ran else "check"):
                wait()
            return _SCOPE

        def run(scope, active):
            ran.append(scope)
            if phase == "read":
                wait()
            return _DATA

        return reads.execute(*_OWNER, key, _QUERY, check=check, run=run, budget=budget)

    with _blocked(work) as job:
        with _fails("snapshot_stale"):
            reads.execute(*_OWNER, key, _QUERY, check=_check, run=_run)
        with _fails("snapshot_stale"):
            _page(reads, key)
        if stop == "close":
            reads.close()
            with _fails("snapshot_cancelled"):
                _reserve(reads)
        else:
            if stop == "cancel":
                assert reads.cancel(*_OWNER, key)
            else:
                clock(lifecycle._RESERVE_SECONDS)
                reads.prune()
            with _fails("snapshot_busy"):
                _reserve(reads)
            assert _ready(reads, _PEER)
        with _fails("snapshot_cancelled"):
            budget.check()
        assert key in reads._handles
    with _fails("snapshot_cancelled"):
        job.result()
    assert len(ran) == (phase != "check")
    assert key not in reads._handles
    if stop != "close":
        assert _ready(reads)


def test_retirement_blocks_publication_even_before_interrupt_returns(reads):
    interrupting, release, postcheck = Event(), Event(), Event()

    class SlowInterrupt(ReadCancellation):
        def cancel(self):
            interrupting.set()
            assert release.wait(5)
            super().cancel()

    budget = ReadBudget.start(cancel=SlowInterrupt())
    key = _reserve(reads)
    ran = False

    def check(operation, active):
        if ran:
            postcheck.set()
            assert interrupting.wait(5)
        return _SCOPE

    def run(scope, active):
        nonlocal ran
        ran = True
        return _DATA

    with ThreadPoolExecutor(max_workers=2) as pool:
        job = pool.submit(
            reads.execute, *_OWNER, key, _QUERY, check=check, run=run, budget=budget
        )
        try:
            assert postcheck.wait(5)
            stop = pool.submit(reads.cancel, *_OWNER, key)
            with _fails("snapshot_cancelled"):
                job.result(timeout=3)
            budget.check()  # Interrupted outside the mutex and still waiting.
            _gone(reads, key)
        finally:
            release.set()
        assert stop.result(timeout=5)


@pytest.mark.parametrize("scope", [_SCOPE, _PEER])
def test_reservation_and_authorization_worker_capacity(reads, monkeypatch, scope):
    limits = (1, 2) if scope == _SCOPE else (2, 1)
    monkeypatch.setattr(lifecycle, "_WORKERS", limits)
    pending = _reserve(reads, scope)

    def reserve(wait):
        def check(operation, budget):
            wait()
            return _SCOPE

        return reads.reserve(*_OWNER, _QUERY, check=check)

    with _blocked(reserve) as job:
        with _fails("snapshot_busy"):
            _reserve(reads, scope)
        with _fails("snapshot_busy"):
            reads.execute(
                scope.binding.actor_id,
                scope.workspace_id,
                pending,
                _QUERY,
                check=lambda *_: scope,
                run=_run,
            )
    key = job.result().read_id
    assert pending not in reads._handles
    monkeypatch.setattr(lifecycle, "_RESERVATIONS", limits)
    with _fails("snapshot_busy"):
        _reserve(reads, scope)
    assert reads.cancel(*_OWNER, key)
    assert _reserve(reads, scope)


@pytest.mark.parametrize("scope", [_SCOPE, _PEER])
@pytest.mark.parametrize("quota", ["_RESULTS", "_BYTES"])
def test_retired_result_is_charged_until_last_formatter_exits(
    reads, scope, quota, monkeypatch
):
    size = lifecycle._result_bytes(_DATA)
    charge = size if quota == "_BYTES" else 1
    limit = (charge, 2 * charge) if scope == _SCOPE else (2 * charge, charge)
    monkeypatch.setattr(lifecycle, quota, limit)
    key = _ready(reads)
    with _fails("snapshot_busy"):
        _ready(reads, scope)

    def deliver(wait):
        with reads.delivery(*_OWNER, key, check=_check, export=True):
            wait()

    with _blocked(deliver) as job:
        with _fails("snapshot_cancelled"), reads.delivery(*_OWNER, key, check=_check):
            assert reads.cancel(*_OWNER, key)
        _gone(reads, key)
        with _fails("snapshot_busy"):
            _ready(reads, scope)
    with _fails("snapshot_cancelled"):
        job.result()
    assert not reads._handles
    assert _ready(reads, scope)


def test_retention_charges_native_values_not_display_previews(reads, monkeypatch):
    blob = b"a" * 50000
    read = RetainedRead(ReadResult(("a",), ((blob,),)))
    monkeypatch.setattr(lifecycle, "_BYTES", (len(blob) - 1, len(blob) * 2))
    with _fails("snapshot_limit"):
        reads.execute(
            *_OWNER, _reserve(reads), _QUERY, check=_check, run=lambda *_: read
        )
    assert not reads._handles
    assert _ready(reads)


@pytest.mark.parametrize("scope", [_SCOPE, _PEER])
def test_concurrent_delivery_admission_before_authorization(reads, scope, monkeypatch):
    monkeypatch.setattr(lifecycle, "_DELIVERIES", (1, 2) if scope == _SCOPE else (2, 1))
    key = _ready(reads)
    peer = _ready(reads, scope)

    def deliver(wait):
        calls = []

        def check(*args):
            if not calls:
                wait()
            calls.append(args)
            return _SCOPE

        with reads.delivery(*_OWNER, key, check=check) as retained:
            return retained

    owner = (scope.binding.actor_id, scope.workspace_id)
    with _blocked(deliver) as job:
        with (
            _fails("snapshot_busy"),
            reads.delivery(*owner, peer, check=lambda *_: pytest.fail()),
        ):
            pytest.fail("delivery over capacity")
    assert job.result() is _DATA
    with reads.delivery(*owner, peer, check=lambda *_: scope) as result:
        assert result is _DATA


def test_expiry_during_delivery_and_failed_postcheck_stop_other_leases(reads, clock):
    key = _ready(reads)
    clock(lifecycle._RESULT_SECONDS - 1)
    with _fails("snapshot_timeout"), reads.delivery(*_OWNER, key, check=_check):
        clock(1)
    _gone(reads, key)
    key = _ready(reads)
    budget = ReadBudget.start()
    with (
        _fails("snapshot_cancelled"),
        reads.delivery(*_OWNER, key, check=_check, budget=budget),
    ):
        with (
            _fails("snapshot_stale"),
            reads.delivery(*_OWNER, key, check=lambda *_: _PEER),
        ):
            pytest.fail("stale result")
        with _fails("snapshot_cancelled"):
            budget.check()
    _gone(reads, key)


def test_publication_uses_original_expiry_and_keeps_both_export_checks(reads, clock):
    key = _ready(reads)
    clock(lifecycle._RESULT_SECONDS - 1)
    publication = ReadPublication()
    with reads.delivery(
        *_OWNER, key, check=_check, export=True, publication=publication
    ):
        pass
    active = reads.check_publication(publication)
    assert active.deadline == reader.monotonic() + 1
    operations = []

    def check(operation, budget):
        assert budget is active
        operations.append(operation)
        return _SCOPE

    publication.authorize(check)
    assert operations == [_QUERY, _EXPORT]
    clock(1)
    with _fails("snapshot_timeout"):
        reads.check_publication(publication)
    reads.release(publication, sent=False)
    assert not reads._handles


def test_actor_retirement_keeps_admission_until_last_send_releases(reads):
    key, peer = _ready(reads), _ready(reads, _PEER)
    pending = _reserve(reads)
    sends = [ReadPublication(), ReadPublication()]
    for publication in sends:
        with reads.delivery(*_OWNER, key, check=_check, publication=publication):
            pass
    active = [reads.check_publication(p) for p in sends]
    reads.retire_actor(_OWNER[0])
    assert pending not in reads._handles
    for budget in active:
        with _fails("snapshot_cancelled"):
            budget.check()
    reads.release(sends[0], sent=False)
    reads.release(sends[0], sent=False)
    assert reads._handles[key].active == [active[1].cancel]
    reads.release(sends[1], sent=True)
    assert set(reads._handles) == {peer}
    with reads.delivery(
        _PEER.binding.actor_id, _PEER.workspace_id, peer, check=lambda *_: _PEER
    ) as retained:
        assert retained is _DATA


def test_lost_binding_fences_workers_and_sends_until_their_own_cleanup(
    reads, monkeypatch
):
    sibling = replace(_SCOPE, workspace_id="other", fingerprint="a" * 64)
    unrelated = replace(_changed(revision=2), workspace_id="new")
    worker, queued = _reserve(reads), _reserve(reads, sibling)
    sending, idle = _ready(reads, sibling), _ready(reads, unrelated)
    publication = ReadPublication()
    with reads.delivery(
        _OWNER[0],
        sibling.workspace_id,
        sending,
        check=lambda *_: sibling,
        export=True,
        publication=publication,
    ):
        pass
    delivery = reads.check_publication(publication)
    running = ReadBudget.start()
    monkeypatch.setattr(lifecycle, "_WORKERS", (1, 2))
    monkeypatch.setattr(lifecycle, "_DELIVERIES", (1, 2))

    def execute(wait):
        def run(*_):
            wait()
            return _DATA

        return reads.execute(
            *_OWNER, worker, _QUERY, check=_check, run=run, budget=running
        )

    with _blocked(execute) as job:
        reads.retire_actor(_OWNER[0], workspace=_OWNER[1], binding=_SCOPE.binding)
        assert queued not in reads._handles
        for budget in (running, delivery):
            with _fails("snapshot_cancelled"):
                budget.check()
        with _fails("snapshot_cancelled"):
            reads.check_publication(publication)
        with _fails("snapshot_busy"):
            _reserve(reads, unrelated)
        with (
            _fails("snapshot_busy"),
            reads.delivery(
                _OWNER[0], unrelated.workspace_id, idle, check=lambda *_: unrelated
            ),
        ):
            pytest.fail("a retired send still holds its permit")
    with _fails("snapshot_cancelled"):
        job.result()
    reads.release(publication, sent=True)
    reads.release(publication, sent=False)
    assert set(reads._handles) == {idle}
    with reads.delivery(
        _OWNER[0], unrelated.workspace_id, idle, check=lambda *_: unrelated
    ) as result:
        assert result is _DATA
    assert _ready(reads)


def test_close_stops_all_requests_even_if_an_interrupt_fails(reads):
    class Broken(ReadCancellation):
        def cancel(self):
            raise RuntimeError("private driver error")

    key, other = _ready(reads), _ready(reads)
    _reserve(reads)
    active = ReadBudget.start()
    broken = ReadBudget.start(cancel=Broken())
    with (
        _fails("snapshot_cancelled"),
        reads.delivery(*_OWNER, key, check=_check, budget=broken),
    ):
        with (
            _fails("snapshot_cancelled"),
            reads.delivery(*_OWNER, other, check=_check, budget=active),
        ):
            with _fails("sqlite_unavailable"):
                reads.close()
            with _fails("snapshot_cancelled"):
                active.check()
            assert set(reads._handles) == {key, other}
    reads.close()
    assert not reads._handles
    with _fails("snapshot_cancelled"):
        _reserve(reads)
