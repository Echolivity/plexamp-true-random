"""Unbiased playlist randomization primitives."""
from __future__ import annotations

import secrets
from collections.abc import Callable, Sequence
from typing import TypeVar

T = TypeVar("T")
RandBelow = Callable[[int], int]


def secure_randbelow(upper: int) -> int:
    """Return a cryptographically strong integer in range(0, upper)."""
    if upper <= 0:
        raise ValueError("upper must be greater than zero")
    return secrets.randbelow(upper)


def fisher_yates(items: Sequence[T], randbelow: RandBelow = secure_randbelow) -> list[T]:
    """Return a uniformly shuffled copy using Fisher-Yates.

    The supplied randbelow function must return an unbiased integer in [0, n).
    The input sequence is never modified.
    """
    result = list(items)
    for index in range(len(result) - 1, 0, -1):
        other = randbelow(index + 1)
        if not 0 <= other <= index:
            raise ValueError(
                f"randbelow({index + 1}) returned out-of-range value {other}"
            )
        result[index], result[other] = result[other], result[index]
    return result
