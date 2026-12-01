"""Keep tracks by the same artist (or from the same album) apart.

``space_out`` takes an already shuffled list and reorders it as little as
possible so that no key repeats within ``window`` positions. Items are only
ever delayed, never moved earlier than a blocked item would allow, and items
sharing a key keep their relative order.

This is a deliberate trade-off: the result is no longer a uniformly random
permutation. Callers should apply it only when the user asks for spacing.

When the rule cannot be met (for example one artist makes up most of the
tail of the list) the earliest waiting item is placed anyway, so every item is
always returned exactly once.
"""
from __future__ import annotations

import heapq
from collections import Counter, deque
from collections.abc import Callable, Hashable, Sequence
from typing import TypeVar

T = TypeVar("T")


def space_out(items: Sequence[T], key: Callable[[T], Hashable], window: int) -> list[T]:
    """Return ``items`` reordered so equal keys are at least ``window + 1`` apart.

    ``window`` is how many following positions may not reuse a key: with
    ``window=3``, an artist that plays at position 10 can next appear at 14.
    Runs in O(n * window * log n) time.
    """
    if window < 1:
        raise ValueError("window must be at least 1")

    result: list[T] = []
    recent: deque[Hashable] = deque()
    recent_counts: Counter[Hashable] = Counter()
    waiting: dict[Hashable, deque[tuple[int, T]]] = {}
    heads: list[tuple[int, int, Hashable]] = []  # (index of key's oldest waiting item, tiebreak, key)
    tiebreak = 0
    source = iter(enumerate(items))

    def place(item_key: Hashable, item: T) -> None:
        result.append(item)
        recent.append(item_key)
        recent_counts[item_key] += 1
        if len(recent) > window:
            recent_counts[recent.popleft()] -= 1

    def take_waiting(item_key: Hashable) -> T:
        nonlocal tiebreak
        queue = waiting[item_key]
        _, item = queue.popleft()
        if queue:
            tiebreak += 1
            heapq.heappush(heads, (queue[0][0], tiebreak, item_key))
        else:
            del waiting[item_key]
        return item

    while True:
        # 1. The oldest waiting item whose key is no longer blocked.
        blocked: list[tuple[int, int, Hashable]] = []
        chosen = None
        while heads:
            entry = heapq.heappop(heads)
            if recent_counts[entry[2]]:
                blocked.append(entry)
            else:
                chosen = entry
                break
        for entry in blocked:
            heapq.heappush(heads, entry)
        if chosen is not None:
            place(chosen[2], take_waiting(chosen[2]))
            continue

        # 2. Otherwise the next unseen item, setting aside any that are blocked.
        placed = False
        for index, item in source:
            item_key = key(item)
            if not recent_counts[item_key] and item_key not in waiting:
                place(item_key, item)
                placed = True
                break
            if item_key in waiting:
                waiting[item_key].append((index, item))
            else:
                waiting[item_key] = deque([(index, item)])
                tiebreak += 1
                heapq.heappush(heads, (index, tiebreak, item_key))
        if placed:
            continue

        # 3. Nothing left to read: place blocked items anyway, oldest first.
        if not heads:
            break
        _, _, item_key = heapq.heappop(heads)
        place(item_key, take_waiting(item_key))

    return result


def count_violations(items: Sequence[T], key: Callable[[T], Hashable], window: int) -> int:
    """Count positions whose key already appeared within the previous ``window`` items."""
    last_seen: dict[Hashable, int] = {}
    violations = 0
    for index, item in enumerate(items):
        item_key = key(item)
        previous = last_seen.get(item_key)
        if previous is not None and index - previous <= window:
            violations += 1
        last_seen[item_key] = index
    return violations
