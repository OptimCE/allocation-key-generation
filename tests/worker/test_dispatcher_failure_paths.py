"""Failure-path tests for the worker dispatcher.

The dispatcher classifies failures into two buckets:

* **Deterministic** (algorithm raises, malformed event, bad inputs,
  missing implementation, missing storage object) → mark the row FAILED +
  ack the message so JetStream does not redeliver a poison pill.
* **Transient** (storage 5xx, DB connection drop during persist) → nak
  the message with a delay so JetStream retries on a fresh delivery.

These tests invoke the per-message handler returned by ``_make_handler``
directly with a ``FakeMsg``, so no live NATS connection or real Postgres
session is required. External collaborators (``_snapshot_generation``,
``storage.download`` / ``storage.delete``, ``data_loading.load``,
``registry.implementation``, ``persistence.save_success`` /
``save_failure``) are patched on the dispatcher module so the test
exercises the dispatcher's branching only.

Cleanup expectations
--------------------
The dispatcher must call ``storage.delete`` exactly once for every
**terminal** outcome (success, parse failure, algorithm failure, invalid
inputs, implementation missing, object missing). It must **not** call
delete on transient failures (NAK), because the redelivered message
still needs to read the file.
"""

from __future__ import annotations

import dataclasses
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from pydantic import Field
from sqlalchemy.exc import OperationalError

from algorithms.base import (
    AlgorithmInput,
    AlgorithmMetadata,
    AlgorithmRawData,
    AlgorithmResult,
)
from core.queue.helper import Event
from shared.const import DataSource, GenerationStatus
from shared.problem_size import MAX_PROBLEM_CELLS
from worker import dispatcher

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeMsg:
    """Minimal stand-in for ``nats.aio.msg.Msg`` used by the dispatcher.

    Tracks whether ``ack()`` or ``nak()`` was called and (for nak) the
    delay so tests can assert on the JetStream redelivery contract.
    """

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.acked = False
        self.naked = False
        self.nak_delay: int | None = None

    async def ack(self) -> None:
        self.acked = True

    async def nak(self, delay: int | None = None) -> None:
        self.naked = True
        self.nak_delay = delay


class _DummyInput(AlgorithmInput):
    value: int = Field(..., ge=0)


def _make_meta(name: str = "fake_algo") -> AlgorithmMetadata:
    return AlgorithmMetadata(
        name=name,
        description="dispatcher failure-path test fake",
        version="1.0",
        queue=f"optimce.allocation.{name}",
        input_schema=_DummyInput,
    )


def _make_event_bytes(generation_id, inputs: dict | None = None) -> bytes:
    return Event(
        type="generation.requested",
        data={"generation_id": generation_id, "inputs": inputs or {}},
    ).encode()


_TEST_STORAGE_KEY = "allocations/1/test-uuid/data.csv"


def _make_snapshot(
    *,
    generation_id: int = 1,
    inputs: dict | None = None,
    status: int = GenerationStatus.PENDING,
    file_storage_key: str = _TEST_STORAGE_KEY,
) -> dispatcher._GenerationSnapshot:
    return dispatcher._GenerationSnapshot(
        id=generation_id,
        source=DataSource.FILE,
        file_storage_key=file_storage_key,
        file_name="data.csv",
        injection_name="production",
        id_sharing_operation=None,
        period_start=None,
        period_end=None,
        inputs=inputs if inputs is not None else {"value": 1},
        id_community=1,
        status=int(status),
    )


class _FakeAlgoSuccess:
    async def run(self, inputs, raw_data, standard=None):
        return AlgorithmResult()


class _FakeAlgoRaises:
    async def run(self, inputs, raw_data, standard=None):
        raise RuntimeError("boom")


@pytest.fixture
def patched_save(monkeypatch):
    """Replace persistence.save_success / save_failure with AsyncMock spies.

    Returns the (save_success, save_failure) pair so individual tests can
    assert on call counts and arguments without touching a real DB.
    """
    save_success = AsyncMock()
    save_failure = AsyncMock()
    monkeypatch.setattr(dispatcher.persistence, "save_success", save_success)
    monkeypatch.setattr(dispatcher.persistence, "save_failure", save_failure)
    return save_success, save_failure


