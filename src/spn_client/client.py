"""A hardened client for archive.org's availability and Save Page Now (SPN2) APIs.

Extracted from a citation-verification pipeline where this logic was built and
incident-tested against real archive.org behavior — process-wide rate pacing
with a circuit breaker, dual-mode (anonymous + S3-key-authenticated) capture
submission with async job-status polling, and an outcome vocabulary that
distinguishes "we asked archive.org" from "archive.org confirmed it archived
this." Every non-obvious behavior below is a direct response to a dated,
measured incident, not a speculative design.

References (see also this package's README, which links the same sources
plus the upstream issues this project has filed/commented on):
  - Wayback Availability API: https://archive.org/help/wayback_api.php
  - SPN2 Public API docs (Google Doc, not linked from the page above):
    https://docs.google.com/document/d/1Nsv52MvSjbLb2PCpHlat0gkzw0EvtSgpKHu4mk0MnrA
  - Internet Archive's own official Go SPN client, cross-checked against the
    design here: https://github.com/internetarchive/gospn
"""

import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any, Literal, TypedDict

import requests

from spn_client import _redact as redact
from spn_client._http import DEFAULT_HEADERS
from spn_client._shared_state import SharedState

log = logging.getLogger(__name__)


class CheckResult(TypedDict, total=False):
    """Return shape of :func:`check`. ``url`` and ``archived`` are always
    present; every other key is conditional on which branch was taken — see
    :func:`check`'s own docstring for exactly when each applies. Modeled as
    one permissive ``TypedDict`` rather than a discriminated union: the
    branches share most of their fields (the four ``snapshot_*`` keys) and a
    union would mostly duplicate this shape four times for little real
    safety gain over `total=False`."""

    url: str
    archived: bool | None
    is_archive_url: bool
    snapshot_url: str
    snapshot_ts: str
    snapshot_age_days: int | None
    snapshot_stale: bool
    snapshot_status: str
    snapshot_is_error_capture: bool
    found_via: str
    snapshot_is_revisit: bool
    cdx_error: str
    rate_limited: bool
    error: str


class SubmitResult(TypedDict, total=False):
    """Return shape of :func:`submit`. ``url``/``submitted``/``job_id``/
    ``archived`` are always present; the rest are conditional — see
    :func:`submit`'s docstring."""

    url: str
    submitted: bool
    job_id: str | None
    archived: bool
    snapshot_url: str
    snapshot_ts: str
    snapshot_age_days: int | None
    snapshot_stale: bool
    outcome_unknown: bool
    rate_limited: bool
    error: str
    error_summary: str
    error_code: str | None
    retry_category: str | None


JobState = Literal["success", "pending", "failed", "not_checked", "unknown"]


class JobStatusResult(TypedDict, total=False):
    """Return shape of :func:`check_job_status`. ``job_id``/``state`` are
    always present; the rest are conditional on ``state`` — see that
    function's docstring for exactly which fields go with which state."""

    job_id: str | None
    state: JobState
    reason: str | None
    snapshot_url: str
    snapshot_ts: str
    snapshot_age_days: int | None
    snapshot_stale: bool
    snapshot_status: str
    snapshot_is_error_capture: bool
    screenshot_url: str | None
    duration_seconds: float | None
    resources: list[str] | None
    outlinks: dict[str, str] | None
    error_code: str | None
    retry_category: str | None
    raw_error: str


class SnapshotState(TypedDict):
    """The four fields ``check()``, ``submit()`` and ``check_job_status()``
    all report the same way — see ``_snapshot_state``."""

    snapshot_url: str
    snapshot_ts: str
    snapshot_age_days: int | None
    snapshot_stale: bool


class CaptureCapacityResult(TypedDict):
    """Return shape of :func:`capture_capacity` — every key is always
    present (unlike the other results here), which is why this one is a
    plain, non-``total=False`` TypedDict."""

    available: int | None
    processing: int | None
    daily_captures: int | None
    daily_captures_limit: int | None
    daily_exhausted: bool
    known: bool
    reason: str | None


class SystemStatusResult(TypedDict):
    """Return shape of :func:`system_status` — every key always present."""

    ok: bool | None
    status: str
    recent_captures: int | None
    busiest_queue: tuple[str, int] | None
    known: bool
    reason: str | None


_AVAILABILITY_API = "https://archive.org/wayback/available"
_CDX_API = "https://web.archive.org/cdx/search/cdx"
_SAVE_API = "https://web.archive.org/save"
_SAVE_STATUS_API = "https://web.archive.org/save/status"
_SAVE_USER_STATUS_API = "https://web.archive.org/save/status/user"
_SAVE_SYSTEM_STATUS_API = "https://web.archive.org/save/status/system"

#: Fallback staleness threshold (days) used only when a caller does not pass
#: its own ``stale_days``. Callers with an actual staleness policy should
#: always pass one explicitly — this exists so ``check()``/``submit()``/
#: ``check_job_status()`` have *a* number to compare against rather than
#: raising when none is given.
DEFAULT_STALE_DAYS = 30

# Matches a Wayback Machine snapshot URL and captures its embedded timestamp:
#   https://web.archive.org/web/20250101000000/https://example.com/...
_ARCHIVE_URL_RE = re.compile(
    r"https?://web\.archive\.org/web/(\d{4,14})(?:[a-z_]*)?/", re.IGNORECASE
)


#: What a run actually established about archiving a URL, as opposed to what
#: it *asked* for. The distinction is the whole point of this vocabulary: it
#: is tempting to record only ``submitted: True`` and report "submitted for
#: archiving", which a reader reasonably finishes as "so it is archived".
#: Nothing establishes that on its own. A capture archive.org silently
#: dropped looks exactly like one it completed.
#:
#: ``ARCHIVED`` is the only value that asserts a snapshot exists, and it is
#: only ever set alongside a ``snapshot_url`` that came back from archive.org.
ARCHIVE_SUBMITTED = "submitted"  # accepted; outcome not established (see below)
ARCHIVE_ARCHIVED = "archived"  # a snapshot URL came back — this one is real
ARCHIVE_PENDING = "pending"  # job accepted, capture still running at report time
ARCHIVE_CAPTURE_FAILED = "capture_failed"  # accepted, then the capture failed
ARCHIVE_SUBMIT_FAILED = "submit_failed"  # archive.org refused the request itself
ARCHIVE_NOT_ATTEMPTED = "not_attempted"  # we never asked; the reason is recorded

#: Human-readable phrasing for each outcome, for report output. Kept here so
#: two different renderers cannot drift into describing the same state two
#: different ways.
ARCHIVE_OUTCOME_LABELS = {
    ARCHIVE_SUBMITTED: "submitted; capture outcome not established",
    ARCHIVE_ARCHIVED: "archived",
    ARCHIVE_PENDING: "submitted; capture still pending",
    ARCHIVE_CAPTURE_FAILED: "capture failed",
    ARCHIVE_SUBMIT_FAILED: "submission failed",
    ARCHIVE_NOT_ATTEMPTED: "not submitted",
}


def _age_days_from_timestamp(ts: str) -> int | None:
    """Days since a Wayback timestamp (YYYYMMDD...), or None if unparseable."""
    if len(ts) >= 8:
        try:
            snap_dt = datetime.strptime(ts[:8], "%Y%m%d").replace(tzinfo=timezone.utc)
            return (datetime.now(timezone.utc) - snap_dt).days
        except ValueError:
            pass
    return None


# archive.org throttles the availability API at IP level with a long window, not
# per-second. Measured 2026-08-12: 12 consecutive requests all returned 429 —
# including the first — and it was still 429 after a 45s cooldown at one request
# every 6 seconds. A pipeline with no pacing and no backoff at all ended up with
# an archive thread that had been dead for at least two runs: 49 resolved items,
# 0 archived, ~49 rate-limited.
#
# (Re-probed 2026-08-15: six back-to-back lookups all returned 200. The throttle
# is episodic, so the guard has to be always-on rather than tuned to one window.)
#
# Two mechanisms, because one is not enough:
#   * a process-wide minimum interval between calls, serialised on a lock. If
#     callers run this from a thread pool, without this the pool's width
#     decides the request rate.
#   * retry with backoff that honours Retry-After, and a circuit breaker: once
#     archive.org has said 429 repeatedly, further calls in the same run are
#     skipped rather than spending the run's time collecting more 429s.
#
# Every piece of state below is process-wide, and that is the whole design
# constraint: ``check()`` may be called from several worker threads at once.
# Two consequences the first version of this code got wrong, both of which
# silently disabled the protection they were meant to provide:
#
#   * **Per-thread backoff is not backoff.** Sleeping inside the failing thread
#     leaves the other workers hammering archive.org at the full pace. A 429 has
#     to move a clock every thread waits on, so the *process* slows down.
#   * **"Consecutive" is not well defined across interleaved threads.** Resetting
#     a shared counter on success let one worker's 200 erase four other workers'
#     refusals, so a run being throttled 4-in-5 would never trip the breaker —
#     precisely the case it exists for. The count is now a per-run budget that
#     only moves up.
_MIN_INTERVAL_SECONDS = 3.0
_MAX_ATTEMPTS = 3
_BACKOFF_BASE_SECONDS = 5.0

# archive.org's SPN2 API docs (fetched 2026-09-13) document explicit capture
# limits distinct from the availability API's own (undocumented, empirically
# worse — see above) throttle: "Max captures/minute: 7 (authenticated), 3
# (anonymous)". _MIN_INTERVAL_SECONDS (20/min) is not conservative enough for
# either tier on its own, so a capture request additionally requires this
# wider interval — layered on the same shared clock, not a second one, so a
# submit() still backs off every other call in flight the same way a 429
# anywhere else does.
_ANONYMOUS_SUBMIT_INTERVAL_SECONDS = 20.0  # 3/min
_AUTHENTICATED_SUBMIT_INTERVAL_SECONDS = 60.0 / 7  # 7/min

#: Refused *lookups* tolerated in a run before we stop asking. Counted once per
#: lookup, not once per attempt, so the number means what it says: the
#: ``_MAX_ATTEMPTS`` retries inside one lookup are a single refusal. (Counting
#: attempts made this trip after two lookups rather than five.)
_CIRCUIT_TRIP_AFTER = 5

#: Refused *connections* tolerated in a run before we stop asking. A refused
#: connect now ends its call at once (no retry), so each refused call is one
#: refused connection. Kept on a counter of its own: a 429 says archive.org is
#: pacing us, a refused connect says it has stopped accepting this address for
#: a while, and the run should stop sooner in the second case. DNS failures and
#: timeouts are not counted; they are not refusals. The same count is also fed
#: to the machine-wide breaker (``_note_connection_refused``).
#:
#: Reverses an earlier rule that refused connections never counted. Measured
#: 2026-11-11: five consecutive ``/save`` submissions 8.5 s apart all landed
#: inside one refusal window, each waiting out its backoff and then failing,
#: with nothing to stop the run.
_REFUSED_TRIP_AFTER = 3

#: Queue depth at which archive.org counts as busy rather than merely up.
#: Measured healthy 2026-09-06 with every one of its thirteen capture queues
#: at zero, so any sustained backlog is worth telling the caller about — it
#: is the difference between "your submission failed" and "everyone's did".
_BUSY_QUEUE_DEPTH = 50

_pace_lock = threading.Lock()
_last_call_at = 0.0

