"""``standard_only``: whose rules the worker gives to the algorithm, and when."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import OperationalError

from algorithms.base import AlgorithmResult, KeyGenerationInput, StandardKeys
from shared import key_rules
from tests.worker.test_dispatcher_failure_paths import (
    FakeMsg,
    _make_event_bytes,
    _make_meta,
    _make_snapshot,
    patched_save,
    patched_storage,
    stub_io,
)
from worker import dispatcher

__all__ = ["patched_save", "patched_storage", "stub_io"]  # fixtures

_CWAPE = "BE-WAL-CWAPE"


@pytest.fixture
def run(monkeypatch, patched_save, stub_io):
    """Handle one generation; returns the message and what the algorithm was given."""
    given: list[StandardKeys | None] = []

    class _Algo:
        async def run(self, inputs, raw_data, standard=None):
            given.append(standard)
            return AlgorithmResult()

    monkeypatch.setattr("algorithms.registry.registry.implementation", lambda name: _Algo)

    async def handle(inputs, regulator):
        read = AsyncMock(
            **{"side_effect" if isinstance(regulator, Exception) else "return_value": regulator}
        )
        monkeypatch.setattr(dispatcher.CRMRepository, "get_regulator", read)
        snapshot = AsyncMock(return_value=_make_snapshot(inputs=inputs))
        monkeypatch.setattr(dispatcher, "_snapshot_generation", snapshot)
        meta = _make_meta().model_copy(update={"input_schema": KeyGenerationInput})
        msg = FakeMsg(_make_event_bytes(1))
        await dispatcher._make_handler(meta)(msg)
        return msg, given

    return handle


async def test_the_algorithm_gets_the_rules_of_the_communitys_regulator(run):
    msg, given = await run({"iterations": 2, "standard_only": True}, _CWAPE)
    assert msg.acked
    assert given == [key_rules.standard_keys(_CWAPE)]
    assert given[0] is not None


@pytest.mark.parametrize(
    ("standard_only", "regulator"), [(False, _CWAPE), (True, "BE-BRU-BRUGEL"), (True, "")]
)
async def test_every_key_is_generated_without_the_option_or_without_rules(
    run, standard_only, regulator
):
    _msg, given = await run({"iterations": 2, "standard_only": standard_only}, regulator)
    assert given == [None]


async def test_more_iterations_than_a_standard_key_may_have_is_refused(
    run, monkeypatch, patched_save
):
    _save_success, save_failure = patched_save
    rules = StandardKeys(1, frozenset(), full_injection=True, same_specific_shares=True)
    monkeypatch.setattr(dispatcher.key_rules, "standard_keys", lambda regulator: rules)
    msg, given = await run({"iterations": 2}, "SOME")
    assert msg.acked
    assert given == []
    assert save_failure.await_args.args[1].startswith("too_many_iterations: 2")


async def test_an_unreachable_crm_is_tried_again(run, patched_save):
    _save_success, save_failure = patched_save
    msg, given = await run({"iterations": 2}, OperationalError("SELECT", {}, Exception("down")))
    assert msg.naked
    assert given == []
    save_failure.assert_not_awaited()