@pytest.fixture
def patched_storage(monkeypatch):
    """Replace storage.download / storage.delete with AsyncMock spies.

    Default behaviour: download returns dummy bytes, delete is a no-op.
    Returns the (download, delete) pair so tests can override download
    side-effects and assert on delete invocations.
    """
    download = AsyncMock(return_value=b"file-bytes")
    delete = AsyncMock()
    monkeypatch.setattr(dispatcher.storage, "download", download)
    monkeypatch.setattr(dispatcher.storage, "delete", delete)
    return download, delete


@pytest.fixture
def stub_io(monkeypatch, patched_storage):
    """Default-success patches for download and parse so each test only
    needs to override the specific step it's exercising.
    """
    # Real (tiny) matrices: the dispatcher reads their shape before solving.
    monkeypatch.setattr(
        dispatcher.data_loading,
        "load",
        MagicMock(
            return_value=AlgorithmRawData(
                C=np.zeros((1, 4)), VA=np.ones((1, 4)), consumer_names=["a"]
            )
        ),
    )


# ---------------------------------------------------------------------------
# Malformed events — handler bails before _process is reached
# ---------------------------------------------------------------------------


async def test_handler_acks_and_drops_when_event_is_invalid_json(patched_save, patched_storage):
    save_success, save_failure = patched_save
    _download, delete = patched_storage
    handler = dispatcher._make_handler(_make_meta())
    msg = FakeMsg(b"not json at all")

    await handler(msg)

    assert msg.acked is True
    assert msg.naked is False
    save_success.assert_not_awaited()
    save_failure.assert_not_awaited()
    delete.assert_not_awaited()


async def test_handler_acks_when_generation_id_missing_from_event(patched_save, patched_storage):
    save_success, save_failure = patched_save
    _download, delete = patched_storage
    handler = dispatcher._make_handler(_make_meta())
    payload = Event(type="generation.requested", data={"oops": "no id"}).encode()
    msg = FakeMsg(payload)

    await handler(msg)

    assert msg.acked is True
    assert msg.naked is False
    save_success.assert_not_awaited()
    save_failure.assert_not_awaited()
    delete.assert_not_awaited()


async def test_handler_acks_when_generation_id_is_not_int(patched_save, patched_storage):
    save_success, save_failure = patched_save
    _download, delete = patched_storage
    handler = dispatcher._make_handler(_make_meta())
    payload = Event(type="generation.requested", data={"generation_id": "abc"}).encode()
    msg = FakeMsg(payload)

    await handler(msg)

    assert msg.acked is True
    assert msg.naked is False
    save_success.assert_not_awaited()
    save_failure.assert_not_awaited()
    delete.assert_not_awaited()


# ---------------------------------------------------------------------------
# Algorithm raises — deterministic, mark FAILED, ack, delete file
# ---------------------------------------------------------------------------


async def test_handler_calls_save_failure_when_algorithm_raises(
    monkeypatch, patched_save, stub_io, patched_storage
):
    save_success, save_failure = patched_save
    _download, delete = patched_storage
    monkeypatch.setattr(
        dispatcher,
        "_snapshot_generation",
        AsyncMock(return_value=_make_snapshot(generation_id=42)),
    )
    monkeypatch.setattr(
        "algorithms.registry.registry.implementation",
        lambda name: _FakeAlgoRaises,
    )

    handler = dispatcher._make_handler(_make_meta())
    msg = FakeMsg(_make_event_bytes(generation_id=42))

    await handler(msg)

    assert msg.acked is True
    assert msg.naked is False
    save_success.assert_not_awaited()
    save_failure.assert_awaited_once()
    args, _kwargs = save_failure.await_args
    assert args[0] == 42
    assert args[1].startswith("algorithm_failed:")
    delete.assert_awaited_once_with(_TEST_STORAGE_KEY)


