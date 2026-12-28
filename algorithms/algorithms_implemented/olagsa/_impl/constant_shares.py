"""One vector of fixed shares, repeated at every iteration.

The key a regulator such as the CWaPE calls standard: every iteration hands out all there is
left, and a fixed specific key keeps its percentages. There is no split of the injection to
search for, so no genetic algorithm: only the shares are left to optimise.

``WarmStartSolver`` finds the best shares of a single iteration. Repeating them hands out
again what the first pass left, which the solver does not see, and the problem is no longer
convex. So its answer is a starting point, and a gradient descent takes it from there.
"""

from __future__ import annotations

import numpy as np

from .consumer import Consumer
from .iteration import Iteration
from .key import Key
from .solution import clean_shares
from .warm_start_solver import WarmStartSolver

_STEPS = 100
_FIRST_STEP = 0.1  # length of a step, in shares (1 = the whole injection)
_PATIENCE = 5  # steps without progress before going back to the best shares, twice as slow


def solve_constant_shares(
    solver: WarmStartSolver, num_iterations: int, C: np.ndarray, VA: np.ndarray
) -> Key:
    """The best key found; without iterations when the solver finds no optimum."""
    solution = solver.solve(VA, C)
    if solution.status != "optimal":
        return Key([])
    shares = clean_shares(solution.VAP.diagonal())
    return _apply(_descend(shares, num_iterations, C, VA[0]), num_iterations, C, VA)


def final_surplus(
    shares: np.ndarray, num_iterations: int, C: np.ndarray, profile: np.ndarray
) -> tuple[float, np.ndarray]:
    """What is left after the last iteration, and how it changes with each share.

    Over the iterations a participant receives ``min(consumption, share * offered)``, with
    ``offered`` everything handed out so far: the production, then what each iteration
    leaves to the next.
    """
    offered = profile
    offered_slope = np.zeros_like(C)  # of ``offered``, by share
    for index in range(num_iterations):
        received = np.minimum(C, shares[:, None] * offered)
        surplus = profile - received.sum(axis=0)
        # Only those who can still take more respond to a larger share.
        open_ = received < C
        received_slope = open_ * offered + (shares @ open_) * offered_slope
        if index < num_iterations - 1:
            offered = offered + surplus
            offered_slope = offered_slope - received_slope
    return float(surplus.sum()), -received_slope.sum(axis=1)


def _descend(
    shares: np.ndarray, num_iterations: int, C: np.ndarray, profile: np.ndarray
) -> np.ndarray:
    best, best_surplus = shares, np.inf
    step, stalled = _FIRST_STEP, 0
    for _ in range(_STEPS):
        surplus, slope = final_surplus(shares, num_iterations, C, profile)
        if surplus < best_surplus:
            best, best_surplus, stalled = shares, surplus, 0
        else:
            stalled += 1
            if stalled == _PATIENCE:
                shares, step, stalled = best, step / 2, 0
                _, slope = final_surplus(shares, num_iterations, C, profile)
        # The shares add up to 1: only what sets them apart counts.
        direction = slope - slope.mean()
        length = np.linalg.norm(direction)
        if length == 0:
            break
        shares = _nearest_shares(shares - step * direction / length)
    return best


def _nearest_shares(point: np.ndarray) -> np.ndarray:
    """The closest point whose coordinates are positive and add up to 1."""
    descending = np.sort(point)[::-1]
    excess = (np.cumsum(descending) - 1) / np.arange(1, len(point) + 1)
    nearest: np.ndarray = np.maximum(point - excess[descending > excess][-1], 0.0)
    return nearest


def _apply(shares: np.ndarray, num_iterations: int, C: np.ndarray, VA: np.ndarray) -> Key:
    """The key these shares make when each iteration hands out all that is left."""
    iterations: list[Iteration] = []
    consumption, available = C, VA
    for index in range(num_iterations):
        consumers = [
            Consumer(consumption=row, energy_allocated_percentage=float(share))
            for row, share in zip(consumption, shares, strict=True)
        ]
        iteration = Iteration(consumers, available)
        iteration.energy_allocated_percentage = 1.0 if index == 0 else 0.0
        iteration.compute_consumers()
        iteration.compute_surplus_total()
        iterations.append(iteration)
        consumption = np.array([c.residual_volume for c in consumers])
        available = np.tile(np.sum([c.surplus for c in consumers], axis=0), (len(C), 1))
    return Key(iterations)
