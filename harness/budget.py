"""Per-invoice model limits and a shared monotonic deadline."""

import time

MAX_STEPS = 12
MAX_TOKENS = 30_000
MAX_COST_INR = 5
MAX_SECONDS = 90
ACTION_RESERVE_SECONDS = 8


class BudgetExceeded(RuntimeError):
    pass


class Budget:
    def __init__(self) -> None:
        self.started = time.monotonic()
        self.deadline = self.started + MAX_SECONDS
        self.steps = 0
        self.tokens = 0
        self.cost_inr = 0.0

    @property
    def read_deadline(self) -> float:
        return self.deadline - ACTION_RESERVE_SECONDS

    def remaining(self) -> float:
        return self.read_deadline - time.monotonic()

    def charge(self, tokens: int, cost_inr: float) -> None:
        self.steps += 1
        self.tokens += tokens
        self.cost_inr += cost_inr

    def check(self, tokens: int = 0, cost_inr: float = 0, *, model_call: bool = False) -> None:
        if (
            self.steps + model_call > MAX_STEPS
            or self.tokens + tokens > MAX_TOKENS
            or self.cost_inr + cost_inr > MAX_COST_INR
            or self.remaining() <= 0
        ):
            raise BudgetExceeded("invoice budget exhausted")

    def usage(self) -> dict:
        return {"steps": self.steps, "tokens": self.tokens, "cost_inr": self.cost_inr}