# ---------------------------------------------------------------------------
# A file that cannot be used — deterministic, FAILED with a code to translate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "file_name", "error_code", "error_params"),
    [
        (b"production,A\n1,2\n", "data.ods", "FILE_UNSUPPORTED_FORMAT", None),
        (b"production,A\n", "data.csv", "FILE_EMPTY", None),
        (b"P,A\n1,2\n", "data.csv", "FILE_INJECTION_COLUMN_NOT_FOUND", {"columns": ["production"]}),
        (b"production\n1\n", "data.csv", "FILE_CONSUMER_COLUMNS_MISSING", {"columns": []}),
        (b"production,A\n1,\n", "data.csv", "FILE_NON_NUMERIC_VALUE", {"column": "A", "row": 1}),
        (b"not a workbook", "data.xlsx", "FILE_UNREADABLE", None),
    ],
    ids=["format", "empty", "injection", "consumers", "value", "unreadable"],
)
async def test_handler_codes_the_failure_of_a_file_it_cannot_use(
    content, file_name, error_code, error_params, monkeypatch, patched_save, patched_storage
):
    save_success, save_failure = patched_save
    download, delete = patched_storage
    download.return_value = content
    snapshot = dataclasses.replace(_make_snapshot(), file_name=file_name)
    monkeypatch.setattr(dispatcher, "_snapshot_generation", AsyncMock(return_value=snapshot))
    msg = FakeMsg(_make_event_bytes(generation_id=1))

    await dispatcher._make_handler(_make_meta())(msg)

    assert msg.acked is True
    assert msg.naked is False
    save_failure.assert_awaited_once()
    args, kwargs = save_failure.await_args
    assert args[1].startswith("parse_failed")
    assert kwargs["error_code"] == error_code
    assert kwargs.get("error_params") == error_params
    save_success.assert_not_awaited()
    delete.assert_awaited_once_with(_TEST_STORAGE_KEY)


async def test_handler_parses_by_the_column_mapping(monkeypatch, patched_save, patched_storage):
    _save_success, save_failure = patched_save
    download, _delete = patched_storage
    download.return_value = (
        b"#optimce-consumption-v1;format=ores;restored_cells=0\n"
        b"timestamp,consumption:1,consumption:2,inj:1,inj:2\n2025-03-01T00:00:00Z,0.5,9,1,2\n"
    )
    snapshot = dataclasses.replace(
        _make_snapshot(),
        injection_name=None,
        column_mapping={"consumers": {"Alice": "consumption:1"}, "injection": ["inj:1", "inj:2"]},
    )
    monkeypatch.setattr(dispatcher, "_snapshot_generation", AsyncMock(return_value=snapshot))
    algorithm = MagicMock()
    algorithm.return_value.run = AsyncMock(return_value=AlgorithmResult())
    monkeypatch.setattr(
        "algorithms.registry.registry.implementation", MagicMock(return_value=algorithm)
    )

    await dispatcher._make_handler(_make_meta())(FakeMsg(_make_event_bytes(generation_id=1)))

    save_failure.assert_not_awaited()
    raw = algorithm.return_value.run.await_args.args[1]
    assert raw.consumer_names == ["Alice"]
    assert raw.C.tolist() == [[0.5]]
    assert raw.VA.tolist() == [[3]]


# ---------------------------------------------------------------------------
# Input too large to solve — deterministic, mark FAILED before the solver runs
# ---------------------------------------------------------------------------


async def test_handler_fails_an_oversized_input_without_running_the_algorithm(
    monkeypatch, patched_save, patched_storage
):
    """The upload route's count is approximate, so the parsed shape is re-checked.

    Two participants, one timestep past half the limit: the worker must refuse
    it before handing the matrices to a solver process.
    """
    save_success, save_failure = patched_save
    _download, delete = patched_storage
    timesteps = MAX_PROBLEM_CELLS // 2 + 1
    monkeypatch.setattr(
        dispatcher.data_loading,
        "load",
        MagicMock(
            return_value=AlgorithmRawData(
                C=np.zeros((2, timesteps)), VA=np.zeros((2, timesteps)), consumer_names=["a", "b"]
            )
        ),
    )
    monkeypatch.setattr(
        dispatcher,
        "_snapshot_generation",
        AsyncMock(return_value=_make_snapshot(generation_id=43)),
    )
    implementation = MagicMock(side_effect=AssertionError("the algorithm must not run"))
    monkeypatch.setattr("algorithms.registry.registry.implementation", implementation)

    handler = dispatcher._make_handler(_make_meta())
    msg = FakeMsg(_make_event_bytes(generation_id=43))

    await handler(msg)

    assert msg.acked is True
    assert msg.naked is False
    implementation.assert_not_called()
    save_success.assert_not_awaited()
    save_failure.assert_awaited_once()
    args, _kwargs = save_failure.await_args
    assert args[0] == 43
    assert args[1].startswith("problem_too_large:")
    assert f"2 participants x {timesteps} timesteps" in args[1]
    delete.assert_awaited_once_with(_TEST_STORAGE_KEY)