#: Absolute ``time.monotonic()`` before which no thread may call. A 429 pushes
#: this forward, which is what makes the backoff process-wide.
_blocked_until = 0.0

#: Lookups this run that exhausted every attempt against a 429. Never reset on
#: success — see the note above on why "consecutive" cannot work here.
_rate_limited_lookups = 0

#: Calls this run whose every attempt was refused at TCP. See ``_REFUSED_TRIP_AFTER``.
_refused_calls = 0

#: Requests this run sent to archive.org, by endpoint. See ``request_counts``.
_request_counts: dict[str, int] = {}

#: Longest prefix first: the user- and system-status URLs sit under the
#: job-status one, which sits under the capture one.
_ENDPOINT_LABELS = (
    (_SAVE_SYSTEM_STATUS_API, "system_status"),
    (_SAVE_USER_STATUS_API, "user_status"),
    (_SAVE_STATUS_API, "job_status"),
    (_SAVE_API, "save"),
    (_CDX_API, "cdx"),
    (_AVAILABILITY_API, "availability"),
)

#: The label for a request to anything else: a snapshot read, or whatever a
#: caller paces with ``pace()`` and fetches itself.
_CALLER_ENDPOINT = "caller"


#: Machine-wide state, see ``use_shared_state``. ``None`` until configured.
_shared: SharedState | None = None

#: Whether ``SPN_CLIENT_SHARED_STATE`` has been read. Read on first use rather
#: than at import, so a caller that sets it after importing still gets it.
_shared_configured = False

#: The environment variable that turns on machine-wide state for every process
#: that reads it, without code changes in each caller.
SHARED_STATE_ENV = "SPN_CLIENT_SHARED_STATE"

#: How long the machine-wide breaker stays open once tripped, before one
#: request is let through to see whether the throttle has ended. The same five
#: minutes content-intelligence waits before reopening its per-process breaker
#: (its #445), because archive.org's throttle is episodic: all 429s for a
#: while, then all 200s (2026-08-12 and 08-15 above).
_SHARED_BREAKER_COOLDOWN_SECONDS = 300.0

#: Refusals older than this no longer count toward tripping the machine-wide
#: breaker. The per-process count never decays because a process is one run;
#: the shared file outlives every run, so without a window five refusals
#: spread over a week would trip it. Half an hour is about one review run.
_SHARED_REFUSAL_WINDOW_SECONDS = 1800.0


def use_shared_state(path: str | os.PathLike[str] | None) -> None:
    """Share pacing, backoff and the circuit breaker with every process on
    this machine that names the same ``path``. ``None`` turns it off.

    Without it each process paces itself, so three at once ask archive.org
    three times as often, and each collects its own refusals before stopping.
    With it they take turns on one clock, a 429 backs all of them off, and the
    breaker trips after ``_CIRCUIT_TRIP_AFTER`` refusals among all of them.
    Setting ``SPN_CLIENT_SHARED_STATE`` to a path does the same for every
    process that has not called this.

    The machine-wide breaker closes on its own: after
    ``_SHARED_BREAKER_COOLDOWN_SECONDS`` requests resume at the usual pace, and
    a success closes it while a refusal opens it again at once. ``reset_rate_limit_state`` does
    not touch it: a run starting must not reopen what another run tripped.

    A file that cannot be opened is logged and ignored, leaving this process
    on its own state as before.
    """
    global _shared, _shared_configured
    _shared_configured = True
    if path is None:
        _shared = None
        return
    try:
        _shared = SharedState(path)
    except (sqlite3.Error, OSError) as exc:
        log.warning(
            "archive.org rate-limit state %s could not be opened (%s); "
            "pacing this process on its own",
            path,
            exc,
        )
        _shared = None


def _shared_state() -> SharedState | None:
    if not _shared_configured:
        use_shared_state(os.environ.get(SHARED_STATE_ENV) or None)
    return _shared


def _shared_call(method: str, *args: Any) -> Any:
    """Call ``method`` on the shared state, or do nothing without one.

    A file that fails mid-run (deleted, disk full, locked past the timeout)
    switches this process back to its own state rather than failing the call
    it was pacing: the request is still worth making, only less politely.
    """
    global _shared
    shared = _shared_state()
    if shared is None:
        return None
    try:
        return getattr(shared, method)(*args)
    except (sqlite3.Error, OSError) as exc:
        log.warning(
            "archive.org rate-limit state %s failed (%s); pacing this process "
            "on its own from now on",
            shared.path,
            exc,
        )
        _shared = None
        return None


def reset_rate_limit_state() -> None:
    """Clear the pacing clock, the backoff, and the circuit breaker.

    Call this at the start of every run. The state is process-wide, so without
    a reset a breaker tripped by one run would skip every archive.org call in
    the next run inside the same process — a silently degraded run whose
    submissions all report "skipped" for a limit that expired long ago.

    Only this process's state: the machine-wide state of ``use_shared_state``
    is left alone, because another process's run may be what tripped it.
    """
    global _last_call_at, _blocked_until, _rate_limited_lookups, _refused_calls
    with _pace_lock:
        _last_call_at = 0.0
        _blocked_until = 0.0
        _rate_limited_lookups = 0
        _refused_calls = 0
        _request_counts.clear()


def rate_limited_out() -> bool:
    """True once the circuit breaker has tripped for this run, or while the
    machine-wide breaker (``use_shared_state``) is open."""
    with _pace_lock:
        if _rate_limited_lookups >= _CIRCUIT_TRIP_AFTER:
            return True
        if _refused_calls >= _REFUSED_TRIP_AFTER:
            return True
    return bool(_shared_call("is_open"))


def _pace(min_interval: float | None = None) -> None:
    """Block until the shared clock allows another call.

    Waits for whichever is later: ``min_interval`` (default
    ``_MIN_INTERVAL_SECONDS``) since the last call, or the end of a backoff
    that a 429 imposed on every thread. Sleeping while holding the lock is
    deliberate — it is exactly what makes the interval process-wide instead
    of per-thread. The trade-off: ``_pace_lock`` is a full serialization
    point for every call this module makes, not just a guard around a few
    integer reads — two threads calling ``check()`` at once genuinely wait
    on each other here, by design, not by accident.

    A caller asking for a wider interval (``submit()``, per archive.org's
    documented per-minute capture limits) still moves the *one* shared clock
    forward by that wider amount, so a subsequent call from anywhere else
    — even one that would have been happy with the narrower default — waits
    out the same gap. Never the other way around: a call cannot shrink an
    interval another call already committed the clock to.
    """
    global _last_call_at
    if min_interval is None:
        min_interval = _MIN_INTERVAL_SECONDS
    with _pace_lock:
        now = time.monotonic()
        target = max(_last_call_at + min_interval, _blocked_until)
        if target > now:
            time.sleep(target - now)
        # Then a slot on the machine-wide clock, if there is one. Reserved
        # after the local wait, so the slot is claimed when this thread is
        # really ready; the other threads of this process queue on the lock.
        shared_wait = _shared_call("reserve", min_interval)
        if shared_wait:
            time.sleep(shared_wait)
        _last_call_at = time.monotonic()


#: How long every caller backs off after archive.org refuses a connection.
#:
#: archive.org also throttles below HTTP: web.archive.org stops accepting TCP
#: connections from an address for a while, with no 429 first. Measured in
#: content-intelligence on 2026-11-10, in three archive passes from one machine:
#: windows of 1m52s (CDX lookups) and 2m09s (job status and /save), during which
#: archive.org's availability API on the same address kept answering 200, and
#: shorter ones on the later passes. A refused connection now ends its call with
#: no retry, so this hold is the wait before the next call. Sixty seconds covers
#: a two-minute window's first knock; the machine-wide breaker's longer cooldown
#: (``_REFUSED_COOLDOWN_SECONDS``) covers the rest. It goes through
#: ``_note_rate_limited``, so every thread and, with shared state, every process
#: waits it out together.
_REFUSED_BACKOFF_SECONDS = 60.0

#: How long the machine-wide breaker stays open after refused connections trip
#: it. The 5-minute 429 cooldown assumes a throttle that clears on its own in
#: minutes; a refused connect is archive.org closing the address, and third-party
#: reports (archivarix.com, Feb 2026) describe a one-hour firewall block after
#: repeated requests past 429s. Unverified against archive.org's own statement,
#: which gives no duration. An hour errs toward the side the caller is asking for.
_REFUSED_COOLDOWN_SECONDS = 3600.0


def _connect_refused(exc: BaseException) -> bool:
    """True when the request never reached archive.org: its TCP connect was refused.

    That is the one transport failure that is safe to retry for a capture: no
    byte of the request was sent, so no capture can have started. A dropped
    connection or a read timeout is not that, and stays unretried in
    ``_paced_submit``. ``requests`` wraps the refusal several layers deep
    (``ConnectionError`` -> ``MaxRetryError`` -> ``NewConnectionError`` ->
    ``ConnectionRefusedError``), so the chain is walked through ``args``,
    ``reason``, ``__cause__`` and ``__context__``.
    """
    seen: set[int] = set()
    stack: list[Any] = [exc]
    while stack:
        cur = stack.pop()
        if not isinstance(cur, BaseException) or id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, ConnectionRefusedError):
            return True
        stack.extend(a for a in cur.args if isinstance(a, BaseException))
        stack.extend(
            e
            for e in (getattr(cur, "reason", None), cur.__cause__, cur.__context__)
            if e is not None
        )
    return False


def _endpoint_label(url: str) -> str:
    for prefix, label in _ENDPOINT_LABELS:
        if url == prefix or url.startswith((prefix + "/", prefix + "?")):
            return label
    return _CALLER_ENDPOINT


def _count_request(endpoint: str) -> None:
    """Count one request about to be sent. Every attempt is one: a 429 and a
    refused connection are requests archive.org received."""
    with _pace_lock:
        _request_counts[endpoint] = _request_counts.get(endpoint, 0) + 1
    _shared_call("count_request", endpoint)


def request_counts(
    machine_wide: bool = False, day: str | None = None
) -> dict[str, int]:
    """How many requests went to archive.org, by endpoint.

    Keys are ``availability``, ``cdx``, ``save``, ``job_status``,
    ``user_status``, ``system_status`` and ``caller`` (anything else: a
    snapshot read through ``paced_get()``, or a request the caller paced with
    ``pace()``). An endpoint nothing was sent to is absent. Each attempt is
    counted, so a lookup that drew three 429s is three. A call the breaker
    skipped sent nothing and counts nothing.

    By default, this process since ``reset_rate_limit_state()``: one run.
    ``machine_wide=True`` reads the shared file instead (``use_shared_state``):
    every process on the machine, for ``day`` (``YYYY-MM-DD``, UTC; today by
    default). That is the number archive.org sees from this address, which no
    single run can know. ``{}`` when shared state is off.
    """
    if machine_wide:
        return dict(_shared_call("request_counts", day) or {})
    with _pace_lock:
        return dict(_request_counts)


def _note_rate_limited(retry_after: float) -> None:
    """Back every thread off after a 429 or a refused connection, not just the one that hit it."""
    global _blocked_until
    with _pace_lock:
        _blocked_until = max(_blocked_until, time.monotonic() + retry_after)
    _shared_call("note_rate_limited", retry_after)


def _note_lookup_refused() -> None:
    """Count one lookup that never got past a 429."""
    global _rate_limited_lookups
    with _pace_lock:
        _rate_limited_lookups += 1
    _shared_call(
        "note_refused",
        _CIRCUIT_TRIP_AFTER,
        _SHARED_REFUSAL_WINDOW_SECONDS,
        _SHARED_BREAKER_COOLDOWN_SECONDS,
    )


