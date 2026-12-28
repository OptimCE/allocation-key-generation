import numpy as np

from .consumer import Consumer
from .iteration import Iteration


def clean_shares(shares: np.ndarray) -> np.ndarray:
    """The solver's shares, without the tiny negative ones its rounding leaves.

    A participant's share is never negative, and crm-backend refuses a key that has one.
    """
    kept: np.ndarray = np.maximum(shares, 0.0)
    kept /= kept.sum()
    return kept


class Solution:
    """Output of a single call to the convex solver.

    Wraps the solver's return values so we can derive an ``Iteration``
    from them and chain solver calls across iterations of the key.
    """

    def __init__(
        self,
        status: str,
        VAP: np.ndarray,
        VA: np.ndarray,
        C: np.ndarray,
        VAPA: np.ndarray,
        E: np.ndarray,
    ) -> None:
        self.status = status
        self.VAP = VAP
        self.VA = VA
        self.C = C
        self.VAPA = VAPA
        self.E = E

    def to_iteration(
        self,
        allocation_iteration: float,
        money_committed: np.ndarray | None = None,
    ) -> Iteration:
        if money_committed is None:
            money_committed = np.zeros(len(self.C))

        vap_diag = clean_shares(self.VAP.diagonal())
        consumers = [
            Consumer(
                consumption=self.C[i],
                energy_allocated_percentage=float(vap_diag[i]),
                money_committed=float(money_committed[i]),
            )
            for i in range(self.C.shape[0])
        ]

        iteration = Iteration(consumers, self.VA)
        iteration.compute_consumers()
        iteration.energy_allocated_percentage = allocation_iteration
        iteration.compute_surplus_total()
        return iteration