# ---------------------------------------------------------------------------
# Implementation missing — registry lookup raises KeyError
# ---------------------------------------------------------------------------


async def test_handler_calls_save_failure_when_implementation_missing(
    monkeypatch, patched_save, stub_io, patched_storage
):
    save_success, save_failure = patched_save
    _download, delete = patched_storage
    monkeypatch.setattr(
        dispatcher,
        "_snapshot_generation",
        AsyncMock(return_value=_make_snapshot(generation_id=7)),
    )

    def _missing(_name):
        raise KeyError("no impl")

    monkeypatch.setattr("algorithms.registry.registry.implementation", _missing)

    handler = dispatcher._make_handler(_make_meta("fake_algo_unloaded"))
    msg = FakeMsg(_make_event_bytes(generation_id=7))

    await handler(msg)

    assert msg.acked is True
    assert msg.naked is False
    save_success.assert_not_awaited()
    save_failure.assert_awaited_once()
    args, _kwargs = save_failure.await_args
    assert args[0] == 7
    assert args[1].startswith("implementation_missing:")
    delete.assert_awaited_once_with(_TEST_STORAGE_KEY)


# ---------------------------------------------------------------------------
# Invalid inputs — Pydantic ValidationError on the snapshot inputs
# ---------------------------------------------------------------------------


async def test_handler_calls_save_failure_when_inputs_fail_validation(
    monkeypatch, patched_save, stub_io, patched_storage
):
    save_success, save_failure = patched_save
    _download, delete = patched_storage
    bad_snapshot = _make_snapshot(inputs={"unknown_field": 1})
    monkeypatch.setattr(
        dispatcher,
        "_snapshot_generation",
        AsyncMock(return_value=bad_snapshot),
    )

    handler = dispatcher._make_handler(_make_meta())
    msg = FakeMsg(_make_event_bytes(generation_id=11))

    await handler(msg)

    assert msg.acked is True
    assert msg.naked is False
    save_success.assert_not_awaited()
    save_failure.assert_awaited_once()
    args, _kwargs = save_failure.await_args
    assert args[0] == 11
    assert args[1].startswith("invalid_inputs:")
    delete.assert_awaited_once_with(_TEST_STORAGE_KEY)


# ---------------------------------------------------------------------------
# DB unavailable during persist — TRANSIENT, nak for redelivery, NO DELETE
# ---------------------------------------------------------------------------


async def test_handler_naks_when_save_success_raises_db_error(
    monkeypatch, patched_save, stub_io, patched_storage
):
    save_success, save_failure = patched_save
    _download, delete = patched_storage
    save_success.side_effect = OperationalError("SELECT 1", {}, Exception("conn lost"))

    monkeypatch.setattr(
        dispatcher,
        "_snapshot_generation",
        AsyncMock(return_value=_make_snapshot(generation_id=99)),
    )
    monkeypatch.setattr(
        "algorithms.registry.registry.implementation",
        lambda name: _FakeAlgoSuccess,
    )

    handler = dispatcher._make_handler(_make_meta())
    msg = FakeMsg(_make_event_bytes(generation_id=99))

    await handler(msg)

    assert msg.naked is True
    assert msg.acked is False
    assert msg.nak_delay == dispatcher._NAK_RETRY_DELAY_SECONDS
    save_success.assert_awaited_once()
    save_failure.assert_not_awaited()
    # Critical: a NAK must not delete the file — redelivery will need it.
    delete.assert_not_awaited()