def _note_refused_call() -> None:
    """Count one call (lookup or submission) whose every attempt was refused at TCP.

    Per-process, like the 429 count it sits beside. The machine-wide breaker is
    fed separately by ``_note_connection_refused``.
    """
    global _refused_calls
    with _pace_lock:
        _refused_calls += 1


def _note_connection_refused() -> None:
    """Everything a refused TCP connect does, in one place.

    Holds every thread and, with shared state, every process for
    ``_REFUSED_BACKOFF_SECONDS``; counts the call toward this run's refusal
    breaker; and counts it toward the machine-wide breaker with the long refused
    cooldown, so a second process does not walk into the same firewall block.

    Shared-breaker refusals and 429s sit in one table and share one threshold,
    as they did before this change. Only the cooldown differs: a trip caused by
    a refused connect holds the breaker for ``_REFUSED_COOLDOWN_SECONDS``. A
    trip from 429s alone still uses the 5-minute cooldown, and a refused trip
    extends an open breaker but never shortens one.
    """
    _note_rate_limited(_REFUSED_BACKOFF_SECONDS)
    _note_refused_call()
    _shared_call(
        "note_refused",
        _REFUSED_TRIP_AFTER,
        _SHARED_REFUSAL_WINDOW_SECONDS,
        _REFUSED_COOLDOWN_SECONDS,
    )


def _note_answered() -> None:
    """archive.org answered without a 429: closes a half-open shared breaker."""
    _shared_call("note_success")


def _retry_after_seconds(resp: requests.Response | None, attempt: int) -> float:
    """Seconds to wait before retrying, preferring the server's own answer."""
    header = resp.headers.get("Retry-After") if resp is not None else None
    if header:
        try:
            return min(float(header), 60.0)
        except (TypeError, ValueError):
            pass
    return _BACKOFF_BASE_SECONDS * (2**attempt)


def _paced_get(
    endpoint: str,
    timeout: float,
    params: dict[str, str | list[str]] | None = None,
    headers: dict[str, str] | None = None,
    attempts: int | None = None,
) -> requests.Response:
    """GET an archive.org endpoint with pacing, backoff, and a circuit breaker.

    Raises the last exception if every attempt fails, so the caller's existing
    error handling is unchanged.

    ``attempts`` (default ``_MAX_ATTEMPTS``) exists for the CDX lookup, the one
    request here that is slow rather than merely throttled. Measured 2026-09-28,
    seven exact-URL CDX queries (the ``limit=-1`` and date-range forms): four
    answered, in 15.6s, 33.4s, 40.7s and 51.7s, and three timed out (30s once,
    45s twice). Three attempts of that is minutes of wall clock spent waiting on
    a lookup that only ever backs up a first answer already in hand.
    A 429 is still noted and still counts toward the breaker with one attempt;
    what is given up is only the retry.

    There is no local sleep between attempts: a 429 pushes the shared clock out
    and the wait then happens in the next ``_pace()``, which every thread goes
    through. That is the difference between the process backing off and one
    thread backing off while seven others keep the pressure on.

    Endpoint-agnostic on purpose. The availability API and the Save Page Now
    job-status API are the same host, the same IP-level throttle, and the same
    consequence for ignoring it, so they share one pacing clock and one breaker
    budget rather than each getting its own. Two schemes would each be pacing
    against half the real request rate, which is how you end up rate-limited by
    a system that believes it is being polite.
    """
    last_exc = None
    rate_limited = False
    endpoint_label = _endpoint_label(endpoint)
    for attempt in range(attempts or _MAX_ATTEMPTS):
        _pace()
        _count_request(endpoint_label)
        try:
            resp = requests.get(
                endpoint,
                params=params,
                timeout=timeout,
                headers=headers or DEFAULT_HEADERS,
            )
        except requests.exceptions.RequestException as exc:
            if _connect_refused(exc):
                # A refusal ends the call: archive.org has closed this address
                # for a while, and another try now is one more knock at the
                # firewall. Not a 429, so not a refused lookup for the 429 breaker.
                _note_connection_refused()
                raise
            last_exc = exc
            continue
        if resp.status_code == 429:
            rate_limited = True
            last_exc = requests.HTTPError(
                f"429 Client Error: Too Many Requests for url: {resp.url}",
                response=resp,
            )
            _note_rate_limited(_retry_after_seconds(resp, attempt))
            continue
        _note_answered()
        resp.raise_for_status()
        return resp
    # One refused lookup, however many attempts it took to establish that.
    if rate_limited:
        _note_lookup_refused()
    assert last_exc is not None, "loop always sets last_exc before falling through"
    raise last_exc


def pace(min_interval: float | None = None) -> None:
    """Wait on the shared archive.org clock before a request of the caller's own.

    For a consumer that fetches archive.org itself, such as a snapshot read
    outside ``check()``. It sits on the same process-wide clock (and, with
    ``use_shared_state``, the machine-wide one) as this module's own calls, so
    its requests count against the same per-IP budget. A 429 or refused
    connection the caller sees should be reported with ``paced_get()``, which
    feeds the breaker. Callers should check ``rate_limited_out()`` first.

    Counted as one ``caller`` request in ``request_counts()``: call it once
    per request actually sent.
    """
    _pace(min_interval)
    _count_request(_CALLER_ENDPOINT)


def paced_get(
    url: str,
    timeout: float,
    params: dict[str, str | list[str]] | None = None,
    headers: dict[str, str] | None = None,
) -> requests.Response:
    """GET any archive.org URL through the shared pacing, backoff and breaker.

    The same path ``check()`` uses: waits on the shared clock, retries with
    backoff on a 429, ends at once on a refused connection, and counts both
    toward the breaker.
    Raises as ``check()``'s own requests do: ``HTTPError`` for a non-2xx answer,
    the request exception for a transport failure. Callers handle those.
    """
    return _paced_get(url, timeout, params=params, headers=headers)


def note_outcome(
    status_code: int | None = None,
    exc: BaseException | None = None,
    retry_after: float | None = None,
) -> None:
    """Say what archive.org answered to a request the caller made itself.

    The other half of ``pace()``, for a caller that cannot use ``paced_get()``
    because its fetch has to go through something of its own (an SSRF guard,
    a page cache). Without this such a request is paced but invisible: its 429
    slows nobody down and its refused connection trips nothing.

    * ``status_code=429`` backs every caller off (``retry_after`` seconds, the
      response's ``Retry-After`` if the caller has it) and counts as one
      refused lookup. The caller made one attempt, so one 429 is one refusal.
    * ``exc`` that is a refused TCP connect does what a refused connect does
      anywhere else here (``_note_connection_refused``).
    * Any other status is an answer and closes a half-open shared breaker.
    * Any other exception (timeout, DNS, a dropped connection) says nothing
      about archive.org's willingness and is ignored.
    """
    if exc is not None:
        if _connect_refused(exc):
            _note_connection_refused()
        return
    if status_code == 429:
        _note_rate_limited(
            _BACKOFF_BASE_SECONDS if retry_after is None else retry_after
        )
        _note_lookup_refused()
    elif status_code is not None:
        _note_answered()


def breaker_reason() -> str | None:
    """Why ``rate_limited_out()`` is true, or ``None`` when it is not.

    ``"connection_refused"`` (this run's refused connects), ``"rate_limited"``
    (this run's 429s) or ``"machine_wide"`` (the shared breaker is open: some
    process on this machine tripped it). A caller that reopens the breaker
    after a cooldown with ``reset_rate_limit_state()`` should not do so for
    ``"connection_refused"``: that is the signal to stay away for a long time.
    """
    with _pace_lock:
        if _refused_calls >= _REFUSED_TRIP_AFTER:
            return "connection_refused"
        if _rate_limited_lookups >= _CIRCUIT_TRIP_AFTER:
            return "rate_limited"
    return "machine_wide" if _shared_call("is_open") else None


def default_shared_state_path() -> str:
    """The per-user file every project on this machine can agree on.

    ``use_shared_state`` only makes a machine polite if every process names
    the same file, and two projects choosing their own paths share nothing.
    ``use_shared_state(default_shared_state_path())`` is the one-line opt-in.
    Nothing is created by asking; ``use_shared_state`` creates the directory.

    ``%LOCALAPPDATA%`` on Windows, ``$XDG_CACHE_HOME`` or ``~/.cache``
    elsewhere (macOS included: one rule is easier to find than a third
    location). platformdirs does this properly; it is one path, and this
    package's only dependency is ``requests``, so it is not worth a second.
    """
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(
            os.path.expanduser("~"), "AppData", "Local"
        )
    else:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.join(
            os.path.expanduser("~"), ".cache"
        )
    return os.path.join(base, "spn-client", "rate-limit.sqlite")


def _get_availability(url: str, timeout: float) -> requests.Response:
    """GET the availability API through the shared pacing/backoff/breaker path."""
    return _paced_get(_AVAILABILITY_API, timeout, params={"url": url})


#: CDX fields asked for. ``original`` is the URL as archived (it can differ from
#: the one asked about by scheme or case), ``mimetype`` is what tells a
#: ``warc/revisit`` record apart from a real capture, and ``digest`` is how a
#: revisit is tied back to the capture whose content it points at.
_CDX_FIELDS = "timestamp,original,mimetype,statuscode,digest"


def _cdx_captures(
    url: str, timeout: float, **extra: str | list[str]
) -> list[dict[str, str]]:
    """Rows the CDX index holds for ``url``, as dicts. Empty for no captures.

    "No captures" is a ``200`` with the body ``[]`` (observed 2026-09-28 for a
    ``.invalid`` address), so an empty body and a header-only answer are treated
    the same way rather than as errors. Raises ``requests`` exceptions and
    ``ValueError`` (a body that is not JSON); the caller decides what those mean.
    """
    params: dict[str, str | list[str]] = {
        "url": url,
        "output": "json",
        "fl": _CDX_FIELDS,
        **extra,
    }
    resp = _paced_get(_CDX_API, timeout, params=params, attempts=1)
    if not resp.text.strip():
        return []
    data = resp.json()
    if not isinstance(data, list) or len(data) < 2:
        return []
    header, *rows = data
    return [dict(zip(header, row)) for row in rows if isinstance(row, list)]


#: How many of the newest CDX rows are considered, and how many revisit records
#: among them are chased. Each revisit costs up to two more paced requests.
_CDX_LOOKBACK = 10
_MAX_REVISITS_RESOLVED = 2


def _newest_usable_capture(
    url: str, rows: list[dict[str, str]], newer_than: str, timeout: float
) -> tuple[dict[str, str], str, bool] | None:
    """``(row, status, is_revisit)`` for the newest usable capture, or None."""
    chased = 0
    for row in sorted(rows, key=lambda r: r.get("timestamp", ""), reverse=True):
        ts = row.get("timestamp", "")
        # Fixed-width digits, so string order is time order. Equal is "nothing
        # newer": the availability answer already had it.
        if not ts or ts <= newer_than:
            return None
        status = row.get("statuscode", "")
        if not (row.get("mimetype") == "warc/revisit" or status == "-"):
            if status.startswith("2"):
                return row, status, False
            continue
        if chased >= _MAX_REVISITS_RESOLVED:
            continue
        chased += 1
        digest = row.get("digest")
        pointed_at = (
            _cdx_captures(
                url,
                timeout,
                limit="1",
                filter=["statuscode:200", f"digest:{digest}"],
            )
            if digest
            else []
        )
        if pointed_at:
            return row, pointed_at[0].get("statuscode", "200"), True
        if _replay_is_ok(row.get("original") or url, ts, timeout):
            return row, "200", True
    return None


