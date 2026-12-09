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
work (inside background_wait(): the job, the manual recompute's stream, and every Celery task - see
_task_started) waits up to BACKGROUND_WAIT_SECONDS. Mirrors backend_java's common.AthleteRebuildLock.
"""

import contextvars
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager

from django.db import connection

from core.exceptions import ConflictError

logger = logging.getLogger(__name__)

REQUEST_WAIT_SECONDS = 5
BACKGROUND_WAIT_SECONDS = 30 * 60
_POLL_SECONDS = 0.25

BUSY_MESSAGE = "A threshold and TSS rebuild is running for this athlete. Try again once it finishes."

_background = contextvars.ContextVar("athlete_rebuild_lock_background", default=False)

# The attribute on a DB connection counting, per athlete, the session_lock()s it holds - kept on
# the connection, since that's the Postgres session the lock belongs to. A count, not a set:
# Postgres session locks stack, so a nested session_lock for the same athlete takes a second level
# and must leave the outer one's bookkeeping intact when it exits.
_SESSION_HELD_ATTR = "_cadence_rebuild_session_locks"


def _session_held() -> dict[str, int]:
    held = getattr(connection, _SESSION_HELD_ATTR, None)
    if held is None:
        held = {}
        setattr(connection, _SESSION_HELD_ATTR, held)
    return held


def _release_session_lock(athlete_id: str) -> None:
    """Gives back one level of the athlete's session lock on this connection. If the unlock fails,
    closes the connection rather than keep it: with its session still open (an aborted transaction
    makes the unlock fail too) the lock would stay held on it. Closing ends the session, and the
    lock with it; Django opens a new connection on next use. As backend_java's
    AthleteRebuildLock.release. Never raises - it runs in teardown."""
    held = _session_held()
    remaining = held.get(athlete_id, 0) - 1
    if remaining > 0:
        held[athlete_id] = remaining
    else:
        held.pop(athlete_id, None)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", [_key(athlete_id)])
    except Exception:
        logger.exception("Could not release the rebuild lock for athlete %s; closing the connection", athlete_id)
        # Closing ends every session lock this connection held, outer levels and other athletes'
        # included - so none may still be counted as held. The count lives on Django's connection
        # wrapper, which outlives close(); left in place, an outer session_lock would look held, and
        # acquire() outside a transaction would skip taking a lock that is gone.
        held.clear()
        try:
            connection.close()
        except Exception:
            logger.exception("Could not close the rebuild lock's connection")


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


# Celery task id -> the token its task_prerun set, for task_postrun to reset.
_task_tokens: dict[str, contextvars.Token[bool]] = {}


def _task_started(task_id: str | None = None, **_: object) -> None:
    """Celery task_prerun: every task is background work, so its lock waits are background-length
    - a 5s wait would fail an upload's or a batch's cascade the moment a merge's rebuild job was
    running (issue #648). Connected in AthletesConfig.ready, as backend_java treats anything
    outside a web request."""
    if task_id is not None:
        _task_tokens[task_id] = _background.set(True)


def _task_finished(task_id: str | None = None, **_: object) -> None:
    """Celery task_postrun."""
    token = _task_tokens.pop(task_id, None) if task_id is not None else None
    if token is not None:
        try:
            _background.reset(token)
        except ValueError:
            # Set in another context (shouldn't happen: prerun and postrun run on the task's
            # thread). Leave it rather than fail the task's teardown.
            logger.warning("Could not reset the rebuild lock's background wait for task %s", task_id)


def _wait_for(sql: str, athlete_id: str, wait_seconds: float | None = None) -> None:
    if wait_seconds is not None:
        wait = wait_seconds
    else:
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
    _wait_for("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", athlete_id)


@contextmanager
def session_lock(athlete_id: str, *, background: bool = True, wait_seconds: float | None = None) -> Iterator[None]:
    """Holds the athlete's rebuild lock for the block, outside any transaction - take, use and
    release it all on one thread, since a session lock belongs to the connection that took it.
    Waits as background work does, or as a request does with background=False - or exactly
    wait_seconds, when given."""
    if background:
        with background_wait():
            _wait_for("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", athlete_id, wait_seconds)
    else:
        _wait_for("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", athlete_id, wait_seconds)
    held = _session_held()
    held[athlete_id] = held.get(athlete_id, 0) + 1
    try:
        yield
    finally:
        _release_session_lock(athlete_id)


def wait_until_free(athlete_id: str) -> None:
    """Waits, as a request does, until no other rebuild holds the athlete's lock, without keeping
    it: takes it and lets go at once. For a streamed response to fail with a 409 before it starts,
    rather than mid-stream; the stream then takes the lock itself with session_lock()."""
    with session_lock(athlete_id, background=False):
        pass