# ---------------------------------------------------------------------------
# DB unavailable during snapshot — caught by handler's catch-all,
# marked FAILED with "unhandled_worker_error", acked.
# ---------------------------------------------------------------------------


async def test_handler_acks_with_unhandled_error_when_snapshot_raises(
    monkeypatch, patched_save, patched_storage
):
    save_success, save_failure = patched_save
    _download, delete = patched_storage
    monkeypatch.setattr(
        dispatcher,
        "_snapshot_generation",
        AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("db down"))),
    )

    handler = dispatcher._make_handler(_make_meta())
    msg = FakeMsg(_make_event_bytes(generation_id=55))

    await handler(msg)

    assert msg.acked is True
    assert msg.naked is False
    save_success.assert_not_awaited()
    save_failure.assert_awaited_once_with(55, "unhandled_worker_error")
    # snapshot failed before we knew the key; the catch-all skips deletion.
    delete.assert_not_awaited()


# ---------------------------------------------------------------------------
# Happy path — success, ack, delete
# ---------------------------------------------------------------------------


async def test_handler_deletes_object_on_success(
    monkeypatch, patched_save, stub_io, patched_storage
):
    save_success, save_failure = patched_save
    _download, delete = patched_storage
    monkeypatch.setattr(
        dispatcher,
        "_snapshot_generation",
        AsyncMock(return_value=_make_snapshot(generation_id=33)),
    )
    monkeypatch.setattr(
        "algorithms.registry.registry.implementation",
        lambda name: _FakeAlgoSuccess,
    )

    handler = dispatcher._make_handler(_make_meta())
    msg = FakeMsg(_make_event_bytes(generation_id=33))

    await handler(msg)

    assert msg.acked is True
    assert msg.naked is False
    save_success.assert_awaited_once()
    save_failure.assert_not_awaited()
    delete.assert_awaited_once_with(_TEST_STORAGE_KEY)


# ---------------------------------------------------------------------------
# Storage object missing — deterministic, mark FAILED, ack
# ---------------------------------------------------------------------------


async def test_handler_marks_failed_when_storage_object_missing(
    monkeypatch, patched_save, patched_storage
):
    save_success, save_failure = patched_save
    download, delete = patched_storage
    download.side_effect = dispatcher.storage.ObjectNotFound("gone")

    monkeypatch.setattr(
        dispatcher,
        "_snapshot_generation",
        AsyncMock(return_value=_make_snapshot(generation_id=44)),
    )

    handler = dispatcher._make_handler(_make_meta())
    msg = FakeMsg(_make_event_bytes(generation_id=44))

    await handler(msg)

    assert msg.acked is True
    assert msg.naked is False
    save_success.assert_not_awaited()
    save_failure.assert_awaited_once_with(44, "storage_object_missing")
    # Object was already gone; the handler still calls delete only when the
    # snapshot reports a key. Here _process returns _Terminal(storage_key=None)
    # because the object is already absent, so no second delete attempt.
    delete.assert_not_awaited()


# ---------------------------------------------------------------------------
# Storage transient — NAK, NO DELETE
# ---------------------------------------------------------------------------


async def test_handler_naks_on_storage_transient_error(monkeypatch, patched_save, patched_storage):
    save_success, save_failure = patched_save
    download, delete = patched_storage
    download.side_effect = dispatcher.storage.TransientStorageError("storage 503")

    monkeypatch.setattr(
        dispatcher,
        "_snapshot_generation",
        AsyncMock(return_value=_make_snapshot(generation_id=77)),
    )

    handler = dispatcher._make_handler(_make_meta())
    msg = FakeMsg(_make_event_bytes(generation_id=77))

    await handler(msg)

    assert msg.naked is True
    assert msg.acked is False
    assert msg.nak_delay == dispatcher._NAK_RETRY_DELAY_SECONDS
    save_success.assert_not_awaited()
    save_failure.assert_not_awaited()
    # Critical: a NAK must not delete the file — redelivery will need it.
    delete.assert_not_awaited()