def _replay_is_ok(original: str, ts: str, timeout: float) -> bool:
    """True when replaying this exact capture answers 200. The replay repeats
    the captured status, so a revisit of a block page or a 404 does not."""
    try:
        resp = _paced_get(
            f"https://web.archive.org/web/{ts}id_/{original}", timeout, attempts=1
        )
    except requests.exceptions.HTTPError as exc:
        if getattr(exc.response, "status_code", None) == 429:
            raise
        return False
    # A redirect to a different capture says nothing about this one.
    return resp.status_code == 200 and f"/web/{ts}" in str(resp.url)


def _apply_cdx_second_opinion(
    result: CheckResult, url: str, timeout: float, stale_days: int | None
) -> None:
    """Fold what CDX knows into an availability answer that may be wrong. See
    ``check()``'s ``cdx_fallback`` for why, and for the evidence.

    Only ever *promotes*: CDX replaces the availability answer when it holds a
    usable capture that is newer than that answer's, or any usable capture when
    that answer is a capture of an error response. Otherwise it is left exactly
    as it was. A failure lands in ``cdx_error`` and changes nothing else, so
    turning the fallback on cannot make a lookup that used to succeed fail.

    The newest rows are walked back from the latest, because the latest is not
    always the usable one: an origin that now refuses archive.org leaves a 403
    capture on top of a good one.

    "Usable" is the whole difficulty. A capture with status ``200`` is. A
    4xx/5xx capture is not, because ``check()``'s answer is "a usable copy
    exists". A ``warc/revisit`` record (status ``-``) is the case that motivated
    this: archive.org's dedup records "same bytes as before" as a pointer, and
    the pointer says nothing about *what* the bytes were. So a revisit is
    trusted only after a second lookup finds a ``200`` capture carrying the same
    digest, or, where this URL's index holds none, after its own replay answers
    ``200`` without redirecting to another capture.
    """
    if rate_limited_out():
        result["cdx_error"] = (
            "skipped: archive.org rate limit tripped earlier this run "
            "(no CDX lookup attempted)"
        )
        return
    current_is_error = bool(result.get("snapshot_is_error_capture"))
    newer_than = "" if current_is_error else result.get("snapshot_ts", "")
    try:
        rows = _cdx_captures(url, timeout, limit=f"-{_CDX_LOOKBACK}")
        latest = _newest_usable_capture(url, rows, newer_than, timeout)
        if latest is None:
            return
        row, status, revisit = latest
        ts = row["timestamp"]
    except requests.exceptions.RequestException as exc:
        err = redact.redact_url_keys(str(exc))
        log.debug("Wayback CDX lookup failed for %s: %s", url, err)
        result["cdx_error"] = err
        return
    except ValueError as exc:
        # As in check(): the decoder's own complaint sends a reader hunting for a
        # parser bug that is really an error page.
        log.debug("Wayback CDX returned non-JSON for %s: %s", url, exc)
        result["cdx_error"] = (
            "archive.org returned a non-JSON response from the CDX API"
        )
        return

    # The availability answer's per-snapshot fields describe a snapshot this one
    # replaces; none of them may survive into the promoted result.
    result.pop("snapshot_status", None)
    result.pop("snapshot_is_error_capture", None)
    original = row.get("original") or url
    result.update(
        _snapshot_state(f"https://web.archive.org/web/{ts}/{original}", ts, stale_days)
    )
    result["archived"] = True
    result["found_via"] = "cdx"
    result["snapshot_status"] = str(status)
    result["snapshot_is_error_capture"] = False
    if revisit:
        result["snapshot_is_revisit"] = True


def _paced_submit(
    method: str, endpoint: str, timeout: float, min_interval: float, **kwargs: Any
) -> requests.Response:
    """POST/GET a capture request with pacing, the shared circuit breaker, and
    retry — but only for a *confirmed* refusal, not an ambiguous one.

    ``submit()`` used to skip pacing and the breaker entirely: it fired
    straight at the capture endpoint with no clock and no backoff, and a 429
    here never fed back into the same breaker every other call respects. A
    caller submitting many URLs (doc-crawler's batch loop, for one) could
    exceed archive.org's documented capture-per-minute limit with nothing to
    stop it, and the breaker meant to catch exactly this never saw it happen.

    Deliberately narrower than ``_paced_get``: a plain request exception
    (``Timeout``/``ConnectionError``) is NOT retried here and propagates
    immediately, because that failure mode is ambiguous — the request may
    have reached archive.org and started a capture before the connection
    dropped, and retrying would risk a second, duplicate capture for a
    request that may have already succeeded. That is exactly the case
    ``submit()``'s own ``outcome_unknown`` field exists to describe rather
    than paper over. A 429 is different: archive.org's own response
    confirms nothing was created, so backing off and trying again is safe.
    A refused connect (``_connect_refused``) is not retried either. The request
    was never sent, so a retry could not duplicate a capture; but a refusal is
    archive.org closing the address, and another attempt is another knock at
    the firewall. It is counted and backs everyone off via
    ``_note_connection_refused``, then the call fails at once.
    """
    last_exc: Exception | None = None
    rate_limited = False
    for attempt in range(_MAX_ATTEMPTS):
        _pace(min_interval)
        _count_request(_endpoint_label(endpoint))
        try:
            resp = getattr(requests, method)(endpoint, timeout=timeout, **kwargs)
        except requests.exceptions.ConnectionError as exc:
            # A refused connect is the one transport failure that is not
            # ambiguous: nothing was sent. It is still not retried, because a
            # refusal is archive.org closing the address, not a blip to wait
            # out. Every other failure propagates, as before.
            if not _connect_refused(exc):
                raise
            _note_connection_refused()
            raise
        if resp.status_code == 429:
            rate_limited = True
            last_exc = requests.HTTPError(
                f"429 Client Error: Too Many Requests for url: {resp.url}",
                response=resp,
            )
            _note_rate_limited(_retry_after_seconds(resp, attempt))
            continue
        _note_answered()
        return resp
    # Only a 429 is a refusal the shared 429 breaker counts.
    if rate_limited:
        _note_lookup_refused()
    assert last_exc is not None, "loop always sets last_exc before falling through"
    raise last_exc


def _transport_failure_summary(exc: Exception, what: str) -> str:
    """One reader-facing sentence for an archive.org call that did not complete.

    The raw exception is for the log, not for whoever reads a report built on
    this. Left unfiltered it reaches the caller as
    ``HTTPSConnectionPool(host='web.archive.org', port=443): Max retries
    exceeded with url: /save/status/... (Caused by NewConnectionError(...
    [WinError 10061] ...))`` — observed verbatim in a real run 2026-09-06. That
    is a debugger's string in a message meant for someone deciding what to do
    next, and it invites them to debug the networking instead of telling them
    what it means for their submission.

    Callers keep the raw text under a separate key so nothing is lost.
    """
    if isinstance(exc, requests.exceptions.Timeout):
        return f"archive.org did not answer {what} within the timeout"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return (
            f"could not reach archive.org {what} — the connection was refused, "
            f"dropped, or the host did not resolve"
        )
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status:
        return f"archive.org answered HTTP {status} {what}"
    return f"the request to archive.org {what} failed"


def snapshot_raw_url(snapshot_url: str | None) -> str | None:
    """The ``id_`` form of a snapshot URL: the original captured bytes.

    ``https://web.archive.org/web/<ts>/<url>`` serves the capture with
    archive.org's own banner and its ``wombat.js`` URL-rewriting shim injected.
    Appending ``id_`` to the timestamp — ``/web/<ts>id_/<url>`` — serves what was
    actually captured, unmodified.

    That difference is what makes an archived copy checkable against the live
    page at all. Measured 2026-09-06 across three URLs, one of them archived a
    week earlier: the ``id_`` body was **byte-identical** to the live page
    (SHA-256 equal, 6639/10923/9569 bytes), while the ordinary form was nearly
    three times the size for the same document. Comparing the injected form
    would be comparing archive.org's chrome, and would report every page as
    divergent from itself.

    Returns ``None`` if ``snapshot_url`` is not a snapshot URL.
    """
    if not snapshot_url:
        return None
    m = _ARCHIVE_URL_RE.search(snapshot_url)
    if not m:
        return None
    # Replace the matched "/web/<ts><flags>/" with "/web/<ts>id_/".
    return (
        snapshot_url[: m.start()]
        + f"https://web.archive.org/web/{m.group(1)}id_/"
        + snapshot_url[m.end() :]
    )


def _snapshot_state(
    snapshot_url: str, ts: str, stale_days: int | None = None
) -> SnapshotState:
    """The four snapshot fields every caller reports, from a URL and timestamp.

    One implementation because ``check()``, ``submit()`` and
    ``check_job_status()`` all have to answer "how old is this snapshot, and
    is that too old" the same way. They previously could disagree because only
    one of them ever answered it; now that a submission can come back with a
    real snapshot, they share the arithmetic instead of risking that.
    """
    threshold = stale_days if stale_days is not None else DEFAULT_STALE_DAYS
    age = _age_days_from_timestamp(ts) if ts else None
    return {
        "snapshot_url": snapshot_url,
        "snapshot_ts": ts,
        "snapshot_age_days": age,
        "snapshot_stale": age is not None and age > threshold,
    }


def _validate_url(url: Any) -> None:
    """Raise a clear ``ValueError`` for a ``url`` that isn't one, rather than
    let a bad caller input surface many calls deep as a cryptic urllib3
    traceback (a ``None`` silently becomes the literal string ``"None"`` in
    an f-string-built request path) or a confusing non-JSON-response error
    that looks like an archive.org problem instead of a caller one.

    Deliberately minimal — this is a caller-input sanity check, not a
    security boundary. Modern ``http.client`` already rejects embedded
    CR/LF in a request line (post-CVE-2016-5699), so this isn't guarding
    against request smuggling; it's guarding against a confusing failure
    mode for an honest mistake.
    """
    if not isinstance(url, str) or not url:
        raise ValueError(f"url must be a non-empty string, got {url!r}")
    if not re.match(r"^https?://", url, re.IGNORECASE):
        raise ValueError(f"url must start with http:// or https://, got {url!r}")


