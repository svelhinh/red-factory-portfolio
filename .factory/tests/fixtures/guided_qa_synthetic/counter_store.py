from __future__ import annotations


class CounterStore:
    """Minimal store for generic guided QA tests (not TaskStore)."""

    def __init__(self) -> None:
        self._value = 0

    def increment(self) -> str:
        self._value += 1
        return str(self._value)

    def read(self) -> str:
        return str(self._value)
