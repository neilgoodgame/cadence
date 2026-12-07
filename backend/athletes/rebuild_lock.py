"""Serializes every athlete-wide rewrite of one athlete's threshold ledgers and TSS ratings
(rebuild_history_stream/_from, recompute_tss_for_athlete/_from): the background ThresholdRebuildJob
a merge queues, Preferences' manual rebuilds, and the cascades unmerge, duplicate changes, source
swaps, threshold exclusions and uploads run inline. Two of these overlapping would race on the
ledger's delete-then-rewrite - and since a merge's rebuild moved into a minutes-long background job
(issue #648), overlaps are no longer rare.

A Postgres advisory lock keyed on the athlete. acquire() takes the transaction-scoped form, held
until the surrounding transaction commits or rolls back, so the next rebuild can't read the ledger
before this one's rewrite is visible; re-taking it in the same transaction is a no-op. Outside a
transaction (where autocommit would release it straight away) it raises, as Java's does, unless
the caller holds session_lock() for the athlete - which a rebuild that can't run in one
transaction, like the manual recompute's SSE stream, takes around it instead, on the same key. The
bulk re-rates (uploads/processing.py) are @transaction.atomic, so they always hold it.

A request waits REQUEST_WAIT_SECONDS, then fails with a 409 - waiting out a minutes-long rebuild
would hit CloudFront's timeout, and the request may hold row locks the rebuild needs. Background
work (inside background_wait(): the job, the manual recompute's stream) waits up to
BACKGROUND_WAIT_SECONDS. Mirrors backend_java's common.AthleteRebuildLock.
"""

import contextvars
import time
from collections.abc import Iterator
from contextlib import contextmanager

from django.db import connection

from core.exceptions import ConflictError

REQUEST_WAIT_SECONDS = 5
BACKGROUND_WAIT_SECONDS = 30 * 60
_POLL_SECONDS = 0.25

BUSY_MESSAGE = "A threshold and TSS rebuild is running for this athlete. Try again once it finishes."

_background = contextvars.ContextVar("athlete_rebuild_lock_background", default=False)

# The attribute on a DB connection naming the athletes whose session_lock() it holds - kept on the
# connection, since that's the Postgres session the lock belongs to.
_SESSION_HELD_ATTR = "_cadence_rebuild_session_locks"


def _session_held() -> set[str]:
    held = getattr(connection, _SESSION_HELD_ATTR, None)
    if held is None:
        held = set()
        setattr(connection, _SESSION_HELD_ATTR, held)
    return held


def _key(athlete_id: str) -> str:
    return f"threshold-rebuild:{athlete_id}"


@contextmanager
def background_wait() -> Iterator[None]:
    """Lock waits inside this block use BACKGROUND_WAIT_SECONDS."""
    token = _background.set(True)
    try:
        yield
    finally:
        _background.reset(token)


def _wait_for(sql: str, athlete_id: str) -> None:
    wait = BACKGROUND_WAIT_SECONDS if _background.get() else REQUEST_WAIT_SECONDS
    deadline = time.monotonic() + wait
    with connection.cursor() as cursor:
        while True:
            cursor.execute(sql, [_key(athlete_id)])
            if cursor.fetchone()[0]:
                return
            if time.monotonic() >= deadline:
                raise ConflictError(BUSY_MESSAGE)
            time.sleep(_POLL_SECONDS)


def acquire(athlete_id: str) -> None:
    """Takes the athlete's rebuild lock for the rest of the current transaction. See the module
    docstring for the wait and for what happens outside a transaction."""
    if not connection.in_atomic_block:
        if athlete_id in _session_held():
            return
        raise RuntimeError(
            "rebuild_lock.acquire needs a transaction (transaction.atomic) or the athlete's session_lock()."
        )
    _wait_for("SELECT pg_try_advisory_xact_lock(hashtext(%s))", athlete_id)


@contextmanager
def session_lock(athlete_id: str) -> Iterator[None]:
    """Holds the athlete's rebuild lock for the block, outside any transaction. Waits as background
    work does."""
    with background_wait():
        _wait_for("SELECT pg_try_advisory_lock(hashtext(%s))", athlete_id)
    _session_held().add(athlete_id)
    try:
        yield
    finally:
        _session_held().discard(athlete_id)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(hashtext(%s))", [_key(athlete_id)])