def check(
    url: str,
    timeout: float = 10,
    stale_days: int | None = None,
    cdx_fallback: bool = False,
    cdx_timeout: float = 60,
) -> CheckResult:
    """Check if a URL has a Wayback Machine snapshot and how fresh it is.

    If ``url`` is itself a Wayback Machine snapshot link, it is recognized as
    already-archived: the snapshot date is read from the URL's embedded
    timestamp (no archive-of-an-archive lookup), and ``is_archive_url`` is set.
    Whether that archive link actually resolves is a separate question this
    function does not answer.

    **The availability API is a convenience wrapper, and its answer can be
    wrong in three documented or measured ways.** Only the first two are
    something ``cdx_fallback`` can help with:

    1. *It never returns a revisit record.* When archive.org captures a page
       whose bytes are unchanged, it stores a ``warc/revisit`` pointer (status
       ``-`` in CDX) instead of new bytes. The availability API skips those, so
       a page that has not changed cannot become fresh here however often it is
       captured. Measured 2026-09-28 for one NHTSA PDF: CDX lists the 2024-08-12
       capture (``application/pdf``, 200, digest ``DMH3E3XE…``) and a capture
       from 2026-09-27 20:42:13 UTC (``warc/revisit``, ``-``, the *same* digest,
       824 bytes) whose exact-timestamp URL answers ``200 application/pdf``,
       while this function's availability lookup returned only the 2024
       capture, flagged stale. A caller acting on "stale" re-submits it forever.
    2. *It can answer empty for URLs that have captures.* Reported 2026-09-24 in
       cyanheads/internet-archive-mcp-server#27: ``archived_snapshots: {}`` for
       nasa.gov, www.nasa.gov and wikipedia.org, while CDX listed a capture for
       nasa.gov. Also internetarchive/wayback#296 (2025-09-23): empty for the
       ``https://`` form of a URL where the scheme-less form answers. Neither
       reproduced when measured here on 2026-09-28 (nasa.gov answered
       normally), so treat them as episodic or URL-specific.
    3. *It lags fresh captures.* archive.org's help centre says "the Wayback
       Machine can sometimes experience delays in registering snapshots made
       using the Save Page Now tool", and that a page may show for "maybe a few
       hours or days" and then disappear for a while. Seen 2026-09-27: a capture
       was absent from this lookup 1h42m after it was made and present 5.5h
       after. CDX does **not** cure this: MKRWW/wortlaut's spec measured its
       index empty for the capture day right after a capture.

    ``cdx_fallback=True`` asks the CDX index for the newest capture whenever the
    availability answer is "not archived" or "stale", and uses it if it is newer
    and real (a ``200``, or a revisit whose digest matches a ``200`` capture).
    It never demotes an answer, and a failed CDX lookup is reported in
    ``cdx_error`` without changing the availability result.

    It is off by default because CDX is slow and unreliable, not merely
    throttled. Measured 2026-09-28: seven queries for URLs that have captures,
    of which four answered in 15.6s to 51.7s and three timed out; a further one
    answered ``503 Temporarily Offline`` after 5.9s. So it gets its own
    ``cdx_timeout``, one attempt (a
    timeout is not retried), and it is only consulted where the caller would
    otherwise act on a possibly-wrong "not archived"/"stale", which is exactly
    when a wrong answer costs a capture request.

    Returns a dict with:
      archived        bool | None  — True/False, or None on network error
      is_archive_url  bool         — True when the link itself is a web.archive.org URL
      snapshot_url    str          — direct https://web.archive.org/web/... URL
      snapshot_ts     str          — raw Wayback timestamp (YYYYMMDDHHMMSS)
      snapshot_age_days  int       — days since the snapshot was taken
      snapshot_stale  bool         — True when older than the stale threshold
      found_via       str          — ``"cdx"``, present only when the CDX
                                     fallback supplied the snapshot
      snapshot_is_revisit  bool    — present (True) when that snapshot is a
                                     revisit record of unchanged content
      cdx_error       str          — the CDX lookup failed or was skipped; the
                                     other fields are the availability answer
      error           str          — set only on network/parse failure
      rate_limited    bool         : present (True) only alongside ``error``,
                                     when archive.org's limit is why there is
                                     no answer: the breaker had already tripped
                                     and no lookup was made, or this lookup
                                     was refused with a 429 on every attempt.
                                     The same key, with the same meaning, as
                                     on :func:`submit`. A timeout or any other
                                     failure never carries it
    """
    _validate_url(url)
    # The link is already a Wayback snapshot — read its date from the URL itself.
    m = _ARCHIVE_URL_RE.search(url)
    if m:
        result: CheckResult = {"url": url, "archived": True, "is_archive_url": True}
        result.update(_snapshot_state(url, m.group(1), stale_days))
        return result

    # Once archive.org has refused repeatedly, stop asking: every further call
    # costs the run several seconds of pacing to collect another 429.
    if rate_limited_out():
        return {
            "url": url,
            "archived": None,
            "error": (
                "skipped: archive.org rate limit tripped earlier this run "
                "(no snapshot lookup attempted)"
            ),
            "rate_limited": True,
        }
    try:
        resp = _get_availability(url, timeout)
    except requests.exceptions.RequestException as exc:
        # redact_url_keys, not a fixed-value redact: check() takes no secret
        # of its own, but ``url`` is caller-supplied and may itself carry a
        # query-string API key/token (a paywalled or private page a caller
        # is checking) — that would otherwise round-trip straight into this
        # error and any log/report built on it.
        err = redact.redact_url_keys(str(exc))
        log.debug("Wayback availability check failed for %s: %s", url, err)
        failed: CheckResult = {"url": url, "archived": None, "error": err}
        # Only the HTTPError ``_paced_get`` raises after a 429 on every attempt
        # carries a 429 response; a timeout or connection error has none, and
        # says nothing about the limit. Same test ``submit()`` applies.
        if getattr(getattr(exc, "response", None), "status_code", None) == 429:
            failed["rate_limited"] = True
        return failed

    try:
        data = resp.json()
    except ValueError as exc:
        # A 200 that isn't JSON means archive.org served something other than an
        # availability answer — an error or challenge page. Reporting the raw
        # decoder message ("Expecting value: line 1 column 1") sends the reader
        # hunting for a parser bug that isn't there; it is the same misdirection
        # upstream reported as akamhy/waybackpy#200, where a throttled lookup
        # surfaces as invalid JSON. Say what actually arrived instead.
        log.debug("Wayback availability returned non-JSON for %s: %s", url, exc)
        return {
            "url": url,
            "archived": None,
            "error": (
                f"archive.org returned a non-JSON {resp.status_code} response "
                f"({len(resp.content)} bytes) from the availability API"
            ),
        }

    closest = data.get("archived_snapshots", {}).get("closest", {})
    if not closest.get("available"):
        result = {"url": url, "archived": False}
    else:
        result = {"url": url, "archived": True}
        # The availability API reports the captured response's own HTTP status,
        # and it's tempting to discard it. It matters: a snapshot can be a
        # capture of a 403 block page or a 404, and "a snapshot exists" then
        # means the opposite of what a caller might assume. A capture made
        # through ``submit()`` here always sends ``capture_all=0`` so it never
        # makes one, but a *pre-existing* snapshot is outside this package's
        # control.
        status = closest.get("status")
        if status:
            result["snapshot_status"] = str(status)
            result["snapshot_is_error_capture"] = not str(status).startswith("2")
        result.update(
            _snapshot_state(
                closest.get("url", ""), closest.get("timestamp", ""), stale_days
            )
        )

    if cdx_fallback and (
        not result["archived"]
        or result.get("snapshot_stale")
        or result.get("snapshot_is_error_capture")
    ):
        _apply_cdx_second_opinion(result, url, cdx_timeout, stale_days)
    return result


#: Save Page Now capture options this client sets deliberately.
#:
#: Read off the live ``/save`` form 2026-09-06 — its control names *are* the API
#: parameter names: ``capture_outlinks``, ``capture_all``, ``capture_screenshot``,
#: ``disable_adblocker``, ``wm-save-mywebarchive``, ``email_result``, ``wacz``.
#: All of them work on the authenticated endpoint. Only one is set, and it's a
#: correctness fix rather than a feature:
#:
#: ``capture_all=0`` — **the form defaults this ON**, and on means "archive the
#:   page even if it answers 4xx/5xx". For most durability use cases that is a
#:   way to manufacture a lie: a source that blocks the capture with a 403
#:   would get its block page archived, a later ``check()`` would find a
#:   snapshot, and a caller would report the URL as archived when what's
#:   archived is an error page. It bites hardest on exactly the sources that
#:   refuse automated requests — the ones most needing an archive. A capture
#:   that fails should be *reported* as failed, which is what this module does.
#:
#: Deliberately NOT set, and why:
#:   ``email_result`` / ``wacz`` — archive.org emails the account owner, once
#:     per capture. A run submits many URLs; enabling either turns a batch job
#:     into an inbox full of mail nobody asked for.
#:   ``wm-save-mywebarchive`` — writes to the operator's personal archive. Their
#:     account, their choice, not a side effect of calling this library.
#:   ``capture_outlinks`` — every outlink of every submitted URL is an enormous
#:     load increase on a service that already throttles callers, for pages
#:     nothing asked to capture.
#:   ``force_get`` — trades the headless browser for a plain GET, which captures
#:     JavaScript-rendered pages worse. The point is a faithful copy.
#:
#: ``capture_screenshot``, ``outlinks_availability``, ``skip_first_archive``,
#: ``js_behavior_timeout``, ``target_username``/``target_password``,
#: ``capture_cookie``, ``use_user_agent``, ``delay_wb_availability`` are real
#: documented options this client does not enable by default (none of this
#: package's own consumers needed them at extraction time), but are exposed
#: as optional ``submit()`` keyword arguments below rather than hardcoded off
#: — a caller that does need a screenshot, or to capture a page behind a
#: login form, should not have to reimplement request-building to get it.
#:
#: Cookie-based session authentication (the ``logged-in-sig``/
#: ``logged-in-user`` alternative to an S3 key pair, per archive.org's own
#: docs) is deliberately NOT implemented — this client authenticates
#: outbound requests to archive.org's API with S3 keys only, which the docs
#: themselves call "highly preferable." ``capture_cookie`` below is a
#: different, unrelated thing: a cookie *sent to the page being captured*,
#: for archiving something that's itself behind a login.
_CAPTURE_OPTIONS = {"capture_all": "0"}


def _capture_params(
    url: str,
    stale_days: int | None = None,
    capture_screenshot: bool = False,
    outlinks_availability: bool = False,
    skip_first_archive: bool = False,
    js_behavior_timeout: int | None = None,
    target_username: str | None = None,
    target_password: str | None = None,
    capture_cookie: str | None = None,
    use_user_agent: str | None = None,
    delay_wb_availability: bool = False,
) -> dict[str, str]:
    """Form fields for one authenticated capture request.

    ``if_not_archived_within`` is deliberately NOT sent, and it is worth saying
    why because it looks like an obvious fit. It asks archive.org to skip the
    capture when a snapshot newer than N already exists — seemingly the same
    idea as a caller's own staleness policy.

    Tried against the live API 2026-09-06. Sending ``if_not_archived_within``
    for a page with a recent snapshot returns::

        {"url": "...", "job_id": null,
         "message": "The same snapshot had been made 177 hours, 9 minutes ago.
                     You can make new capture of this URL after 4320 hours."}

    while the identical request without it captures normally. So the skip is
    caused entirely by the parameter — archive.org imposes no such restriction
    of its own — and it leaves the caller with no job id and no snapshot URL,
    i.e. less information than before.

    More importantly it is a *second gate on the same decision*. This module
    only submits a URL when ``check()`` already said it has no snapshot or a
    stale one; asking archive.org to independently re-decide that can only
    produce disagreement between two rules meant to answer one question.

    ``stale_days`` is accepted so callers need not care which options apply.
    """
    params = {"url": url, **_CAPTURE_OPTIONS}
    if capture_screenshot:
        params["capture_screenshot"] = "1"
    if outlinks_availability:
        params["outlinks_availability"] = "1"
    if skip_first_archive:
        params["skip_first_archive"] = "1"
    if js_behavior_timeout is not None:
        params["js_behavior_timeout"] = str(js_behavior_timeout)
    if target_username is not None:
        params["target_username"] = target_username
    if target_password is not None:
        params["target_password"] = target_password
    if capture_cookie is not None:
        params["capture_cookie"] = capture_cookie
    if use_user_agent is not None:
        params["use_user_agent"] = use_user_agent
    if delay_wb_availability:
        params["delay_wb_availability"] = "1"
    return params


