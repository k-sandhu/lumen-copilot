"""Distributed execution leases, monotonic fencing tokens, and cancellation state machine.

Implements ADR-0038 §3 and Issue #1066 AC-3 / AC-N:
- Replaces process-local mutex authority with a distributed lease & strictly
  monotonic fencing token allocated via conditional compare-and-set.
- Enforces the persisted cancellation state machine:
  ``ACTIVE -> CANCEL_REQUESTED -> TERMINATION_PENDING -> TERMINATED -> CLEANUP_CONFIRMED``.
- Prevents stale workers with expired leases or superseded fence tokens from
  publishing results, writing artifacts, advancing runs, or deleting newer Pods.
- Prevents stale workers from resuming sessions whose generation has been killed.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Protocol
from uuid import UUID


class FenceError(RuntimeError):
    """Base error for distributed lease, fencing, and cancellation violations."""

    def __init__(self, message: str, *, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


class StaleFenceError(FenceError):
    """A worker attempted a side effect with an expired lease or superseded fence token."""


class LeaseHeldError(FenceError):
    """Another active worker already holds an unexpired lease for this execution."""


class SessionKilledError(FenceError):
    """The session or generation was closed/killed and cannot be resumed."""


class InvalidCancellationTransitionError(FenceError):
    """An illegal compare-and-set transition was attempted on the cancellation state machine."""


class CancellationState(StrEnum):
    """Persisted cancellation lifecycle states (ADR-0038 §3)."""

    ACTIVE = "ACTIVE"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    TERMINATION_PENDING = "TERMINATION_PENDING"
    TERMINATED = "TERMINATED"
    CLEANUP_CONFIRMED = "CLEANUP_CONFIRMED"


ALLOWED_CANCELLATION_TRANSITIONS: dict[CancellationState, frozenset[CancellationState]] = {
    CancellationState.ACTIVE: frozenset({CancellationState.CANCEL_REQUESTED}),
    CancellationState.CANCEL_REQUESTED: frozenset({CancellationState.TERMINATION_PENDING}),
    CancellationState.TERMINATION_PENDING: frozenset({CancellationState.TERMINATED}),
    CancellationState.TERMINATED: frozenset({CancellationState.CLEANUP_CONFIRMED}),
    CancellationState.CLEANUP_CONFIRMED: frozenset(),
}


@dataclass(frozen=True, slots=True)
class LeaseKey:
    """Tenant/execution lease identity for a single sandbox execution."""

    session_id: UUID
    generation: int
    execution_id: UUID


@dataclass(frozen=True, slots=True)
class ExecutionLease:
    """Immutable snapshot of a fenced distributed execution lease."""

    key: LeaseKey
    fence_token: int
    owner_id: str
    pod_name: str
    pod_uid: str | None
    expires_at: float
    state: CancellationState = CancellationState.ACTIVE
    completed: bool = False
    result_published: bool = False

    def is_expired(self, now: float) -> bool:
        return now >= self.expires_at


class LeaseStore(Protocol):
    """Durable conditional-CAS store contract for multi-replica sandbox leases."""

    def now(self) -> float: ...

    def acquire(
        self,
        session_id: UUID,
        generation: int,
        execution_id: UUID,
        *,
        owner_id: str,
        pod_name_factory: Callable[[int], str],
        ttl_seconds: float,
        now: float | None = None,
    ) -> ExecutionLease: ...

    def bind_pod_uid(
        self,
        lease: ExecutionLease,
        pod_uid: str,
        *,
        now: float | None = None,
    ) -> ExecutionLease: ...

    def renew(
        self,
        lease: ExecutionLease,
        ttl_seconds: float,
        *,
        now: float | None = None,
    ) -> ExecutionLease: ...

    def assert_active_fence(
        self,
        lease: ExecutionLease,
        *,
        allow_cancelling: bool = False,
        now: float | None = None,
    ) -> ExecutionLease: ...

    def publish_result(
        self,
        lease: ExecutionLease,
        result: dict[str, object],
        *,
        now: float | None = None,
    ) -> ExecutionLease: ...

    def get_published_result(
        self,
        session_id: UUID,
        generation: int,
        execution_id: UUID,
    ) -> dict[str, object] | None: ...

    def request_cancel(
        self,
        session_id: UUID,
        generation: int,
        execution_id: UUID,
        *,
        now: float | None = None,
    ) -> ExecutionLease | None: ...

    def transition_state(
        self,
        session_id: UUID,
        generation: int,
        execution_id: UUID,
        target_state: CancellationState,
        *,
        fence_token: int,
        owner_id: str | None = None,
        now: float | None = None,
    ) -> ExecutionLease: ...

    def adopt_expired(
        self,
        session_id: UUID,
        generation: int,
        execution_id: UUID,
        *,
        new_owner_id: str,
        ttl_seconds: float,
        now: float | None = None,
    ) -> ExecutionLease | None: ...

    def mark_session_closed(self, session_id: UUID, generation: int | None = None) -> int: ...

    def is_session_closed(self, session_id: UUID, generation: int) -> bool: ...

    def get_lease(
        self,
        session_id: UUID,
        generation: int,
        execution_id: UUID,
    ) -> ExecutionLease | None: ...

    def list_leases(self) -> tuple[ExecutionLease, ...]: ...

    def mark_quarantined(
        self,
        session_id: UUID,
        generation: int,
        execution_id: UUID,
        reason: str,
    ) -> None: ...

    def quarantined_leases(self) -> dict[LeaseKey, str]: ...


class InMemoryLeaseStore:
    """Thread-safe CAS lease store for offline multi-replica testing and single-process runs.

    Production multi-replica deployments back the same :class:`LeaseStore` contract with
    transactional PostgreSQL conditional updates (ADR-0038 §3). All invariants—monotonic
    fencing, expiry checks, split-brain rejection, and CAS cancellation transitions—are
    enforced atomically under the store lock here.
    """

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic
        self._leases: dict[LeaseKey, ExecutionLease] = {}
        self._key_fence_counter: dict[LeaseKey, int] = {}
        self._session_fence_counter: dict[UUID, int] = {}
        self._results: dict[LeaseKey, dict[str, object]] = {}
        # Maps session_id -> highest killed generation (None means permanently closed).
        self._closed_sessions: dict[UUID, int | None] = {}
        self._quarantined: dict[LeaseKey, str] = {}

    def now(self) -> float:
        return self._clock()

    def _now(self, now: float | None) -> float:
        return self._clock() if now is None else now

    def _is_closed_unlocked(self, session_id: UUID, generation: int) -> bool:
        if session_id not in self._closed_sessions:
            return False
        closed_gen = self._closed_sessions[session_id]
        return closed_gen is None or generation <= closed_gen

    def _next_fence_unlocked(self, key: LeaseKey) -> int:
        prev_key = self._key_fence_counter.get(key, 0)
        prev_session = self._session_fence_counter.get(key.session_id, 0)
        token = max(prev_key, prev_session) + 1
        self._key_fence_counter[key] = token
        self._session_fence_counter[key.session_id] = token
        return token

    def acquire(
        self,
        session_id: UUID,
        generation: int,
        execution_id: UUID,
        *,
        owner_id: str,
        pod_name_factory: Callable[[int], str],
        ttl_seconds: float,
        now: float | None = None,
    ) -> ExecutionLease:
        if ttl_seconds <= 0:
            raise FenceError("lease TTL must be positive", status_code=422)
        if not owner_id.strip():
            raise FenceError("lease owner_id must be non-empty", status_code=422)
        key = LeaseKey(session_id, generation, execution_id)
        ts = self._now(now)
        with self._lock:
            if self._is_closed_unlocked(session_id, generation):
                raise SessionKilledError(
                    f"session {session_id} generation {generation} was killed and cannot be resumed"
                )
            existing = self._leases.get(key)
            if existing is not None:
                if existing.state != CancellationState.ACTIVE:
                    raise StaleFenceError(
                        f"execution {execution_id} is in cancellation state {existing.state}"
                    )
                if existing.completed:
                    raise StaleFenceError(f"execution {execution_id} already completed")
                if not existing.is_expired(ts):
                    raise LeaseHeldError(
                        f"execution {execution_id} lease is actively held by {existing.owner_id!r}"
                    )
            fence = self._next_fence_unlocked(key)
            pod_name = pod_name_factory(fence)
            lease = ExecutionLease(
                key=key,
                fence_token=fence,
                owner_id=owner_id,
                pod_name=pod_name,
                pod_uid=None,
                expires_at=ts + ttl_seconds,
                state=CancellationState.ACTIVE,
                completed=False,
                result_published=False,
            )
            self._leases[key] = lease
            return lease

    def _validate_owner_unlocked(
        self,
        lease: ExecutionLease,
        *,
        allow_cancelling: bool,
        ts: float,
    ) -> ExecutionLease:
        if self._is_closed_unlocked(lease.key.session_id, lease.key.generation) and not (
            allow_cancelling
        ):
            raise SessionKilledError(
                f"session {lease.key.session_id} generation {lease.key.generation} was killed"
            )
        current = self._leases.get(lease.key)
        if current is None:
            raise StaleFenceError(f"lease for execution {lease.key.execution_id} no longer exists")
        if current.fence_token != lease.fence_token or current.owner_id != lease.owner_id:
            raise StaleFenceError(
                f"stale fencing token {lease.fence_token} "
                f"(current is {current.fence_token} owned by {current.owner_id!r})"
            )
        if current.is_expired(ts):
            raise StaleFenceError(
                f"execution lease expired for fence {lease.fence_token} "
                f"(expired at {current.expires_at}, now {ts})"
            )
        if not allow_cancelling and current.state != CancellationState.ACTIVE:
            raise StaleFenceError(
                f"execution {lease.key.execution_id} is cancelled ({current.state}); "
                "side effects and publication are blocked"
            )
        return current

    def bind_pod_uid(
        self,
        lease: ExecutionLease,
        pod_uid: str,
        *,
        now: float | None = None,
    ) -> ExecutionLease:
        if not pod_uid.strip():
            raise FenceError("pod_uid must be non-empty", status_code=500)
        ts = self._now(now)
        with self._lock:
            current = self._validate_owner_unlocked(lease, allow_cancelling=True, ts=ts)
            if current.pod_uid is not None and current.pod_uid != pod_uid:
                raise StaleFenceError(
                    f"pod UID mismatch for fence {lease.fence_token}: "
                    f"expected {current.pod_uid!r}, got {pod_uid!r}"
                )
            updated = replace(current, pod_uid=pod_uid)
            self._leases[lease.key] = updated
            return updated

    def renew(
        self,
        lease: ExecutionLease,
        ttl_seconds: float,
        *,
        now: float | None = None,
    ) -> ExecutionLease:
        if ttl_seconds <= 0:
            raise FenceError("lease TTL must be positive", status_code=422)
        ts = self._now(now)
        with self._lock:
            current = self._validate_owner_unlocked(lease, allow_cancelling=False, ts=ts)
            updated = replace(current, expires_at=ts + ttl_seconds)
            self._leases[lease.key] = updated
            return updated

    def assert_active_fence(
        self,
        lease: ExecutionLease,
        *,
        allow_cancelling: bool = False,
        now: float | None = None,
    ) -> ExecutionLease:
        ts = self._now(now)
        with self._lock:
            return self._validate_owner_unlocked(
                lease, allow_cancelling=allow_cancelling, ts=ts
            )

    def publish_result(
        self,
        lease: ExecutionLease,
        result: dict[str, object],
        *,
        now: float | None = None,
    ) -> ExecutionLease:
        ts = self._now(now)
        with self._lock:
            current = self._validate_owner_unlocked(lease, allow_cancelling=False, ts=ts)
            if current.result_published:
                raise StaleFenceError(
                    f"result for execution {lease.key.execution_id} was already published"
                )
            self._results[lease.key] = dict(result)
            updated = replace(current, completed=True, result_published=True)
            self._leases[lease.key] = updated
            return updated

    def get_published_result(
        self,
        session_id: UUID,
        generation: int,
        execution_id: UUID,
    ) -> dict[str, object] | None:
        key = LeaseKey(session_id, generation, execution_id)
        with self._lock:
            result = self._results.get(key)
            return dict(result) if result is not None else None

    def request_cancel(
        self,
        session_id: UUID,
        generation: int,
        execution_id: UUID,
        *,
        now: float | None = None,
    ) -> ExecutionLease | None:
        del now
        key = LeaseKey(session_id, generation, execution_id)
        with self._lock:
            current = self._leases.get(key)
            if current is None:
                return None
            if current.state == CancellationState.ACTIVE:
                updated = replace(current, state=CancellationState.CANCEL_REQUESTED)
                self._leases[key] = updated
                return updated
            # Idempotent: repeated Stop attaches to the same execution (ADR-0038 §3).
            return current

    def transition_state(
        self,
        session_id: UUID,
        generation: int,
        execution_id: UUID,
        target_state: CancellationState,
        *,
        fence_token: int,
        owner_id: str | None = None,
        now: float | None = None,
    ) -> ExecutionLease:
        del now
        key = LeaseKey(session_id, generation, execution_id)
        with self._lock:
            current = self._leases.get(key)
            if current is None:
                raise StaleFenceError(f"lease for execution {execution_id} does not exist")
            if current.fence_token != fence_token:
                raise StaleFenceError(
                    f"cannot transition state with stale fence {fence_token} "
                    f"(current is {current.fence_token})"
                )
            if owner_id is not None and current.owner_id != owner_id:
                raise StaleFenceError(
                    f"owner {owner_id!r} cannot transition lease owned by {current.owner_id!r}"
                )
            if target_state == current.state:
                return current
            allowed = ALLOWED_CANCELLATION_TRANSITIONS.get(current.state, frozenset())
            if target_state not in allowed:
                raise InvalidCancellationTransitionError(
                    f"illegal cancellation transition: {current.state} -> {target_state}"
                )
            completed = current.completed or target_state == CancellationState.CLEANUP_CONFIRMED
            updated = replace(current, state=target_state, completed=completed)
            self._leases[key] = updated
            if target_state == CancellationState.CLEANUP_CONFIRMED:
                self._quarantined.pop(key, None)
            return updated

    def adopt_expired(
        self,
        session_id: UUID,
        generation: int,
        execution_id: UUID,
        *,
        new_owner_id: str,
        ttl_seconds: float,
        now: float | None = None,
    ) -> ExecutionLease | None:
        if ttl_seconds <= 0:
            raise FenceError("lease TTL must be positive", status_code=422)
        key = LeaseKey(session_id, generation, execution_id)
        ts = self._now(now)
        with self._lock:
            current = self._leases.get(key)
            if current is None:
                return None
            if current.state == CancellationState.CLEANUP_CONFIRMED:
                return None
            # Adoption is permitted when the lease has expired OR cancellation is in progress.
            if not current.is_expired(ts) and current.state == CancellationState.ACTIVE:
                return None
            fence = self._next_fence_unlocked(key)
            next_state = (
                CancellationState.CANCEL_REQUESTED
                if current.state == CancellationState.ACTIVE
                else current.state
            )
            adopted = replace(
                current,
                fence_token=fence,
                owner_id=new_owner_id,
                expires_at=ts + ttl_seconds,
                state=next_state,
            )
            self._leases[key] = adopted
            return adopted

    def mark_session_closed(self, session_id: UUID, generation: int | None = None) -> int:
        with self._lock:
            prev = self._closed_sessions.get(session_id)
            if generation is None:
                self._closed_sessions[session_id] = None
            elif prev is not None or session_id not in self._closed_sessions:
                self._closed_sessions[session_id] = max(prev or 0, generation)
            # Advance the session fence counter so any stale worker is strictly below.
            next_fence = self._session_fence_counter.get(session_id, 0) + 1
            self._session_fence_counter[session_id] = next_fence
            return next_fence

    def is_session_closed(self, session_id: UUID, generation: int) -> bool:
        with self._lock:
            return self._is_closed_unlocked(session_id, generation)

    def get_lease(
        self,
        session_id: UUID,
        generation: int,
        execution_id: UUID,
    ) -> ExecutionLease | None:
        key = LeaseKey(session_id, generation, execution_id)
        with self._lock:
            return self._leases.get(key)

    def list_leases(self) -> tuple[ExecutionLease, ...]:
        with self._lock:
            return tuple(self._leases.values())

    def mark_quarantined(
        self,
        session_id: UUID,
        generation: int,
        execution_id: UUID,
        reason: str,
    ) -> None:
        key = LeaseKey(session_id, generation, execution_id)
        with self._lock:
            self._quarantined[key] = reason

    def quarantined_leases(self) -> dict[LeaseKey, str]:
        with self._lock:
            return dict(self._quarantined)
