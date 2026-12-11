"""Time-ordered row ids (UUIDv7, RFC 9562) for tables whose reads need "newest".

A random uuid4 primary key is a fine identity but a useless ORDER BY
tie-break: two rows sharing a ``created_at`` (second-resolution on SQLite;
transaction-start ``now()`` on Postgres) sort by coin flip (#439). A UUIDv7
leads with the Unix millisecond, so ``ORDER BY created_at, id`` follows
insertion order on a tie.

Within one process the sequence is **strictly increasing**: RFC 9562 §6.2
method 1 — the 12 ``rand_a`` bits are a counter that advances whenever the
clock has not (same millisecond, a coarse OS clock, or a clock step back),
carrying into the timestamp field on overflow. The remaining 62 bits are
random, so ids from different processes never collide. Both stores order them
like the generator: Postgres compares ``uuid`` bytewise and the SQLite
fallback stores the fixed-width lowercase hex string.
"""

from __future__ import annotations

import os
import threading
import time
import uuid

_COUNTER_BITS = 12
_RAND_B_MASK = (1 << 62) - 1

_lock = threading.Lock()
# (unix_ms << 12) | counter of the last id handed out; 0 before the first.
_last = 0


def uuid7() -> uuid.UUID:
    """A new UUIDv7, strictly greater than every earlier one from this process."""
    global _last
    with _lock:
        candidate = (time.time_ns() // 1_000_000) << _COUNTER_BITS
        if candidate <= _last:
            candidate = _last + 1
        _last = candidate
    unix_ms = candidate >> _COUNTER_BITS
    counter = candidate & ((1 << _COUNTER_BITS) - 1)
    rand_b = int.from_bytes(os.urandom(8), "big") & _RAND_B_MASK
    value = (
        (unix_ms & ((1 << 48) - 1)) << 80
        | 0x7 << 76  # version 7
        | counter << 64
        | 0b10 << 62  # RFC 9562 variant
        | rand_b
    )
    return uuid.UUID(int=value)


__all__ = ["uuid7"]