def submit(
    url: str,
    timeout: float = 120,
    access_key: str | None = None,
    secret_key: str | None = None,
    stale_days: int | None = None,
    capture_screenshot: bool = False,
    outlinks_availability: bool = False,
    skip_first_archive: bool = False,
    js_behavior_timeout: int | None = None,
    target_username: str | None = None,
    target_password: str | None = None,
    capture_cookie: str | None = None,
    use_user_agent: str | None = None,
    delay_wb_availability: bool = False,
) -> SubmitResult:
    """Request that archive.org capture and archive ``url`` (Save Page Now / SPN2).

    Returns what was *established*, not merely what was asked for. The two
    paths establish different amounts, and the difference is not a detail:

    **Unauthenticated** (``GET /save/<url>``, no credentials): archive.org runs
    the capture inline and answers with a ``302`` to the resulting snapshot.
    Measured 2026-09-05 against a real URL: one redirect hop to a snapshot with
    a timestamp minted seconds earlier. So on this path the snapshot URL is in
    hand *before this function returns* — no job id, no polling, nothing to
    wait for. A naive implementation that follows the redirect and discards
    the final URL, reporting only ``submitted: True``, throws away an answer
    archive.org has already given.

    ``timeout`` defaults to 120s, not the more typical 10-30s, because this
    path's request *is* the capture: archive.org's own SPN2 docs list "max
    total capture duration: 2 minutes," and a shorter client timeout can cut
    off a slow-but-legitimate capture before archive.org itself was done —
    reported here as ``outcome_unknown`` (a timeout, not a refusal) but an
    avoidable one. The authenticated path only queues the job and returns
    immediately, so the longer default costs it nothing.

    Worth naming the tension here rather than pretending there isn't one:
    Internet Archive's own official Go client (gospn) uses a flat 40s
    timeout for every call it makes, including this one. We're choosing to
    trust the documented 2-minute ceiling over gospn's own more conservative
    number, on the reasoning that a client-side timeout that's too short has
    a real cost (a false "timeout" on a real capture) while one that's too
    long mainly costs wall-clock time on a call this function doesn't block
    a caller's own event loop on. Reconsider if evidence turns up that
    captures reliably finish well under 120s in practice.

    **Authenticated** (``POST /save`` with an S3-style key pair from
    https://archive.org/account/s3.php): the capture is queued and the response
    carries a ``job_id`` instead of a snapshot. That id is the only handle on
    the outcome, and ``check_job_status`` is the only thing that can read it.

    **A refusal can arrive as a 200.** On the authenticated path archive.org
    answers a capture request it will not run with HTTP 200 and a JSON body of
    ``{"status": "error", "status_ext": "error:too-many-daily-captures",
    "message": "..."}`` and no ``job_id``, so ``raise_for_status()`` passes and a
    caller that reads only ``job_id`` sees "accepted, nothing started". This
    function used to do exactly that: ``submitted: True`` with the reason buried
    in ``error_summary``, which a caller reading ``submitted`` took for success.
    It now returns ``submitted: False`` with ``error_code`` and
    ``retry_category``, the fields ``check_job_status`` already gives a failed
    job.

    The evidence, so nobody has to take it on trust. Observed live 2026-09-27
    (the message only; the raw body was not captured): an authenticated
    ``submit()`` for a PDF that had been captured earlier the same day came back
    "This URL has been already captured 1 times today, which is a daily limit we
    have set for that Resource type. Please try again tomorrow." The body shape
    is as three unrelated clients record it: jordibrouwer/nextdash
    (``internal/app/health_archive_save.go``, measured live 2026-08-25: a sixth
    capture of one page in a day answered 200 with that ``status_ext``),
    meedan/pender (``media_archive_org_archiver.rb``, which branches on it when
    the response has no ``job_id``) and MKRWW/wortlaut (a spec: "errors come
    with HTTP 200, already at the capture request"). Because the field names
    rest on those and not on a capture of our own, a refusal is recognised by
    either marker: ``status`` of ``"error"``, or a ``status_ext`` with no job.

    Either way this does not block waiting for a capture — callers decide who
    waits, how long, and why (see ``check_job_status``).

    Returns a dict with:
      url               str
      submitted         bool       — archive.org accepted the request
      job_id            str | None — SPN2 job id (authenticated submission only)
      archived          bool       — set True only when a snapshot URL came back
      snapshot_url      str        — present only when ``archived``
      snapshot_ts       str        — raw Wayback timestamp (YYYYMMDDHHMMSS)
      snapshot_age_days int | None
      snapshot_stale    bool       — a redirect can land on a pre-existing
                                     snapshot rather than a fresh capture, so
                                     freshness is measured, never assumed
      outcome_unknown   bool       — set with ``error`` when the request went
                                     out and we stopped listening before an
                                     answer came back. Not the same fact as a
                                     refusal: archive.org may well have run the
                                     capture anyway, so this must not be
                                     reported as a failed submission.
      error             str        — set only on failure
      error_summary     str        — the sentence a caller is safe to surface.
                                     Set on every failure, and also when
                                     archive.org accepted the request but
                                     started no capture
      error_code        str | None — the raw SPN2 ``status_ext`` code. Set only
                                     when archive.org *refused* the request (see
                                     "A refusal can arrive as a 200" above);
                                     ``None`` if it named no reason
      retry_category    str | None — ``categorize_job_error(error_code)``, set
                                     alongside it: the same field
                                     ``check_job_status`` reports for a failed
                                     job. ``None`` for a code the table does not
                                     recognize, which is not "permanent"

    Optional capture options (authenticated path only — the anonymous
    endpoint takes no form fields, so these are silently unused without
    credentials): ``capture_screenshot`` (also captures a full-page PNG;
    surfaced back via ``check_job_status``'s ``screenshot_url``),
    ``outlinks_availability`` (archive.org includes prior-capture timestamps
    for the page's outlinks in the job-status response), ``skip_first_archive``
    (skip the "is this the first capture of this URL" check, per archive.org's
    docs — faster when a caller already knows the answer), ``js_behavior_timeout``
    (seconds of JS execution before the headless browser gives up, 0-30,
    archive.org's own default is 5), ``target_username``/``target_password``
    (login credentials for a page behind a form — ``target_password`` is
    redacted the same way ``secret_key`` is if it ever surfaces in an error),
    ``capture_cookie`` (a Cookie header sent to the *target page* — a
    different thing from this client's own S3-key auth to archive.org, for
    archiving a page that's itself behind a session cookie; also redacted),
    ``use_user_agent`` (override what User-Agent the capture bot presents to
    the target site), ``delay_wb_availability`` (the capture becomes visible
    in the Wayback Machine ~12h later instead of immediately — a real
    trade-off some callers want, e.g. to avoid a race with their own
    not-yet-published content).
    """
    _validate_url(url)
    # The breaker exists because archive.org throttles per IP across endpoints.
    # A naive submission path ignores it: once five lookups had been refused,
    # the availability API goes quiet while Save Page Now — the *more*
    # expensive call, since it starts a real capture — keeps firing at full
    # pace. Honouring it here is reuse of the one scheme, not a second one.
    if rate_limited_out():
        return {
            "url": url,
            "submitted": False,
            "job_id": None,
            "archived": False,
            "error": (
                "skipped: archive.org rate limit tripped earlier this run "
                "(no capture requested)"
            ),
            "error_summary": (
                "not requested — archive.org had already rate-limited this run"
            ),
            "rate_limited": True,
        }

    headers = dict(DEFAULT_HEADERS)
    authenticated = bool(access_key and secret_key)
    min_interval = (
        _AUTHENTICATED_SUBMIT_INTERVAL_SECONDS
        if authenticated
        else _ANONYMOUS_SUBMIT_INTERVAL_SECONDS
    )

    def _scrub(text: object) -> str:
        """Text about to be returned, with every secret this call carries
        removed. One definition, because the two places that return archive.org's
        words (a transport failure's exception text, a refusal's message) had to
        agree about which secrets, and a list copied into each is how a newly
        added parameter gets redacted in one and forgotten in the other — 0.3.0's
        ``capture_cookie`` was exactly that."""
        return redact.redact_value(
            redact.redact_value(
                redact.redact_value(redact.redact_url_keys(text), secret_key),
                target_password,
            ),
            capture_cookie,
        )

    try:
        if authenticated:
            headers["Authorization"] = f"LOW {access_key}:{secret_key}"
            headers["Accept"] = "application/json"
            resp = _paced_submit(
                "post",
                _SAVE_API,
                timeout,
                min_interval,
                data=_capture_params(
                    url,
                    stale_days,
                    capture_screenshot=capture_screenshot,
                    outlinks_availability=outlinks_availability,
                    skip_first_archive=skip_first_archive,
                    js_behavior_timeout=js_behavior_timeout,
                    target_username=target_username,
                    target_password=target_password,
                    capture_cookie=capture_cookie,
                    use_user_agent=use_user_agent,
                    delay_wb_availability=delay_wb_availability,
                ),
                headers=headers,
                # The authenticated endpoint answers with a JSON body, not a
                # redirect — IA's own official SPN2 client (gospn) explicitly
                # disables redirect-following on every call it makes, treating
                # any 3xx here as itself suspect rather than something to
                # transparently follow. Same reasoning applies: a redirect on
                # this specific path is not a documented, expected response.
                allow_redirects=False,
            )
            if resp.is_redirect:
                # raise_for_status() would not catch this — 3xx isn't an
                # error status — but it's not the documented JSON response
                # either, so surface it explicitly rather than pass a
                # redirect body to json() and report whatever confusing
                # parse failure comes out the other side.
                raise requests.exceptions.RequestException(
                    f"unexpected redirect ({resp.status_code}) from the "
                    f"authenticated capture endpoint"
                )
            resp.raise_for_status()
            payload = resp.json()
            status_ext = payload.get("status_ext") or None
            if payload.get("status") == "error" or (
                status_ext and not payload.get("job_id")
            ):
                # A refusal, and archive.org sent it as a 200 — see "A refusal
                # can arrive as a 200" in this function's docstring for why
                # nothing above caught it and what the evidence is. Same field
                # order as check_job_status's failed branch: the most human
                # explanation present, then the raw code and its category.
                detail = _scrub(
                    str(
                        payload.get("message")
                        or status_ext
                        or payload.get("exception")
                        or ""
                    ).strip()
                )
                return {
                    "url": url,
                    "submitted": False,
                    "job_id": None,
                    "archived": False,
                    "error": detail or "archive.org reported an unspecified error",
                    "error_summary": (
                        f"archive.org refused the request: {detail}"
                        if detail
                        else "archive.org refused the request"
                    ),
                    "error_code": status_ext,
                    "retry_category": categorize_job_error(status_ext),
                }
            result: SubmitResult = {
                "url": url,
                "submitted": True,
                "job_id": payload.get("job_id"),
                "archived": False,
            }
            if not result["job_id"]:
                # Accepted, but no capture started. archive.org explains itself
                # in ``message`` (e.g. "The same snapshot had been made 177
                # hours ago"). Carrying that through is the difference between
                # the caller knowing why nothing happened and knowing nothing.
                message = str(payload.get("message") or "").strip()
                result["error_summary"] = (
                    f"archive.org accepted the request without starting a "
                    f"capture: {message}"
                    if message
                    else "archive.org accepted the request but started no capture"
                )
            return result

        resp = _paced_submit(
            "get",
            f"{_SAVE_API}/{url}",
            timeout,
            min_interval,
            headers=headers,
            # Unlike the authenticated path above, this one's whole mechanism
            # *is* the redirect — the snapshot URL only ever appears as
            # where we land, never in a response body. Explicit rather than
            # relying on requests' default, so the asymmetry with the
            # authenticated path above reads as deliberate, not an oversight.
            allow_redirects=True,
        )
        resp.raise_for_status()
        result = {
            "url": url,
            "submitted": True,
            "job_id": None,
            "archived": False,
        }
        # The capture archive.org just ran, named by the URL it redirected us to.
        m = _ARCHIVE_URL_RE.search(resp.url or "")
        if m:
            result["archived"] = True
            result.update(_snapshot_state(resp.url, m.group(1), stale_days))
        return result
    except requests.exceptions.RequestException as exc:
        err = _scrub(str(exc))
        # A read timeout is not a refusal. The request reached archive.org and
        # we gave up waiting for the answer; the capture may have run to
        # completion regardless. Observed live 2026-09-05 — a 30s read timeout
        # on a save that archive.org had almost certainly accepted. Calling
        # that "submission failed" overstates it in the other direction, the
        # same way calling it "archived" would.
        #
        # A confirmed 429 (raised by _paced_submit only after exhausting its
        # own retries) is different from an ambiguous timeout — archive.org's
        # response establishes nothing was captured, so this is a real
        # refusal, not an unknown outcome.
        timed_out = isinstance(exc, requests.exceptions.Timeout)
        rate_limited = (
            getattr(getattr(exc, "response", None), "status_code", None) == 429
        )
        log.warning(
            "Wayback submission %s for %s: %s",
            "timed out" if timed_out else "failed",
            url,
            err,
        )
        result = {
            "url": url,
            "submitted": False,
            "job_id": None,
            "error": err,
            # The sentence a caller is safe to surface to an end user.
            # ``error`` stays raw (redacted) for logging.
            "error_summary": _transport_failure_summary(exc, "when asked to capture"),
        }
        if timed_out:
            result["outcome_unknown"] = True
        if rate_limited:
            result["rate_limited"] = True
        return result


