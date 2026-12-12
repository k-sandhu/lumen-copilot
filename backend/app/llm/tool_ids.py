"""Deterministic turn identifiers shared by the gateway and stateless replay."""

from collections.abc import Sequence


def turn_ids(count: int, previous: set[str], current: Sequence[tuple[str, str]]) -> list[str]:
    """Keep provider IDs except duplicates, missing IDs and private web IDs."""
    used = set(previous)
    reserved = used | {key for key, _ in current if key}
    result = []
    for index, (key, name) in enumerate(current):
        if name == "web_search" or not key or key in used:
            key = f"call_{count}_{index}"
            while key in reserved:
                key += "_"
            reserved.add(key)
        used.add(key)
        result.append(key)
    return result
