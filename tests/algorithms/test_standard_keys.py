"""``standard_only``: nothing but keys the regulator calls standard, from both algorithms.

What a standard key is, is judged by crm-backend. These tests check the keys against the
constraints the worker reads from the same file (``shared.key_rules``), and compute them
again from the shares they report, as simulation-key does.
"""

import random

import numpy as np
import pytest

from algorithms.algorithms_implemented.brute_force.algorithm import BruteForceAlgorithm
from algorithms.algorithms_implemented.brute_force.inputs import BruteForceInput
from algorithms.algorithms_implemented.olagsa._impl.constant_shares import final_surplus
from algorithms.algorithms_implemented.olagsa.algorithm import OlagsaAlgorithm
from algorithms.algorithms_implemented.olagsa.inputs import OlagsaInput
from algorithms.base import (
    PRORATA_SHARE,
    AlgorithmRawData,
    AllocationKeyResult,
    KeyType,
    StandardKeys,
    injection_shares,
)
from shared import key_rules

_NAMES = ["EAN-A", "EAN-B", "EAN-C", "EAN-D"]
_RUNS = [
    pytest.param(BruteForceAlgorithm, BruteForceInput, id="brute_force"),
    pytest.param(OlagsaAlgorithm, OlagsaInput, id="olagsa"),
]


@pytest.fixture
def cwape() -> StandardKeys:
    rules = key_rules.standard_keys("BE-WAL-CWAPE")
    assert rules is not None
    return rules


@pytest.fixture(autouse=True)
def _seed() -> None:
    random.seed(0)
    np.random.seed(0)


@pytest.fixture
def raw_data() -> AlgorithmRawData:
    """Two days, meters that switch on and off, more production than demand at noon."""
    rng = np.random.default_rng(7)
    size = np.array([[0.4], [1.0], [1.6], [2.5]])
    consumption = rng.uniform(0.05, 0.6, size=(4, 192)) * size * (rng.random((4, 192)) < 0.7)
    hours = (np.arange(192) % 96) / 4
    production = np.clip(np.sin((hours - 6) / 12 * np.pi), 0, None) * 2.0
    return AlgorithmRawData(C=consumption, VA=np.tile(production, (4, 1)), consumer_names=_NAMES)


def _shares(key: AllocationKeyResult) -> list[list[float]]:
    return [[c.energy_allocated_percentage for c in it.consumers] for it in key.iterations]


def _type(shares: list[float]) -> KeyType:
    if all(share == PRORATA_SHARE for share in shares):
        return KeyType.PRORATA
    assert min(shares) >= 0  # no mix, no negative share
    assert sum(shares) == pytest.approx(1, abs=1e-6)
    return KeyType.EGALITARIAN if max(shares) - min(shares) <= 2e-4 else KeyType.SPECIFIC


def _simulate(key: AllocationKeyResult, raw: AlgorithmRawData) -> list[float]:
    """Each iteration's surplus, from what the key says alone (simulation-key's rules)."""
    left, carried, surpluses = np.array(raw.C, dtype=float), np.zeros(raw.C.shape[1]), []
    for iteration, shares in zip(key.iterations, _shares(key), strict=True):
        available = raw.VA[0] * iteration.energy_allocated_percentage + carried
        if _type(shares) is KeyType.PRORATA:
            total = left.sum(axis=0)
            weights = np.divide(left, total, out=np.zeros_like(left), where=total > 0)
        else:
            weights = np.array(shares)[:, None]
        received = np.minimum(left, weights * available)
        left, carried = left - received, available - received.sum(axis=0)
        surpluses.append(float(carried.sum()))
    return surpluses


@pytest.mark.parametrize(("algorithm", "inputs"), _RUNS)
@pytest.mark.parametrize("iterations", [1, 2, 3])
async def test_every_key_is_standard(algorithm, inputs, iterations, raw_data, cwape):
    result = await algorithm().run(inputs(iterations=iterations), raw_data, cwape)

    assert len(result.keys) == (3**iterations if algorithm is BruteForceAlgorithm else 1)
    for key in result.keys:
        stored = [it.energy_allocated_percentage for it in key.iterations]
        assert stored == [1.0, 0.0, 0.0][:iterations]
        assert injection_shares(stored) == [1.0] * iterations
        specific = [s for s in _shares(key) if _type(s) is KeyType.SPECIFIC]
        assert all(s == specific[0] for s in specific)


@pytest.mark.parametrize(("algorithm", "inputs"), _RUNS)
@pytest.mark.parametrize("standard", [True, False])
@pytest.mark.parametrize("iterations", [1, 2, 3])
async def test_a_key_simulated_on_the_same_data_leaves_the_surplus_it_announced(
    algorithm, inputs, standard, iterations, raw_data, cwape
):
    params = {} if algorithm is BruteForceAlgorithm else {"generations": 2, "population_size": 6}
    result = await algorithm().run(
        inputs(iterations=iterations, **params), raw_data, cwape if standard else None
    )

    assert result.keys
    for key in result.keys:
        announced = [it.surplus_total for it in key.iterations]
        assert _simulate(key, raw_data) == pytest.approx(announced, abs=1e-4)


@pytest.mark.parametrize("iterations", [2, 3])
async def test_olagsa_finds_shares_that_hold_over_the_iterations(iterations, raw_data, cwape):
    """Better than the best shares of a single iteration repeated, and than random ones."""
    production = raw_data.VA[0]
    [once] = (await OlagsaAlgorithm().run(OlagsaInput(iterations=1), raw_data, cwape)).keys
    [key] = (await OlagsaAlgorithm().run(OlagsaInput(iterations=iterations), raw_data, cwape)).keys

    found = key.iterations[-1].surplus_total
    repeated, _ = final_surplus(np.array(_shares(once)[0]), iterations, raw_data.C, production)
    assert found < repeated
    rng = np.random.default_rng(3)
    for shares in rng.dirichlet(np.ones(4), size=500):
        assert found <= final_surplus(shares, iterations, raw_data.C, production)[0] + 1e-9


@pytest.mark.parametrize("iterations", [1, 2, 3])
def test_the_slope_of_the_surplus_is_the_right_one(iterations, raw_data):
    shares = np.array([0.1, 0.2, 0.3, 0.4])
    _, slope = final_surplus(shares, iterations, raw_data.C, raw_data.VA[0])
    step = 1e-7
    for i in range(4):
        moved = [
            final_surplus(shares + np.eye(4)[i] * d, iterations, raw_data.C, raw_data.VA[0])[0]
            for d in (step, -step)
        ]
        assert slope[i] == pytest.approx((moved[0] - moved[1]) / (2 * step), rel=1e-4)


async def test_a_regulator_with_other_standard_keys_is_followed(raw_data):
    """Nothing here is the CWaPE's: other rules give other keys, without new code."""
    rules = StandardKeys(
        max_iterations=None,
        key_types=frozenset({KeyType.PRORATA}),
        full_injection=False,
        same_specific_shares=False,
    )
    result = await BruteForceAlgorithm().run(BruteForceInput(iterations=2), raw_data, rules)
    assert len(result.keys) == 11  # one per split of the injection
    assert {_type(s) for key in result.keys for s in _shares(key)} == {KeyType.PRORATA}

    with pytest.raises(ValueError, match="OLAGSA"):
        await OlagsaAlgorithm().run(OlagsaInput(iterations=2), raw_data, rules)