def check_job_status(
    job_id: str | None,
    timeout: float = 15,
    access_key: str | None = None,
    secret_key: str | None = None,
    stale_days: int | None = None,
) -> JobStatusResult:
    """Read the outcome of an SPN2 capture job. Never raises.

    **This endpoint is credential-only.** Probed 2026-09-05: both
    ``GET /save/status/<job_id>`` and the bare ``GET /save/status`` answer
    ``401 {"message": "You need to be logged in to use Save Page Now."}``
    without an ``Authorization`` header, and answer the same to a well-formed
    but wrong ``LOW`` credential. There is therefore no unauthenticated way to
    find out how a capture went, which is exactly why the unauthenticated
    submission path reads its answer off the redirect instead.

    Goes through the same ``_paced_get`` as the availability lookup, so it
    shares one pacing clock, one backoff and one breaker budget with every
    other archive.org call in the process — per this module's rate-limit
    design, which exists because archive.org throttles per IP, not per
    endpoint.

    Returns a dict with:
      job_id            str
      state             str  — one of:
                                "success"     capture completed; snapshot fields set
                                "pending"     archive.org is still working on it
                                "failed"      archive.org tried and could not
                                "not_checked" we did not ask (no creds, breaker
                                              tripped) — asserts nothing either way
                                "unknown"     we asked and could not read the answer
      reason            str | None — why, for every state except "success"
      snapshot_url      str        — present only on "success"
      snapshot_ts       str
      snapshot_age_days int | None
      snapshot_stale    bool
      screenshot_url    str | None — present on "success" only if the
                                     submission set ``capture_screenshot``
      duration_seconds  float | None — present on "success" only
      resources         list[str] | None — every resource URL captured
                                     alongside the page. Present on "success"
                                     always (possibly empty); present on
                                     "pending" and "failed" too, per SPN2's
                                     docs, but there it is ``None`` whenever
                                     archive.org's answer didn't include one
                                     — a job that hasn't fetched anything yet
                                     genuinely may not have one to report.
      outlinks          dict | None — ``{url: job_id}`` for outlinks queued
                                     by ``outlinks_availability`` (present on
                                     "success" only, and only if requested)
      error_code        str | None — the raw SPN2 ``status_ext`` code
                                     (present on "failed" only, when
                                     archive.org supplied one)
      retry_category    str | None — "permanent" / "transient" /
                                     "quota_exhausted" for ``error_code``, via
                                     ``categorize_job_error`` (present on
                                     "failed" only; ``None`` if the code is
                                     absent or not recognized — see that
                                     function's docstring for why that is not
                                     the same as "permanent")
    """
    if not job_id:
        return {
            "job_id": job_id,
            "state": "not_checked",
            "reason": "no SPN2 job id was recorded for this submission",
        }
    if not (access_key and secret_key):
        return {
            "job_id": job_id,
            "state": "not_checked",
            "reason": (
                "archive.org's job-status endpoint requires credentials (it "
                "answers 401 without them) — pass access_key/secret_key to "
                "have capture outcomes verified"
            ),
        }
    # Same reasoning as check(): once archive.org has refused repeatedly, every
    # further call costs the run seconds of pacing to collect another 429.
    if rate_limited_out():
        return {
            "job_id": job_id,
            "state": "not_checked",
            "reason": (
                "skipped: archive.org rate limit tripped earlier this run "
                "(no job-status lookup attempted)"
            ),
        }

    headers = dict(DEFAULT_HEADERS)
    headers["Authorization"] = f"LOW {access_key}:{secret_key}"
    headers["Accept"] = "application/json"
    try:
        resp = _paced_get(f"{_SAVE_STATUS_API}/{job_id}", timeout, headers=headers)
    except requests.exceptions.RequestException as exc:
        err = redact.redact_value(redact.redact_url_keys(str(exc)), secret_key)
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        if status_code == 401:
            # Verified shape, not a guess — see this function's docstring.
            err = (
                "archive.org rejected the credentials for the job-status "
                "endpoint (401). The capture outcome is unknown, not failed."
            )
        log.debug("Wayback job status lookup failed for %s: %s", job_id, err)
        if status_code == 401:
            return {"job_id": job_id, "state": "unknown", "reason": err}
        return {
            "job_id": job_id,
            "state": "unknown",
            "reason": _transport_failure_summary(exc, "about this capture"),
            "raw_error": err,
        }

    try:
        data = resp.json()
    except ValueError:
        # Same misdirection guard as check(): a 200 that isn't JSON is an error
        # or challenge page, and reporting the decoder's complaint sends the
        # reader hunting for a parser bug that isn't there.
        return {
            "job_id": job_id,
            "state": "unknown",
            "reason": (
                f"archive.org returned a non-JSON {resp.status_code} response "
                f"({len(resp.content)} bytes) from the job-status API"
            ),
        }

    status = str(data.get("status") or "").strip().lower()
    if status == "success":
        ts = str(data.get("timestamp") or "")
        original = str(data.get("original_url") or "")
        if not ts or not original:
            # Reported success without naming what it captured. Don't invent a
            # snapshot URL out of half an answer.
            return {
                "job_id": job_id,
                "state": "unknown",
                "reason": (
                    "archive.org reported the capture succeeded but named no "
                    "timestamp/original_url, so no snapshot URL can be given"
                ),
            }
        result: JobStatusResult = {"job_id": job_id, "state": "success", "reason": None}
        result.update(
            _snapshot_state(
                f"https://web.archive.org/web/{ts}/{original}", ts, stale_days
            )
        )
        # Documented success fields beyond the snapshot itself — each only
        # present when the submission asked for it (screenshot, outlinks) or
        # when archive.org happens to include it (duration, resources).
        result["screenshot_url"] = data.get("screenshot") or None
        duration = data.get("duration_sec")
        result["duration_seconds"] = (
            duration if isinstance(duration, (int, float)) else None
        )
        resources = data.get("resources")
        result["resources"] = resources if isinstance(resources, list) else None
        outlinks = data.get("outlinks")
        result["outlinks"] = outlinks if isinstance(outlinks, dict) else None
        # A job can "succeed" at capturing an error page. Say which status it
        # captured, as ``check()`` does.
        http_status = data.get("http_status")
        if http_status:
            result["snapshot_status"] = str(http_status)
            result["snapshot_is_error_capture"] = not str(http_status).startswith("2")
        return result
    if status == "pending":
        resources = data.get("resources")
        return {
            "job_id": job_id,
            "state": "pending",
            "reason": "archive.org has not finished this capture yet",
            # Partial progress: resources captured so far, per SPN2's docs.
            # Not present on every pending answer — archive.org may simply
            # not have started fetching anything yet.
            "resources": resources if isinstance(resources, list) else None,
        }
    if status == "error":
        # SPN2 spreads the explanation over three optional fields; take the most
        # human one present rather than whichever happens to be first.
        status_ext = data.get("status_ext")
        detail = data.get("message") or status_ext or data.get("exception") or ""
        resources = data.get("resources")
        return {
            "job_id": job_id,
            "state": "failed",
            "reason": str(detail).strip()
            or "archive.org reported an unspecified error",
            "error_code": status_ext or None,
            "retry_category": categorize_job_error(status_ext),
            # Documented on error responses too, usually empty in practice —
            # whatever was captured before the failure, if anything.
            "resources": resources if isinstance(resources, list) else None,
        }
    return {
        "job_id": job_id,
        "state": "unknown",
        "reason": (
            f"archive.org reported an unrecognized job status {status!r}"
            if status
            else "archive.org's job-status response carried no status field"
        ),
    }


def capture_capacity(
    timeout: float = 15, access_key: str | None = None, secret_key: str | None = None
) -> CaptureCapacityResult:
    """How much Save Page Now capacity this account has right now. Never raises.

    ``GET /save/status/user``, credential-only like the job-status endpoint.
    Measured live 2026-09-06::

        {"processing":0,"available":3,"daily_captures":49,"daily_captures_limit":30000}

    Why this is worth a request: every concurrency number governing submission
    is otherwise invented, picked by watching archive.org get upset, and static
    — it cannot tell a run with three free capture slots from a run with none.
    This endpoint answers the question directly, and it answers it *before*
    the requests are spent rather than after, which is the difference between
    pacing and apologising. The circuit breaker stays exactly where it is;
    this only narrows what a caller attempts in the first place.

    Deliberately never *raises* the concurrency ceiling a caller might derive
    from it — a reading can only make a run more cautious, so a wrong or stale
    answer cannot make things worse.

    Returns a dict with:
      available            int | None — concurrent capture slots free now
      processing            int | None — captures this account has in flight
      daily_captures       int | None
      daily_captures_limit int | None
      daily_exhausted      bool       — quota is used up; submitting is pointless
      known                bool       — False when we could not find out
      reason               str | None — why not, when ``known`` is False
    """
    unknown: CaptureCapacityResult = {
        "available": None,
        "processing": None,
        "daily_captures": None,
        "daily_captures_limit": None,
        "daily_exhausted": False,
        "known": False,
        "reason": None,
    }
    if not (access_key and secret_key):
        return {
            **unknown,
            "reason": (
                "archive.org reports capture capacity only to an authenticated "
                "account; pass access_key/secret_key"
            ),
        }
    if rate_limited_out():
        return {
            **unknown,
            "reason": (
                "skipped: archive.org rate limit tripped earlier this run "
                "(no capacity lookup attempted)"
            ),
        }

    headers = dict(DEFAULT_HEADERS)
    headers["Authorization"] = f"LOW {access_key}:{secret_key}"
    headers["Accept"] = "application/json"
    try:
        resp = _paced_get(_SAVE_USER_STATUS_API, timeout, headers=headers)
    except requests.exceptions.RequestException as exc:
        # Redact before logging, not just before returning: `_transport_
        # failure_summary` below never embeds the raw exception text, but
        # the debug log line does, and this exception can carry the
        # Authorization header's credentials in its message (e.g. a
        # requests.exceptions.InvalidHeader if a key ever contained a
        # control character).
        err = redact.redact_value(redact.redact_url_keys(str(exc)), secret_key)
        log.debug("Wayback capture-capacity lookup failed: %s", err)
        return {
            **unknown,
            "reason": _transport_failure_summary(exc, "for capture capacity"),
        }
    try:
        data = resp.json()
    except ValueError:
        # Same misdirection guard as check()/check_job_status(): a 200 that
        # isn't JSON is an error or challenge page, not a parser bug.
        return {
            **unknown,
            "reason": (
                f"archive.org returned a non-JSON {resp.status_code} response "
                f"({len(resp.content)} bytes) from the capture-capacity API"
            ),
        }

    def _int(key):
        value = data.get(key)
        return value if isinstance(value, int) else None

    used, limit = _int("daily_captures"), _int("daily_captures_limit")
    return {
        "available": _int("available"),
        "processing": _int("processing"),
        "daily_captures": used,
        "daily_captures_limit": limit,
        # Only assert exhaustion when both numbers are real. "Unknown" must not
        # collapse into "you are out of quota" and stop a run submitting.
        "daily_exhausted": bool(
            used is not None and limit is not None and used >= limit
        ),
        "known": True,
        "reason": None,
    }


def system_status(
    timeout: float = 15, access_key: str | None = None, secret_key: str | None = None
) -> SystemStatusResult:
    """Is archive.org's capture system healthy, or are we the problem? Never raises.

    ``GET /save/status/system``. Measured live 2026-09-06::

        {"recent_captures":941,"status":"ok","queues":{"spn2-captures":0, ...13 queues}}

    Why this is worth asking. When submission degrades, everything a caller
    can see looks the same from the inside: a 520, a read timeout, a refused
    connection. Those are equally consistent with "we asked too often" and with
    "the service is having a bad afternoon" — the same misdiagnosis as treating
    a User-Agent block as rate limiting. The fix for one is to back off, and
    the fix for the other is to wait and stop blaming yourself.

    Meant to be asked once per run and only when something has already gone
    wrong, so a healthy run pays nothing for it.

    Returns a dict with:
      ok               bool | None — archive.org's own health verdict
      status           str        — the raw status string it reported
      recent_captures  int | None
      busiest_queue    (name, depth) | None — the deepest non-empty queue
      known            bool       — False when we could not find out
      reason           str | None
    """
    unknown: SystemStatusResult = {
        "ok": None,
        "status": "",
        "recent_captures": None,
        "busiest_queue": None,
        "known": False,
        "reason": None,
    }
    if rate_limited_out():
        # Deliberately still asks nothing: the breaker exists because further
        # calls cost the run pacing budget, and that applies to diagnosis too.
        return {
            **unknown,
            "reason": (
                "skipped: archive.org rate limit tripped earlier this run "
                "(no service-status lookup attempted)"
            ),
        }

    headers = dict(DEFAULT_HEADERS)
    headers["Accept"] = "application/json"
    if access_key and secret_key:
        headers["Authorization"] = f"LOW {access_key}:{secret_key}"
    try:
        resp = _paced_get(_SAVE_SYSTEM_STATUS_API, timeout, headers=headers)
    except requests.exceptions.RequestException as exc:
        # See capture_capacity()'s matching comment: redact before logging,
        # since this call can carry credentials in its Authorization header.
        err = redact.redact_value(redact.redact_url_keys(str(exc)), secret_key)
        log.debug("Wayback system-status lookup failed: %s", err)
        return {
            **unknown,
            "reason": _transport_failure_summary(exc, "for its service status"),
        }
    try:
        data = resp.json()
    except ValueError:
        return {
            **unknown,
            "reason": (
                f"archive.org returned a non-JSON {resp.status_code} response "
                f"({len(resp.content)} bytes) from the system-status API"
            ),
        }

    status = str(data.get("status") or "").strip()
    queues = data.get("queues")
    busiest = None
    if isinstance(queues, dict):
        depths = [(n, d) for n, d in queues.items() if isinstance(d, int) and d > 0]
        if depths:
            busiest = max(depths, key=lambda kv: kv[1])
    recent = data.get("recent_captures")
    return {
        "ok": status.lower() == "ok",
        "status": status,
        "recent_captures": recent if isinstance(recent, int) else None,
        "busiest_queue": busiest,
        "known": True,
        "reason": None,
    }


#: How to react to each SPN2 ``status_ext`` code, per archive.org's own SPN2
#: API docs (fetched 2026-09-13) — the only place these ~30 codes are
#: enumerated at all; nothing about them is discoverable from the response
#: shape itself. Three buckets, because a caller deciding whether to retry a
#: failed capture needs one of three different answers, not one:
#:
#:   "permanent"       — retrying changes nothing (bad URL, blocked, gone).
#:                        A batch loop should stop treating this URL as
#:                        pending and move on, not keep re-queuing it.
#:   "transient"        — archive.org's own infrastructure had a bad moment;
#:                        the same URL is worth trying again later. Also a
#:                        ceiling that belongs to *this URL alone* and resets
#:                        (``error:too-many-daily-captures``): "later" then
#:                        means after the reset, and the rest of the run is
#:                        unaffected.
#:   "quota_exhausted"  — a real ceiling was hit (daily/bandwidth/session
#:                        limit) on the account, the IP or the target host.
#:                        Retrying *this* URL sooner does nothing;
#:                        the whole run should back off, not just this item.
#:
#: Heuristic, not a guarantee — archive.org's docs give a one-line gloss per
#: code, not a retry contract, and a code absent from this table (or absent
#: entirely, which happens — see ``check_job_status``) means "unknown", not
#: "permanent". Treat "unknown" as transient-leaning if a caller must choose.
#:
#: The docs are also demonstrably incomplete: a live capture 2026-09-13
#: returned ``error:no-captures`` ("could not capture this URL because it
#: was unreachable") for an ordinary, definitely-reachable URL — a code
#: absent from the fetched docs entirely. Added below on the strength of
#: that one observation, not the docs; expect more codes like it to surface
#: over time; they will correctly categorize as unknown (``None``) until
#: they do.
_JOB_ERROR_CATEGORIES = {
    "error:bad-gateway": "transient",
    "error:no-captures": "transient",
    "error:bad-request": "permanent",
    "error:bandwidth-limit-exceeded": "quota_exhausted",
    "error:blocked": "permanent",
    "error:blocked-client-ip": "permanent",
    "error:blocked-url": "permanent",
    "error:browsing-timeout": "transient",
    "error:capture-location-error": "transient",
    "error:cannot-fetch": "transient",
    "error:celery": "transient",
    "error:filesize-limit": "permanent",
    "error:ftp-access-denied": "permanent",
    "error:gateway-timeout": "transient",
    "error:http-version-not-supported": "permanent",
    "error:internal-server-error": "transient",
    "error:invalid-url-syntax": "permanent",
    "error:invalid-server-response": "transient",
    "error:invalid-host-resolution": "permanent",
    "error:job-failed": "transient",
    "error:method-not-allowed": "permanent",
    "error:not-implemented": "permanent",
    "error:no-browsers-available": "transient",
    "error:network-authentication-required": "transient",
    "error:no-access": "permanent",
    "error:not-found": "permanent",
    "error:proxy-error": "transient",
    "error:protocol-error": "transient",
    "error:read-timeout": "transient",
    "error:soft-time-limit-exceeded": "transient",
    "error:service-unavailable": "transient",
    # A cap on ONE URL, not on the run, so not "quota_exhausted", which tells a
    # caller to stop submitting everything. It was filed there on the strength
    # of its name. Its own description in SPN2's docs is "This URL has been
    # captured 10 times today. We cannot make any more captures." (as copied
    # into ramazansancar/spn2's README and tweaselORG/TrackHAR's wayback.ts),
    # and the live refusal says the same about the URL, not the account: "This
    # URL has been already captured 1 times today, which is a daily limit we
    # have set for that Resource type" (observed 2026-09-27). The number is not
    # fixed: 1 in that message, 5 in nextdash's measurement ("a sixth capture of
    # the same page in one day"), 10 in SPN2's docs, and the message ties it to
    # the URL's "Resource type".
    #
    # The evidence that other URLs are unaffected: in that 2026-09-27 batch, one
    # URL was refused for this reason while a second, submitted in the same
    # batch, was not refused and came back with a snapshot. Under
    # "quota_exhausted" a caller following the README would have stopped
    # submitting after the first.
    #
    # "transient" is the reaction a caller needs: try this URL again, but not
    # until archive.org's daily reset. Retrying sooner is refused again, at the
    # cost of one paced request. ``error_code`` still names the cause for a
    # caller that wants to schedule the retry for tomorrow.
    "error:too-many-daily-captures": "transient",
    "error:too-many-redirects": "permanent",
    "error:too-many-requests": "quota_exhausted",
    "error:user-session-limit": "quota_exhausted",
    "error:unauthorized": "permanent",
    "error:max-daily-bandwidth": "quota_exhausted",
    "error:max-daily-bandwidth-from-ip": "quota_exhausted",
    "error:max-daily-bandwidth-host": "quota_exhausted",
}


def categorize_job_error(status_ext: str | None) -> str | None:
    """ "permanent" / "transient" / "quota_exhausted" for a known SPN2
    ``status_ext`` code, or ``None`` for one this table doesn't recognize
    (including no code at all). See ``_JOB_ERROR_CATEGORIES`` for what each
    bucket means and why "unknown" is deliberately not folded into one.
    """
    if status_ext is None:
        return None
    return _JOB_ERROR_CATEGORIES.get(status_ext)


def service_health_note(status: SystemStatusResult | None) -> str | None:
    """One clause naming who was at fault, or None when it adds nothing.

    Returns None for a healthy service *and* for an unknown one: appending
    "we could not tell" to every failed submission would be noise on top of a
    failure the caller is already looking at.
    """
    if not status or not status.get("known"):
        return None
    if status.get("ok"):
        busiest = status.get("busiest_queue")
        if busiest and busiest[1] >= _BUSY_QUEUE_DEPTH:
            return (
                f"archive.org reported itself healthy but busy at the time "
                f"({busiest[0]} queue {busiest[1]} deep)"
            )
        return "archive.org reported its capture system healthy at the time"
    return (
        f"archive.org reported its capture system as "
        f"{status.get('status') or 'not ok'} at the time — this was the service, "
        f"not the caller"
    )
