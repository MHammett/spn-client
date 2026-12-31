"""Tests for spn_client.client (all HTTP mocked)."""

import itertools
import json
import threading
import time
from typing import ClassVar
from unittest.mock import MagicMock, patch

import pytest
import requests

from spn_client import client as wayback

JOB_ID = "spn2-abc123"


@pytest.fixture(autouse=True)
def neutralise_submit_pacing():
    """Zero out submit()'s per-tier pacing interval for every test.

    Mirrors the reasoning that already applies to ``_MIN_INTERVAL_SECONDS``
    on individual tests below: these intervals (20s anonymous, ~8.57s
    authenticated, per archive.org's documented per-minute capture limits)
    are real and load-bearing in production, but nothing about the tests in
    this file is *about* that pacing except ``TestSubmitPacing``'s own tests,
    which patch the real values back in locally the same way the existing
    pacing tests already do for ``_MIN_INTERVAL_SECONDS``. Without this, every other test
    calling ``submit()`` pays the real interval in wall-clock sleep —
    harmless to correctness, but it turned a 33s suite into a 4-minute one.
    """
    with (
        patch.object(wayback, "_ANONYMOUS_SUBMIT_INTERVAL_SECONDS", 0.0),
        patch.object(wayback, "_AUTHENTICATED_SUBMIT_INTERVAL_SECONDS", 0.0),
    ):
        yield


def _mock_response(payload, url="https://example.com"):
    """A 200. ``url`` is the *final* URL after redirects, which is load-bearing
    for submissions: an unauthenticated Save Page Now lands on the snapshot it
    just wrote, and that redirect is the only place the snapshot URL appears.
    Defaults to a non-archive URL, i.e. "no snapshot established"."""
    m = MagicMock()
    m.json.return_value = payload
    m.raise_for_status.return_value = None
    m.url = url
    # An unconfigured MagicMock attribute is truthy by default, and submit()
    # checks this on the authenticated path to reject an unexpected redirect
    # — every test building a normal 200 needs it explicitly False, or it
    # reads as "archive.org redirected us" no matter what else is set up.
    m.is_redirect = False
    return m


class TestUrlValidation:
    """``check()``/``submit()`` reject an obviously-bad url up front rather
    than let it surface deep inside urllib3 as a cryptic traceback, or (for
    ``None``) silently become the literal string ``"None"``."""

    def test_check_rejects_none(self):
        with pytest.raises(ValueError, match="non-empty string"):
            wayback.check(None)

    def test_check_rejects_empty_string(self):
        with pytest.raises(ValueError, match="non-empty string"):
            wayback.check("")

    def test_check_rejects_missing_scheme(self):
        with pytest.raises(ValueError, match="http:// or https://"):
            wayback.check("example.com/no-scheme")

    def test_submit_rejects_bad_url_too(self):
        with pytest.raises(ValueError, match="non-empty string"):
            wayback.submit(123)


class TestWaybackCheck:
    def test_archived_url(self):
        payload = {
            "archived_snapshots": {
                "closest": {
                    "available": True,
                    "url": "https://web.archive.org/web/20250101000000/https://example.com",
                    "timestamp": "20250101000000",
                }
            }
        }
        with patch(
            "spn_client.client.requests.get",
            return_value=_mock_response(payload),
        ):
            result = wayback.check("https://example.com")
        assert result["archived"] is True
        assert result["snapshot_url"].startswith("https://web.archive.org")
        assert result["snapshot_age_days"] is not None
        assert isinstance(result["snapshot_stale"], bool)

    def test_not_archived(self):
        payload = {"archived_snapshots": {}}
        with patch(
            "spn_client.client.requests.get",
            return_value=_mock_response(payload),
        ):
            result = wayback.check("https://example.com")
        assert result["archived"] is False
        assert "snapshot_url" not in result

    def test_network_error_returns_none_archived(self):
        with patch(
            "spn_client.client.requests.get",
            side_effect=requests.exceptions.ConnectionError("timeout"),
        ):
            result = wayback.check("https://example.com")
        assert result["archived"] is None
        assert "error" in result

    def test_stale_snapshot_flagged(self):
        # Snapshot from 2020 should be stale (>180 days)
        payload = {
            "archived_snapshots": {
                "closest": {
                    "available": True,
                    "url": "https://web.archive.org/web/20200101000000/https://old.com",
                    "timestamp": "20200101000000",
                }
            }
        }
        with patch(
            "spn_client.client.requests.get",
            return_value=_mock_response(payload),
        ):
            result = wayback.check("https://old.com")
        assert result["snapshot_stale"] is True

    def test_fresh_snapshot_not_stale(self):
        from datetime import datetime, timedelta, timezone

        recent_ts = (datetime.now(timezone.utc) - timedelta(days=10)).strftime(
            "%Y%m%d"
        ) + "000000"
        payload = {
            "archived_snapshots": {
                "closest": {
                    "available": True,
                    "url": f"https://web.archive.org/web/{recent_ts}/https://fresh.com",
                    "timestamp": recent_ts,
                }
            }
        }
        with patch(
            "spn_client.client.requests.get",
            return_value=_mock_response(payload),
        ):
            result = wayback.check("https://fresh.com")
        assert result["snapshot_stale"] is False

    def test_custom_stale_days_override(self):
        from datetime import datetime, timedelta, timezone

        # Snapshot from 100 days ago: NOT stale at a lenient 180, but stale at
        # a stricter 90. Both passed explicitly rather than relying on
        # DEFAULT_STALE_DAYS, which is a library fallback, not a policy any
        # test should depend on the exact value of.
        ts = (datetime.now(timezone.utc) - timedelta(days=100)).strftime(
            "%Y%m%d"
        ) + "000000"
        payload = {
            "archived_snapshots": {
                "closest": {
                    "available": True,
                    "url": f"https://web.archive.org/web/{ts}/https://x.com",
                    "timestamp": ts,
                }
            }
        }
        with patch(
            "spn_client.client.requests.get",
            return_value=_mock_response(payload),
        ):
            lenient_result = wayback.check("https://x.com", stale_days=180)
            strict_result = wayback.check("https://x.com", stale_days=90)
        assert lenient_result["snapshot_stale"] is False
        assert strict_result["snapshot_stale"] is True

    def test_archive_url_detected_without_api_call(self):
        # A web.archive.org link is recognized from its embedded timestamp — no
        # archive-of-an-archive lookup. requests.get must not be called.
        from datetime import datetime, timedelta, timezone

        recent = (datetime.now(timezone.utc) - timedelta(days=20)).strftime(
            "%Y%m%d"
        ) + "120000"
        url = f"https://web.archive.org/web/{recent}/https://example.com/article"
        with patch("spn_client.client.requests.get") as mock_get:
            result = wayback.check(url)
        mock_get.assert_not_called()
        assert result["is_archive_url"] is True
        assert result["archived"] is True
        assert result["snapshot_age_days"] == 20
        assert result["snapshot_stale"] is False

    def test_archive_url_stale_flagged(self):
        url = "https://web.archive.org/web/20200101000000/https://old.example.com"
        result = wayback.check(url)
        assert result["is_archive_url"] is True
        assert result["snapshot_stale"] is True

    def test_archive_url_respects_custom_stale_days(self):
        from datetime import datetime, timedelta, timezone

        ts = (datetime.now(timezone.utc) - timedelta(days=100)).strftime(
            "%Y%m%d"
        ) + "000000"
        url = f"https://web.archive.org/web/{ts}/https://example.com"
        # Explicit on both sides rather than relying on DEFAULT_STALE_DAYS —
        # the default is a library fallback, not a policy any test should
        # depend on the exact value of.
        assert wayback.check(url, stale_days=180)["snapshot_stale"] is False
        assert wayback.check(url, stale_days=90)["snapshot_stale"] is True

    def test_non_archive_url_still_queries_api(self):
        # Regression: ordinary URLs must still hit the availability API.
        payload = {"archived_snapshots": {}}
        with patch(
            "spn_client.client.requests.get",
            return_value=_mock_response(payload),
        ) as mock_get:
            wayback.check("https://example.com/normal")
        mock_get.assert_called_once()


class TestCheckCdxFallback:
    """``check(cdx_fallback=True)``: a second opinion from the CDX index when the
    availability answer is "not archived" or "stale". The rows below are the real
    ones measured 2026-09-28 for the NHTSA PDF that motivated it: an old 200
    capture and a later ``warc/revisit`` record with the same digest, which the
    availability API never returns."""

    URL = "https://static.nhtsa.gov/odi/tsbs/2023/MC-10237044-0001.pdf"
    DIGEST = "DMH3E3XE2CGYKJLVEOLHZFIF6WSAFMNS"
    HEADER: ClassVar[list[str]] = [
        "timestamp",
        "original",
        "mimetype",
        "statuscode",
        "digest",
    ]
    OLD_200: ClassVar[list[str]] = [
        "20240812234508",
        URL,
        "application/pdf",
        "200",
        DIGEST,
    ]
    REVISIT: ClassVar[list[str]] = [
        "20260927204213",
        URL,
        "warc/revisit",
        "-",
        DIGEST,
    ]
    # Far enough out that "stale" is decided by the test, not by today's date.
    LENIENT = 36500

    @pytest.fixture(autouse=True)
    def _fresh_pacing_and_breaker(self):
        wayback.reset_rate_limit_state()
        with patch.object(wayback, "_MIN_INTERVAL_SECONDS", 0.0):
            yield
        wayback.reset_rate_limit_state()

    def _availability(self, closest=None):
        return _mock_response(
            {"archived_snapshots": {"closest": closest} if closest else {}}
        )

    def _old_snapshot(self):
        return self._availability(
            {
                "available": True,
                "url": f"http://web.archive.org/web/20240812234508/{self.URL}",
                "timestamp": "20240812234508",
                "status": "200",
            }
        )

    def _cdx(self, rows, *, header=None, text=None):
        m = MagicMock()
        m.status_code = 200
        m.headers = {}
        m.raise_for_status.return_value = None
        data = [header or self.HEADER, *rows]
        m.text = json.dumps(data) if text is None else text
        m.json.return_value = data
        return m

    def _frozen_ages(self):
        """Pin how old a snapshot is: the 2024 capture is 777 days old (its real
        age on 2026-09-28) and anything newer is 1 day old. Without this,
        whether a promoted snapshot is "stale" would depend on the date the
        suite happens to run on."""
        return patch.object(
            wayback,
            "_age_days_from_timestamp",
            side_effect=lambda ts: 777 if ts.startswith("2024") else 1,
        )

    def _check(self, responses, **kwargs):
        with patch("spn_client.client.requests.get", side_effect=responses) as get:
            result = wayback.check(self.URL, cdx_fallback=True, **kwargs)
        return result, get

    def test_it_is_off_by_default(self):
        with patch(
            "spn_client.client.requests.get", return_value=self._availability()
        ) as get:
            result = wayback.check(self.URL)

        assert get.call_count == 1
        assert result == {"url": self.URL, "archived": False}

    def test_a_revisit_of_unchanged_bytes_makes_a_stale_snapshot_current(self):
        """The motivating case. The availability API returns the 2024 capture for
        this URL forever, so every run called it stale and re-submitted it."""
        with self._frozen_ages():
            result, get = self._check(
                [
                    self._old_snapshot(),
                    self._cdx([self.REVISIT]),
                    self._cdx([self.OLD_200]),
                ]
            )

        assert result["archived"] is True
        assert result["found_via"] == "cdx"
        assert result["snapshot_ts"] == "20260927204213"
        assert (
            result["snapshot_url"]
            == f"https://web.archive.org/web/20260927204213/{self.URL}"
        )
        assert result["snapshot_is_revisit"] is True
        # The status is the pointed-at capture's, not the revisit record's "-".
        assert result["snapshot_status"] == "200"
        assert result["snapshot_is_error_capture"] is False
        assert result["snapshot_stale"] is False

        latest_call, verify_call = get.call_args_list[1], get.call_args_list[2]
        assert latest_call.kwargs["params"]["limit"] == "-10"
        assert latest_call.kwargs["params"]["fl"] == wayback._CDX_FIELDS
        assert verify_call.kwargs["params"]["limit"] == "1"
        assert verify_call.kwargs["params"]["filter"] == [
            "statuscode:200",
            f"digest:{self.DIGEST}",
        ]

    def test_staleness_is_recomputed_for_the_promoted_snapshot(self):
        """A promoted snapshot is judged by ``stale_days`` like any other, so a
        caller with a policy is not handed a number computed under a default."""
        with self._frozen_ages():
            result, _ = self._check(
                [
                    self._old_snapshot(),
                    self._cdx([self.REVISIT]),
                    self._cdx([self.OLD_200]),
                ],
                stale_days=0,
            )

        assert result["found_via"] == "cdx"
        assert result["snapshot_stale"] is True

    def test_a_revisit_of_something_never_captured_well_is_not_promoted(self):
        """Left unchecked, a page that has answered 404 for a year would be
        reported freshly archived by its latest revisit record."""
        result, get = self._check(
            [
                self._old_snapshot(),
                self._cdx([self.REVISIT]),
                self._cdx([]),
                self._replay(404),
            ]
        )

        assert get.call_count == 4
        assert "found_via" not in result
        assert result["snapshot_ts"] == "20240812234508"
        assert result["snapshot_stale"] is True

    def _replay(self, status, ts="20260927204213"):
        m = self._cdx([])
        m.status_code = status
        m.url = f"https://web.archive.org/web/{ts}id_/{self.URL}"
        if status >= 400:
            m.raise_for_status.side_effect = requests.exceptions.HTTPError(response=m)
        return m

    def test_a_revisit_with_no_listed_original_is_trusted_if_it_replays(self):
        """content-intelligence#495: the revisit record was the only row."""
        result, get = self._check(
            [
                self._availability(),
                self._cdx([self.REVISIT]),
                self._cdx([]),
                self._replay(200),
            ]
        )

        assert result["archived"] is True
        assert result["snapshot_is_revisit"] is True
        assert result["snapshot_ts"] == "20260927204213"
        assert "id_/" in get.call_args_list[3].args[0]

    def test_a_replay_that_redirects_to_another_capture_is_not_trusted(self):
        result, _ = self._check(
            [
                self._availability(),
                self._cdx([self.REVISIT]),
                self._cdx([]),
                self._replay(200, ts="20200101000000"),
            ]
        )

        assert result["archived"] is False

    def test_an_older_good_capture_is_found_under_a_newer_block_page(self):
        blocked = ["20261001000000", self.URL, "text/html", "403", "OTHER"]
        result, _ = self._check(
            [self._availability(), self._cdx([self.OLD_200, blocked])]
        )

        assert result["archived"] is True
        assert result["snapshot_ts"] == "20240812234508"

    def test_an_error_capture_from_availability_is_replaced_by_an_older_good_one(
        self,
    ):
        blocked = self._availability(
            {
                "available": True,
                "url": f"http://web.archive.org/web/20261001000000/{self.URL}",
                "timestamp": "20261001000000",
                "status": "403",
            }
        )
        result, _ = self._check(
            [blocked, self._cdx([self.OLD_200])], stale_days=self.LENIENT
        )

        assert result["snapshot_ts"] == "20240812234508"
        assert result["snapshot_is_error_capture"] is False

    def test_nothing_newer_leaves_the_availability_answer_alone(self):
        result, get = self._check([self._old_snapshot(), self._cdx([self.OLD_200])])

        assert get.call_count == 2
        assert "found_via" not in result
        assert result["snapshot_ts"] == "20240812234508"

    def test_a_newer_error_capture_does_not_stand_in_for_a_good_older_one(self):
        result, _ = self._check(
            [
                self._old_snapshot(),
                self._cdx(
                    [["20260927000000", self.URL, "text/html", "404", "SOMETHINGELSE"]]
                ),
            ]
        )

        assert "found_via" not in result
        assert result["snapshot_ts"] == "20240812234508"

    def test_no_snapshot_becomes_archived_when_cdx_holds_a_real_capture(self):
        """The second documented failure: an availability answer that is empty
        for a URL that has captures."""
        newer = ["20250601000000", self.URL, "application/pdf", "200", self.DIGEST]
        result, _ = self._check(
            [self._availability(), self._cdx([newer])], stale_days=self.LENIENT
        )

        assert result["archived"] is True
        assert result["found_via"] == "cdx"
        assert result["snapshot_ts"] == "20250601000000"
        assert result["snapshot_status"] == "200"
        assert "snapshot_is_revisit" not in result

    def test_a_promoted_snapshot_carries_none_of_the_replaced_ones_status(self):
        """The old snapshot here was a capture of an error page; the promoted one
        is not, and must not inherit the flag."""
        old_error = self._availability(
            {
                "available": True,
                "url": f"http://web.archive.org/web/20240101000000/{self.URL}",
                "timestamp": "20240101000000",
                "status": "404",
            }
        )
        good = ["20260101000000", self.URL, "application/pdf", "200", self.DIGEST]
        result, _ = self._check([old_error, self._cdx([good])])

        assert result["snapshot_status"] == "200"
        assert result["snapshot_is_error_capture"] is False

    @pytest.mark.parametrize(
        "cdx_answer",
        [
            {"rows": []},
            {"rows": [], "text": ""},
            {"rows": [], "text": "[]\n"},
        ],
        ids=["header-only", "empty-body", "empty-array"],
    )
    def test_no_captures_is_not_an_error_however_cdx_says_it(self, cdx_answer):
        """Observed 2026-09-28: "no captures" is a 200 whose body is ``[]``."""
        cdx = self._cdx(cdx_answer["rows"], text=cdx_answer.get("text"))
        if cdx_answer.get("text") == "[]\n":
            cdx.json.return_value = []
        result, _ = self._check([self._availability(), cdx])

        assert result == {"url": self.URL, "archived": False}

    def test_a_fresh_availability_answer_never_reaches_cdx(self):
        result, get = self._check([self._old_snapshot()], stale_days=self.LENIENT)

        assert get.call_count == 1
        assert result["snapshot_stale"] is False

    def test_a_failed_availability_lookup_does_not_go_on_to_cdx(self):
        result, get = self._check(requests.exceptions.ConnectionError("down"))

        assert result["archived"] is None
        assert all(call.args[0] != wayback._CDX_API for call in get.call_args_list)

    def test_a_cdx_timeout_is_reported_and_changes_nothing_else(self):
        result, get = self._check(
            [self._availability(), requests.exceptions.ReadTimeout("slow")]
        )

        assert result["archived"] is False
        assert (
            "timed out" in result["cdx_error"].lower() or "slow" in result["cdx_error"]
        )
        # One availability request and ONE cdx request: a timeout is not retried.
        assert get.call_count == 2

    def test_cdx_getting_a_503_is_reported_not_raised(self):
        """Observed 2026-09-28: ``503 Temporarily Offline`` after 5.9s."""
        result, _ = self._check([self._old_snapshot(), _error_response(503)])

        assert result["archived"] is True
        assert result["snapshot_ts"] == "20240812234508"
        assert "503" in result["cdx_error"]

    def test_a_non_json_cdx_body_is_named_for_what_it_is(self):
        page = self._cdx([], text="<html>Temporarily Offline</html>")
        page.json.side_effect = ValueError("Expecting value: line 1 column 1")
        result, _ = self._check([self._availability(), page])

        assert (
            result["cdx_error"]
            == "archive.org returned a non-JSON response from the CDX API"
        )

    def test_cdx_gets_its_own_timeout(self):
        _, get = self._check(
            [self._availability(), self._cdx([])], timeout=7, cdx_timeout=123
        )

        assert get.call_args_list[0].kwargs["timeout"] == 7
        assert get.call_args_list[1].kwargs["timeout"] == 123

    def test_a_429_from_cdx_still_counts_toward_the_breaker(self):
        """One attempt, so the retry is given up, but the refusal is not."""
        result, _ = self._check([self._availability(), _rate_limited_response()])

        assert "429" in result["cdx_error"]
        assert wayback._rate_limited_lookups == 1

    def test_a_tripped_breaker_skips_the_lookup(self):
        with patch.object(wayback, "rate_limited_out", side_effect=[False, True]):
            result, get = self._check([self._availability()])

        assert get.call_count == 1
        assert result["cdx_error"].startswith("skipped:")

    def test_secrets_in_the_url_do_not_reach_cdx_error(self):
        url = "https://private.example/doc?api_key=SEKRET"
        with patch(
            "spn_client.client.requests.get",
            side_effect=[
                self._availability(),
                requests.exceptions.ConnectionError(f"failed for {url}"),
            ],
        ):
            result = wayback.check(url, cdx_fallback=True)

        assert "SEKRET" not in result["cdx_error"]

    def test_an_archive_url_is_recognised_without_any_lookup(self):
        archive_url = f"https://web.archive.org/web/20260927204213/{self.URL}"
        with patch("spn_client.client.requests.get") as get:
            result = wayback.check(archive_url, cdx_fallback=True)

        assert result["is_archive_url"] is True
        get.assert_not_called()


class TestWaybackSubmit:
    def test_unauthenticated_submit_success(self):
        resp = _mock_response({})
        with patch(
            "spn_client.client.requests.get",
            return_value=resp,
        ) as mock_get:
            result = wayback.submit("https://example.com")
        assert result["submitted"] is True
        assert result["job_id"] is None
        # No credentials given — falls back to the unauthenticated trigger endpoint.
        mock_get.assert_called_once()
        assert (
            "https://web.archive.org/save/https://example.com"
            in mock_get.call_args[0][0]
        )

    def test_authenticated_submit_success(self):
        resp = _mock_response({"job_id": "spn2-abc123"})
        with patch(
            "spn_client.client.requests.post",
            return_value=resp,
        ) as mock_post:
            result = wayback.submit(
                "https://example.com",
                access_key="AK123",
                secret_key="SK456",
            )
        assert result["submitted"] is True
        assert result["job_id"] == "spn2-abc123"
        headers = mock_post.call_args.kwargs["headers"]
        assert headers["Authorization"] == "LOW AK123:SK456"

    def test_submit_failure_does_not_raise(self):
        with patch(
            "spn_client.client.requests.get",
            side_effect=requests.exceptions.ConnectionError("rate limited"),
        ):
            result = wayback.submit("https://example.com")
        assert result["submitted"] is False
        assert "rate limited" in result["error"]

    def test_submit_authenticated_failure_redacts_secret(self):
        with patch(
            "spn_client.client.requests.post",
            side_effect=requests.exceptions.ConnectionError("auth failed for SK456"),
        ):
            result = wayback.submit(
                "https://example.com",
                access_key="AK123",
                secret_key="SK456",
            )
        assert result["submitted"] is False
        assert "SK456" not in result["error"]


def _rate_limited_response(retry_after="0"):
    """A 429. ``Retry-After: 0`` keeps the shared clock from actually sleeping,
    which is what makes these tests fast; the one test that cares about the
    clock moving passes a real value."""
    m = MagicMock()
    m.status_code = 429
    m.url = "https://archive.org/wayback/available"
    m.headers = {"Retry-After": retry_after}
    return m


def _ok_response():
    m = MagicMock()
    m.status_code = 200
    m.headers = {}
    m.json.return_value = {"archived_snapshots": {}}
    m.raise_for_status.return_value = None
    return m


class TestRateLimitGuard:
    """The guard is process-wide state driven from a resolver thread pool.

    Every test here resets that state first, because it outlives a single test
    exactly the way it outlives a single run — which is the bug the reset in
    ``run_draft_pipeline`` exists to prevent.
    """

    def setup_method(self):
        wayback.reset_rate_limit_state()

    def teardown_method(self):
        wayback.reset_rate_limit_state()

    def test_breaker_trips_when_most_lookups_are_refused(self):
        """A success must not erase other threads' refusals.

        Eight workers against an endpoint refusing four of every five: the run
        is plainly being throttled and the breaker has to trip. Resetting a
        shared counter on success made this run forever, because some thread
        was always succeeding and zeroing the count.
        """
        import concurrent.futures

        counter = itertools.count()
        lock = threading.Lock()

        def flaky_get(*args, **kwargs):
            with lock:
                n = next(counter)
            return _ok_response() if n % 5 == 4 else _rate_limited_response()

        with (
            patch(
                "spn_client.client.requests.get",
                side_effect=flaky_get,
            ),
            patch.object(wayback, "_MIN_INTERVAL_SECONDS", 0.0),
            patch.object(wayback, "_BACKOFF_BASE_SECONDS", 0.0),
            concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool,
        ):
            list(
                pool.map(
                    lambda i: wayback.check(f"https://example.com/{i}"),
                    range(24),
                )
            )

        assert wayback.rate_limited_out() is True

    def test_a_refused_lookup_counts_once_not_once_per_attempt(self):
        """``_CIRCUIT_TRIP_AFTER`` counts lookups, so it must mean lookups.

        Counting each retry inside a lookup tripped the breaker after two URLs
        while the constant said five.
        """
        with (
            patch(
                "spn_client.client.requests.get",
                return_value=_rate_limited_response(),
            ),
            patch.object(wayback, "_MIN_INTERVAL_SECONDS", 0.0),
            patch.object(wayback, "_BACKOFF_BASE_SECONDS", 0.0),
        ):
            wayback.check("https://example.com/one")
            assert wayback._rate_limited_lookups == 1
            assert wayback.rate_limited_out() is False

            for i in range(wayback._CIRCUIT_TRIP_AFTER - 1):
                wayback.check(f"https://example.com/{i}")

        assert wayback._rate_limited_lookups == wayback._CIRCUIT_TRIP_AFTER
        assert wayback.rate_limited_out() is True

    def test_a_429_backs_off_every_thread_not_just_the_one_that_hit_it(self):
        """The backoff has to land on shared state, or it is not a backoff.

        Sleeping inside the failing thread left the other workers calling at
        full pace, so the process never actually slowed down.
        """
        with (
            patch(
                "spn_client.client.requests.get",
                return_value=_rate_limited_response(retry_after="30"),
            ),
            patch.object(wayback, "_MIN_INTERVAL_SECONDS", 0.0),
            patch.object(wayback, "_BACKOFF_BASE_SECONDS", 0.0),
        ):
            before = time.monotonic()
            # One attempt is enough to prove the clock moved; the retries would
            # each sleep out the 30s backoff this test is asserting exists.
            with patch.object(wayback, "_MAX_ATTEMPTS", 1):
                wayback.check("https://example.com/blocked")

        # Retry-After: 30 pushes the shared clock into the future for everyone,
        # not just for the thread that collected the 429.
        assert wayback._blocked_until >= before + 30.0

    def test_reset_clears_a_tripped_breaker(self):
        """Without this, run N+1 in the same process skips every lookup."""
        with (
            patch(
                "spn_client.client.requests.get",
                return_value=_rate_limited_response(),
            ),
            patch.object(wayback, "_MIN_INTERVAL_SECONDS", 0.0),
            patch.object(wayback, "_BACKOFF_BASE_SECONDS", 0.0),
        ):
            for i in range(wayback._CIRCUIT_TRIP_AFTER):
                wayback.check(f"https://example.com/{i}")

        assert wayback.rate_limited_out() is True
        wayback.reset_rate_limit_state()
        assert wayback.rate_limited_out() is False
        assert wayback._blocked_until == 0.0

    def test_a_success_still_returns_normally(self):
        """The budget must not break the ordinary path."""
        with (
            patch(
                "spn_client.client.requests.get",
                return_value=_ok_response(),
            ),
            patch.object(wayback, "_MIN_INTERVAL_SECONDS", 0.0),
        ):
            result = wayback.check("https://example.com")

        assert result["archived"] is False
        assert wayback.rate_limited_out() is False


class TestCheckReportsRateLimited:
    """``check()`` carries the same ``rate_limited`` flag ``submit()`` does, so
    a caller need not match the ``error`` text to tell a refusal from a fault.

    Each test drives the real ``check()`` through ``_paced_get``; only
    ``requests.get`` and the sleeps are patched. The state is process-wide, so
    it is reset on both sides of every test.
    """

    URL = "https://example.com/page"

    def setup_method(self):
        wayback.reset_rate_limit_state()

    def teardown_method(self):
        wayback.reset_rate_limit_state()

    def _check(self, **get_kwargs):
        with (
            patch("spn_client.client.requests.get", **get_kwargs) as mock_get,
            patch.object(wayback.time, "sleep"),
            patch.object(wayback, "_MIN_INTERVAL_SECONDS", 0.0),
            patch.object(wayback, "_BACKOFF_BASE_SECONDS", 0.0),
        ):
            return wayback.check(self.URL), mock_get

    def test_a_lookup_refused_on_every_attempt_is_flagged(self):
        result, mock_get = self._check(return_value=_rate_limited_response())

        assert mock_get.call_count == wayback._MAX_ATTEMPTS
        assert result["archived"] is None
        assert result["rate_limited"] is True
        assert "429" in result["error"]

    def test_a_tripped_breaker_is_flagged_without_a_lookup(self):
        wayback._rate_limited_lookups = wayback._CIRCUIT_TRIP_AFTER

        result, mock_get = self._check(return_value=_ok_response())

        mock_get.assert_not_called()
        assert result["archived"] is None
        assert result["error"].startswith("skipped: archive.org rate limit tripped")
        assert result["rate_limited"] is True

    @pytest.mark.parametrize(
        "get_kwargs",
        [
            lambda: {"side_effect": requests.exceptions.ReadTimeout("slow")},
            lambda: {"side_effect": requests.exceptions.ConnectionError("down")},
            lambda: {"return_value": _error_response(503)},
        ],
        ids=["timeout", "connection-error", "http-503"],
    )
    def test_other_failures_never_carry_the_flag(self, get_kwargs):
        result, _ = self._check(**get_kwargs())

        assert result["archived"] is None
        assert "error" in result
        assert "rate_limited" not in result

    def test_a_good_answer_does_not_carry_the_flag(self):
        answer = _mock_response({"archived_snapshots": {}})
        answer.status_code = 200

        result, _ = self._check(return_value=answer)

        assert result == {"url": self.URL, "archived": False}


class TestNonJsonAvailabilityResponse:
    def setup_method(self):
        wayback.reset_rate_limit_state()

    def teardown_method(self):
        wayback.reset_rate_limit_state()

    def test_non_json_200_is_not_reported_as_a_parse_error(self):
        """Say what arrived, not what the JSON decoder thought of it.

        The raw decoder message sends the reader after a parser bug that isn't
        there — the misdirection reported upstream as akamhy/waybackpy#200.
        """
        m = MagicMock()
        m.status_code = 200
        m.headers = {}
        m.content = b"<html><body>archive.org is temporarily unavailable</body></html>"
        m.json.side_effect = ValueError("Expecting value: line 1 column 1 (char 0)")
        m.raise_for_status.return_value = None

        with (
            patch(
                "spn_client.client.requests.get",
                return_value=m,
            ),
            patch.object(wayback, "_MIN_INTERVAL_SECONDS", 0.0),
        ):
            result = wayback.check("https://example.com")

        assert result["archived"] is None
        assert "non-JSON 200 response" in result["error"]
        assert "Expecting value" not in result["error"]


class TestPacingClock:
    """``_pace()`` actually waits on the shared clock.

    Everything else about the guard is asserted in ``TestRateLimitGuard``, but
    every test there — and the ``neutralise_submit_pacing`` autouse fixture at
    the top of this file — sets the intervals to 0.0, so nothing checks that a
    non-zero interval is honoured. Before this class, the only thing standing
    behind ``_MIN_INTERVAL_SECONDS`` was six unrelated tests in
    ``TestWaybackCheck`` incidentally sitting out the wait and asserting nothing
    about it.

    The clock is left real and ``time.sleep`` is recorded instead of served, so
    these assert the duration ``_pace`` computes without spending it.
    """

    def setup_method(self):
        wayback.reset_rate_limit_state()

    def teardown_method(self):
        wayback.reset_rate_limit_state()

    def test_a_second_call_waits_out_the_minimum_interval(self):
        slept = []
        with (
            patch.object(wayback, "_MIN_INTERVAL_SECONDS", 3.0),
            patch.object(wayback.time, "sleep", side_effect=slept.append),
        ):
            wayback._pace()
            assert slept == [], "The first call of a run has nothing to wait for"
            wayback._pace()

        assert len(slept) == 1, f"Second call did not pace at all: {slept}"
        # Back-to-back, so the wait is the whole interval bar the microseconds
        # spent between the two calls.
        assert 2.9 <= slept[0] <= 3.0, slept

    def test_a_429_from_another_thread_holds_this_one_back(self):
        """The half that makes the backoff process-wide.

        ``TestRateLimitGuard`` proves a 429 pushes ``_blocked_until`` forward;
        this proves a caller that never saw the 429 waits for it. Without both,
        the shared clock could move and be ignored.
        """
        slept = []
        with (
            patch.object(wayback, "_MIN_INTERVAL_SECONDS", 0.0),
            patch.object(wayback.time, "sleep", side_effect=slept.append),
        ):
            wayback._note_rate_limited(30.0)
            wayback._pace()

        assert len(slept) == 1, "A backed-off caller did not wait at all"
        assert 29.0 <= slept[0] <= 30.0, slept

    def test_the_later_of_the_two_deadlines_wins(self):
        """A short interval must not let a caller through a long backoff."""
        slept = []
        with (
            patch.object(wayback, "_MIN_INTERVAL_SECONDS", 3.0),
            patch.object(wayback.time, "sleep", side_effect=slept.append),
        ):
            wayback._note_rate_limited(30.0)
            wayback._pace()

        assert len(slept) == 1, "A backed-off caller did not wait at all"
        assert 29.0 <= slept[0] <= 30.0, (
            f"Waited {slept} — the 3s interval won over the 30s backoff"
        )


class TestSubmitPacing:
    """``submit()`` used to skip the shared clock entirely — it only checked
    the breaker, never called ``_pace()``, and its own 429s never fed back
    into the breaker every other call respects. This class is the coverage
    that gap didn't have before it was closed.
    """

    def setup_method(self):
        wayback.reset_rate_limit_state()

    def teardown_method(self):
        wayback.reset_rate_limit_state()

    def test_submit_paces_apart(self):
        """Overrides this file's autouse zeroing to check a real interval is
        honoured — same pattern as ``TestPacingClock``."""
        slept = []
        with (
            patch.object(wayback, "_ANONYMOUS_SUBMIT_INTERVAL_SECONDS", 20.0),
            patch.object(wayback.time, "sleep", side_effect=slept.append),
            patch(
                "spn_client.client.requests.get",
                return_value=_mock_response({}),
            ),
        ):
            wayback.submit("https://example.com/1")
            wayback.submit("https://example.com/2")
        assert len(slept) == 1, f"second submit() did not pace at all: {slept}"
        assert 19.9 <= slept[0] <= 20.0, slept

    def test_authenticated_submit_uses_the_stricter_documented_interval(self):
        """7/min authenticated (~8.57s) vs 3/min anonymous (20s) — a caller
        with credentials must not be paced as if it had none, or vice versa."""
        slept = []
        with (
            patch.object(wayback, "_AUTHENTICATED_SUBMIT_INTERVAL_SECONDS", 60.0 / 7),
            patch.object(wayback.time, "sleep", side_effect=slept.append),
            patch(
                "spn_client.client.requests.post",
                return_value=_mock_response({"job_id": "x"}),
            ),
        ):
            wayback.submit("https://example.com/1", access_key="AK", secret_key="SK")
            wayback.submit("https://example.com/2", access_key="AK", secret_key="SK")
        assert len(slept) == 1
        assert 8.4 <= slept[0] <= 8.6, slept

    def test_a_429_from_the_capture_endpoint_is_retried_then_reported(self):
        """A confirmed 429 is safe to retry (archive.org's own response says
        nothing was created) — unlike a bare Timeout/ConnectionError, which
        stays a single, unretried attempt (see ``TestSubmitEstablishesWhatItCan``)
        because the request might have already started a capture."""
        resp_429 = _error_response(429)
        resp_429.raise_for_status.side_effect = None  # 429 short-circuits before this
        with (
            patch.object(wayback.time, "sleep"),
            patch("spn_client.client.requests.get", return_value=resp_429) as mock_get,
        ):
            result = wayback.submit("https://example.com/")
        assert mock_get.call_count == wayback._MAX_ATTEMPTS
        assert result["submitted"] is False
        assert result["rate_limited"] is True

    def test_repeated_429s_trip_the_shared_breaker(self):
        """The breaker submit() now feeds is the same one check() reads —
        enough refused submissions must stop a later check() too."""
        resp_429 = _error_response(429)
        with (
            patch.object(wayback.time, "sleep"),
            patch("spn_client.client.requests.get", return_value=resp_429),
        ):
            for _ in range(wayback._CIRCUIT_TRIP_AFTER):
                wayback.submit(f"https://example.com/{_}")
        assert wayback.rate_limited_out() is True


def _json_response(payload, status_code=200, content=b"{}"):
    """A 200 carrying JSON, as the job-status endpoint returns."""
    m = MagicMock()
    m.status_code = status_code
    m.headers = {}
    m.content = content
    m.json.return_value = payload
    m.raise_for_status.return_value = None
    return m


def _error_response(status_code):
    """A response whose ``raise_for_status`` raises, carrying itself as
    ``.response`` the way ``requests`` does."""
    m = MagicMock()
    m.status_code = status_code
    m.headers = {}
    m.raise_for_status.side_effect = requests.HTTPError(
        f"{status_code} Client Error", response=m
    )
    return m


class TestRefusedConnectionsCountTowardABreaker:
    """A refused connect is counted per call, on a breaker of its own, so a run
    stops submitting into a refusal window. DNS failures and timeouts are not
    refusals and are not counted. A 429 stays on its own counter."""

    @pytest.fixture(autouse=True)
    def _fresh_clock(self):
        wayback.reset_rate_limit_state()
        yield
        wayback.reset_rate_limit_state()

    def test_a_run_stops_submitting_after_repeated_refused_calls(self):
        with (
            patch.object(wayback.time, "sleep"),
            patch("spn_client.client.requests.get", side_effect=_refused_connect()),
        ):
            for i in range(wayback._REFUSED_TRIP_AFTER):
                wayback.submit(f"https://example.com/{i}")
        assert wayback.rate_limited_out() is True
        with patch("spn_client.client.requests.get") as get:
            later = wayback.submit("https://example.com/later")
        assert get.call_count == 0
        assert later["submitted"] is False

    def test_a_refused_lookup_counts_once_however_many_attempts(self):
        # check() makes _MAX_ATTEMPTS attempts; one all-refused lookup is one
        # refused call, so two lookups must not yet trip a threshold of three.
        with (
            patch.object(wayback.time, "sleep"),
            patch("spn_client.client.requests.get", side_effect=_refused_connect()),
        ):
            for i in range(2):
                wayback.check(f"https://example.com/{i}")
        assert wayback.rate_limited_out() is False

    def test_a_refused_lookup_is_not_retried(self):
        ok = MagicMock(status_code=200, headers={}, url="https://example.com/")
        ok.raise_for_status.return_value = None
        with (
            patch.object(wayback.time, "sleep"),
            patch(
                "spn_client.client.requests.get", side_effect=[_refused_connect(), ok]
            ) as get,
            pytest.raises(requests.exceptions.ConnectionError),
        ):
            wayback._paced_get(wayback._AVAILABILITY_API, 5, params={"url": "x"})
        assert get.call_count == 1

    @pytest.mark.parametrize(
        "exc",
        [
            requests.exceptions.ConnectionError("Failed to resolve 'web.archive.org'"),
            requests.exceptions.ReadTimeout("read timed out"),
        ],
    )
    def test_a_dns_failure_or_timeout_is_not_counted(self, exc):
        with (
            patch.object(wayback.time, "sleep"),
            patch("spn_client.client.requests.get", side_effect=exc),
        ):
            for i in range(wayback._REFUSED_TRIP_AFTER + 2):
                try:
                    wayback.submit(f"https://example.com/{i}")
                except requests.exceptions.RequestException:
                    pass
        assert wayback.rate_limited_out() is False

    def test_reset_clears_the_refusal_count(self):
        with (
            patch.object(wayback.time, "sleep"),
            patch("spn_client.client.requests.get", side_effect=_refused_connect()),
        ):
            for i in range(wayback._REFUSED_TRIP_AFTER):
                wayback.submit(f"https://example.com/{i}")
        assert wayback.rate_limited_out() is True
        wayback.reset_rate_limit_state()
        assert wayback.rate_limited_out() is False


class TestSubmitEstablishesWhatItCan:
    """A submission that returns a snapshot URL is not the same fact as one that
    returns nothing, and ``submitted: True`` was recording them identically."""

    ARCHIVE = "https://web.archive.org/web/20260905121627/https://example.com/"

    def test_authenticated_path_rejects_an_unexpected_redirect(self):
        """The authenticated endpoint answers with a JSON body, never a
        redirect — unlike the anonymous path, where the redirect *is* the
        mechanism. A 3xx here is surfaced as a failure, not silently followed
        into whatever ``resp.json()`` makes of a redirect body."""
        resp = _mock_response({"job_id": "spn2-x"})
        resp.is_redirect = True
        resp.status_code = 302
        with patch("spn_client.client.requests.post", return_value=resp):
            result = wayback.submit(
                "https://example.com/", access_key="AK", secret_key="SK"
            )
        assert result["submitted"] is False
        assert "redirect" in result["error"]

    def test_the_redirect_target_is_kept_as_the_snapshot(self):
        """The unauthenticated endpoint captures inline and 302s to the result.

        Measured against the live service 2026-09-05: one hop from
        ``/save/<url>`` to a ``/web/<ts>/<url>`` minted seconds earlier. The old
        code followed that redirect and discarded ``resp.url``, so the pipeline
        threw away a finished answer and told the author to wait a run for it.
        """
        with patch(
            "spn_client.client.requests.get",
            return_value=_mock_response({}, url=self.ARCHIVE),
        ):
            result = wayback.submit("https://example.com/")

        assert result["submitted"] is True
        assert result["archived"] is True
        assert result["snapshot_url"] == self.ARCHIVE
        assert result["snapshot_ts"] == "20260905121627"

    def test_a_submission_that_names_no_snapshot_does_not_claim_one(self):
        """No redirect to a snapshot means nothing was established."""
        with patch(
            "spn_client.client.requests.get",
            return_value=_mock_response({}, url="https://web.archive.org/save/x"),
        ):
            result = wayback.submit("https://example.com/")

        assert result["submitted"] is True
        assert result["archived"] is False
        assert "snapshot_url" not in result

    def test_freshness_is_measured_not_assumed(self):
        """A save can redirect to a pre-existing snapshot rather than a new one.

        Stamping "captured just now" on whatever the redirect lands on would
        turn a four-year-old copy into a fresh one in the report.
        """
        old = "https://web.archive.org/web/20200101000000/https://example.com/"
        with patch(
            "spn_client.client.requests.get",
            return_value=_mock_response({}, url=old),
        ):
            result = wayback.submit("https://example.com/")

        assert result["archived"] is True
        assert result["snapshot_age_days"] > 180
        assert result["snapshot_stale"] is True

    def test_an_authenticated_submission_returns_a_job_not_a_snapshot(self):
        with patch(
            "spn_client.client.requests.post",
            return_value=_mock_response({"job_id": "spn2-abc123"}),
        ):
            result = wayback.submit(
                "https://example.com/", access_key="AK", secret_key="SK"
            )

        assert result["job_id"] == "spn2-abc123"
        assert result["archived"] is False

    def test_a_read_timeout_is_not_reported_as_a_refusal(self):
        """Observed live 2026-09-05: a 30s read timeout on a save archive.org
        had almost certainly accepted. We stopped listening; that is not the
        same fact as archive.org saying no, and reporting it as one is the same
        overstatement as calling a submission "archived"."""
        with patch(
            "spn_client.client.requests.get",
            side_effect=requests.exceptions.ReadTimeout("Read timed out."),
        ):
            result = wayback.submit("https://example.com/")
        assert result["submitted"] is False
        assert result["outcome_unknown"] is True

    def test_a_connection_refusal_is_a_refusal(self):
        """The other side of the same line: this one really did fail."""
        with patch(
            "spn_client.client.requests.get",
            side_effect=requests.exceptions.ConnectionError("refused"),
        ):
            result = wayback.submit("https://example.com/")
        assert result["submitted"] is False
        assert "outcome_unknown" not in result

    def test_a_failed_submission_still_reports_a_job_id_key(self):
        """Callers read ``job_id`` unconditionally; a failure must not KeyError."""
        with patch(
            "spn_client.client.requests.get",
            side_effect=requests.exceptions.ConnectionError("boom"),
        ):
            result = wayback.submit("https://example.com/")
        assert result["submitted"] is False
        assert result["job_id"] is None


class TestARefusalArrivesAs200:
    """archive.org answers a capture request it will not run with HTTP 200 and a
    JSON body saying ``status: "error"``. ``submit()`` read only ``job_id`` and
    ``message``, so it reported ``submitted: True`` — see "A refusal can arrive
    as a 200" in its docstring for the evidence behind this body's shape."""

    # The message text was observed live 2026-09-27; the surrounding fields are
    # as jordibrouwer/nextdash, meedan/pender and MKRWW/wortlaut record them.
    DAILY_CAP: ClassVar[dict[str, str]] = {
        "status": "error",
        "status_ext": "error:too-many-daily-captures",
        "message": (
            "This URL has been already captured 1 times today, which is a "
            "daily limit we have set for that Resource type. Please try again "
            'tomorrow. Please email us at "info@archive.org" if you would like '
            "to discuss this more."
        ),
    }

    def _submit(self, payload, **kwargs):
        with patch(
            "spn_client.client.requests.post", return_value=_mock_response(payload)
        ):
            return wayback.submit(
                "https://example.com/doc.pdf",
                access_key="AK",
                secret_key="SK456",
                **kwargs,
            )

    def test_a_daily_cap_refusal_is_a_refusal_not_an_acceptance(self):
        result = self._submit(self.DAILY_CAP)

        assert result["submitted"] is False
        assert result["job_id"] is None
        assert result["archived"] is False
        assert "already captured 1 times today" in result["error"]
        assert result["error_summary"].startswith("archive.org refused the request: ")
        assert "already captured 1 times today" in result["error_summary"]
        # A refusal is not a timeout and not a 429; neither flag applies.
        assert "outcome_unknown" not in result
        assert "rate_limited" not in result

    def test_the_code_and_its_category_are_surfaced_like_a_failed_job(self):
        result = self._submit(self.DAILY_CAP)

        assert result["error_code"] == "error:too-many-daily-captures"
        assert result["retry_category"] == wayback.categorize_job_error(
            "error:too-many-daily-captures"
        )

    def test_a_status_ext_with_no_job_is_a_refusal_even_without_a_status_field(self):
        """The field names rest on other clients' records, not a capture of
        ours, so either marker is enough."""
        result = self._submit(
            {"status_ext": "error:blocked-url", "message": "This URL is excluded."}
        )

        assert result["submitted"] is False
        assert result["error_code"] == "error:blocked-url"
        assert result["retry_category"] == "permanent"

    def test_an_unrecognized_code_is_none_not_permanent(self):
        result = self._submit({"status": "error", "status_ext": "error:brand-new-2027"})

        assert result["submitted"] is False
        assert result["error_code"] == "error:brand-new-2027"
        assert result["retry_category"] is None
        # No message, so the code itself is the explanation on offer.
        assert result["error"] == "error:brand-new-2027"

    def test_an_error_that_names_no_code_or_message_still_says_so(self):
        result = self._submit({"status": "error"})

        assert result["submitted"] is False
        assert result["error_code"] is None
        assert result["retry_category"] is None
        assert result["error"] == "archive.org reported an unspecified error"
        assert result["error_summary"] == "archive.org refused the request"

    def test_an_exception_field_is_the_last_resort_explanation(self):
        result = self._submit({"status": "error", "exception": "worker crashed"})

        assert result["error"] == "worker crashed"

    def test_a_queued_job_is_not_a_refusal(self):
        result = self._submit({"url": "https://example.com/", "job_id": JOB_ID})

        assert result["submitted"] is True
        assert result["job_id"] == JOB_ID
        assert "error" not in result
        assert "error_code" not in result

    def test_a_pending_status_with_a_job_is_not_a_refusal(self):
        result = self._submit({"status": "pending", "job_id": JOB_ID})

        assert result["submitted"] is True
        assert result["job_id"] == JOB_ID

    def test_the_accepted_but_no_capture_body_is_unchanged(self):
        """The one shape that legitimately is "accepted, nothing started": a
        ``job_id`` of null and a ``message``, with no ``status`` at all. Measured
        live 2026-09-06 (see ``_capture_params``); it must keep reading as it
        did, or this change would be re-labelling a case it has no evidence for."""
        result = self._submit(
            {
                "url": "https://example.com/",
                "job_id": None,
                "message": (
                    "The same snapshot had been made 177 hours, 9 minutes ago. "
                    "You can make new capture of this URL after 4320 hours."
                ),
            }
        )

        assert result["submitted"] is True
        assert result["job_id"] is None
        assert (
            "accepted the request without starting a capture"
            in (result["error_summary"])
        )
        assert "error_code" not in result
        assert "retry_category" not in result

    def test_a_refusal_message_is_scrubbed_of_every_secret_the_call_carries(self):
        """archive.org's message can echo what it was sent. Every path that
        returns its words redacts the same set as the transport-failure path."""
        payload = {
            "status": "error",
            "status_ext": "error:bad-request",
            "message": (
                "bad request for https://example.com/?api_key=KEYVAL "
                "auth SK456 login PW789 cookie SESSION=abc"
            ),
        }
        result = self._submit(
            payload, target_password="PW789", capture_cookie="SESSION=abc"
        )

        for text in (result["error"], result["error_summary"]):
            for secret in ("KEYVAL", "SK456", "PW789", "SESSION=abc"):
                assert secret not in text
            assert "[REDACTED]" in text


class TestCheckJobStatus:
    """Reading the outcome of an SPN2 capture."""

    JOB = "spn2-abc123"

    def setup_method(self):
        wayback.reset_rate_limit_state()

    def teardown_method(self):
        wayback.reset_rate_limit_state()

    def _call(self, response=None, side_effect=None, **kwargs):
        opts = {"access_key": "AK", "secret_key": "SK"}
        opts.update(kwargs)
        with (
            patch(
                "spn_client.client.requests.get",
                return_value=response,
                side_effect=side_effect,
            ) as mock_get,
            patch.object(wayback, "_MIN_INTERVAL_SECONDS", 0.0),
            patch.object(wayback, "_BACKOFF_BASE_SECONDS", 0.0),
        ):
            return wayback.check_job_status(self.JOB, **opts), mock_get

    def test_success_builds_the_snapshot_url_from_the_answer(self):
        result, _ = self._call(
            _json_response(
                {
                    "status": "success",
                    "job_id": JOB_ID,
                    "timestamp": "20260905121627",
                    "original_url": "https://example.com/",
                }
            )
        )
        assert result["state"] == "success"
        assert (
            result["snapshot_url"]
            == "https://web.archive.org/web/20260905121627/https://example.com/"
        )
        assert result["snapshot_ts"] == "20260905121627"

    @pytest.mark.parametrize("http_status, is_error", [(200, False), (403, True)])
    def test_success_reports_the_status_that_was_captured(self, http_status, is_error):
        """content-intelligence#494: a job can succeed at capturing a block page."""
        result, _ = self._call(
            _mock_response(
                {
                    "status": "success",
                    "timestamp": "20261112000000",
                    "original_url": "https://example.com/a.pdf",
                    "http_status": http_status,
                }
            )
        )

        assert result["snapshot_status"] == str(http_status)
        assert result["snapshot_is_error_capture"] is is_error

    def test_success_without_a_timestamp_does_not_invent_a_url(self):
        """Half an answer is not an answer. A fabricated snapshot URL is worse
        than admitting we cannot name one — the author would click it."""
        result, _ = self._call(_json_response({"status": "success"}))
        assert result["state"] == "unknown"
        assert "snapshot_url" not in result

    def test_pending_is_pending(self):
        result, _ = self._call(_json_response({"status": "pending"}))
        assert result["state"] == "pending"
        assert result["resources"] is None

    def test_pending_surfaces_partial_resources_when_present(self):
        result, _ = self._call(
            _json_response(
                {"status": "pending", "resources": ["https://example.com/style.css"]}
            )
        )
        assert result["resources"] == ["https://example.com/style.css"]

    def test_failed_surfaces_resources_when_present(self):
        result, _ = self._call(
            _json_response(
                {
                    "status": "error",
                    "status_ext": "error:filesize-limit",
                    "resources": [],
                }
            )
        )
        assert result["resources"] == []

    def test_failed_resources_is_none_when_absent(self):
        result, _ = self._call(
            _json_response({"status": "error", "status_ext": "error:no-access"})
        )
        assert result["resources"] is None

    def test_an_error_reports_archive_orgs_own_reason(self):
        result, _ = self._call(
            _json_response(
                {
                    "status": "error",
                    "status_ext": "error:invalid-url-syntax",
                    "message": "Cannot resolve host example.invalid.",
                }
            )
        )
        assert result["state"] == "failed"
        assert result["reason"] == "Cannot resolve host example.invalid."

    def test_an_error_falls_back_through_the_optional_fields(self):
        """SPN2 spreads the explanation over message/status_ext/exception and
        does not always send the friendliest one."""
        result, _ = self._call(
            _json_response({"status": "error", "status_ext": "error:no-access"})
        )
        assert result["state"] == "failed"
        assert result["reason"] == "error:no-access"

    def test_an_unrecognized_status_is_unknown_not_failed(self):
        result, _ = self._call(_json_response({"status": "something-new"}))
        assert result["state"] == "unknown"
        assert "something-new" in result["reason"]

    def test_error_surfaces_the_raw_code_and_its_retry_category(self):
        result, _ = self._call(
            _json_response(
                {"status": "error", "status_ext": "error:too-many-daily-captures"}
            )
        )
        assert result["error_code"] == "error:too-many-daily-captures"
        # A per-URL cap: this URL waits for the reset, the run carries on. See
        # the comment on its entry in _JOB_ERROR_CATEGORIES.
        assert result["retry_category"] == "transient"

    def test_error_with_no_status_ext_has_no_code_or_category(self):
        result, _ = self._call(
            _json_response({"status": "error", "message": "something went wrong"})
        )
        assert result["error_code"] is None
        assert result["retry_category"] is None

    def test_success_surfaces_screenshot_duration_resources_and_outlinks(self):
        result, _ = self._call(
            _json_response(
                {
                    "status": "success",
                    "timestamp": "20260905121627",
                    "original_url": "https://example.com/",
                    "screenshot": "https://web.archive.org/web/.../screenshot.png",
                    "duration_sec": 4.2,
                    "resources": ["https://example.com/style.css"],
                    "outlinks": {"https://example.com/other": "spn2-def456"},
                }
            )
        )
        assert (
            result["screenshot_url"] == "https://web.archive.org/web/.../screenshot.png"
        )
        assert result["duration_seconds"] == 4.2
        assert result["resources"] == ["https://example.com/style.css"]
        assert result["outlinks"] == {"https://example.com/other": "spn2-def456"}

    def test_success_fields_are_none_when_not_returned(self):
        """A caller that didn't ask for a screenshot/outlinks must not see a
        stale value from some other job — these are always present, never
        just missing, so a caller can rely on the key existing."""
        result, _ = self._call(
            _json_response(
                {
                    "status": "success",
                    "timestamp": "20260905121627",
                    "original_url": "https://example.com/",
                }
            )
        )
        assert result["screenshot_url"] is None
        assert result["duration_seconds"] is None
        assert result["resources"] is None
        assert result["outlinks"] is None

    def test_a_non_json_answer_says_what_arrived(self):
        """Same misdirection guard as the availability API: reporting the JSON
        decoder's complaint sends the reader hunting for a parser bug."""
        resp = _json_response({}, content=b"x" * 512)
        resp.json.side_effect = ValueError("Expecting value: line 1 column 1")
        result, _ = self._call(resp)
        assert result["state"] == "unknown"
        assert "non-JSON" in result["reason"]
        assert "512 bytes" in result["reason"]
        assert "Expecting value" not in result["reason"]

    def test_a_401_is_reported_as_unknown_not_as_a_failed_capture(self):
        """Verified against the live endpoint 2026-09-05: it answers 401 to an
        unauthenticated caller and to a wrong credential alike. Rendering that
        as "the capture failed" would blame archive.org for our own config."""
        result, _ = self._call(_error_response(401))
        assert result["state"] == "unknown"
        assert "401" in result["reason"]
        assert "unknown, not failed" in result["reason"]

    def test_a_transport_error_never_raises(self):
        result, _ = self._call(
            side_effect=requests.exceptions.ConnectionError("connection reset")
        )
        assert result["state"] == "unknown"
        assert result["reason"]

    def test_the_reason_is_a_sentence_and_the_raw_error_is_kept_beside_it(self):
        """A real run put this in the report verbatim:

            HTTPSConnectionPool(host='web.archive.org', port=443): Max retries
            exceeded with url: /save/status/... (Caused by NewConnectionError(
            ... [WinError 10061] ...))

        That is a debugger's string in a document written for someone deciding
        what to publish. The sentence goes in the report; the raw text stays
        available for whoever is actually debugging.
        """
        result, _ = self._call(
            side_effect=requests.exceptions.ConnectionError(
                "HTTPSConnectionPool(host='web.archive.org', port=443): Max "
                "retries exceeded (Caused by NewConnectionError(...WinError 10061...))"
            )
        )
        assert result["reason"] == (
            "could not reach archive.org about this capture — the connection "
            "was refused, dropped, or the host did not resolve"
        )
        assert "HTTPSConnectionPool" not in result["reason"]
        assert "HTTPSConnectionPool" in result["raw_error"]

    def test_a_timeout_says_so_in_words(self):
        result, _ = self._call(
            side_effect=requests.exceptions.ReadTimeout("Read timed out.")
        )
        assert "did not answer" in result["reason"]

    def test_the_secret_is_redacted_out_of_an_error(self):
        result, _ = self._call(
            side_effect=requests.exceptions.ConnectionError("auth failed for SK456"),
            secret_key="SK456",
        )
        assert "SK456" not in result["reason"]

    def test_no_credentials_means_no_call_at_all(self):
        """The endpoint is credential-only (probed 2026-09-05), so asking
        without them spends pacing budget to be told 401."""
        result, mock_get = self._call(
            _json_response({"status": "pending"}), access_key=None, secret_key=None
        )
        assert result["state"] == "not_checked"
        assert "requires credentials" in result["reason"]
        mock_get.assert_not_called()

    def test_no_job_id_means_no_call_at_all(self):
        with patch("spn_client.client.requests.get") as mock_get:
            result = wayback.check_job_status(None, access_key="AK", secret_key="SK")
        assert result["state"] == "not_checked"
        mock_get.assert_not_called()

    def test_a_tripped_breaker_skips_the_lookup(self):
        wayback._rate_limited_lookups = wayback._CIRCUIT_TRIP_AFTER
        result, mock_get = self._call(_json_response({"status": "pending"}))
        assert result["state"] == "not_checked"
        assert "rate limit tripped" in result["reason"]
        mock_get.assert_not_called()

    def test_the_authorization_header_is_sent(self):
        _, mock_get = self._call(_json_response({"status": "pending"}))
        headers = mock_get.call_args.kwargs["headers"]
        assert headers["Authorization"] == "LOW AK:SK"
        assert headers["Accept"] == "application/json"


class TestCaptureOptions:
    """What we deliberately ask Save Page Now to do, and deliberately do not."""

    def _post(self, **kwargs):
        with patch(
            "spn_client.client.requests.post",
            return_value=_mock_response({"job_id": "spn2-x"}),
        ) as mock_post:
            wayback.submit(
                "https://example.com/", access_key="AK", secret_key="SK", **kwargs
            )
        return mock_post.call_args.kwargs["data"]

    def test_error_pages_are_not_archived(self):
        """`capture_all` defaults ON in archive.org's own form, and ON means
        "archive it even if it answers 4xx/5xx". For a citation that manufactures
        a false archive: a source that 403s the capture would get its block page
        saved, and the next run would report the citation as archived."""
        assert self._post()["capture_all"] == "0"

    def test_archive_org_is_not_asked_to_re_decide_what_to_capture(self):
        """``if_not_archived_within`` looks like a fit for
        ``wayback_snapshot_stale_days`` and is not. Live 2026-09-06 it made
        archive.org answer ``job_id: null`` with "The same snapshot had been made
        177 hours ago" while the identical request without it captured — so it
        only ever removes information, and it is a second gate on a decision this
        pass has already made."""
        assert "if_not_archived_within" not in self._post(stale_days=180)

    def test_an_accepted_request_that_starts_no_capture_says_why(self):
        """archive.org answers 200 with a null job_id and an explanation."""
        with patch(
            "spn_client.client.requests.post",
            return_value=_mock_response(
                {
                    "url": "https://example.com/",
                    "job_id": None,
                    "message": "The same snapshot had been made 177 hours ago.",
                }
            ),
        ):
            result = wayback.submit(
                "https://example.com/", access_key="AK", secret_key="SK"
            )
        assert result["submitted"] is True
        assert result["job_id"] is None
        assert "177 hours ago" in result["error_summary"]

    def test_nothing_emails_the_operator_or_touches_their_archive(self):
        """A run submits many citations. `email_result` and `wacz` would each
        send mail per capture, and `wm-save-mywebarchive` writes to the
        operator's own account — none of those are side effects a review gets to
        cause on its own."""
        data = self._post()
        for never in ("email_result", "wacz", "wm-save-mywebarchive"):
            assert never not in data

    def test_no_outlink_or_screenshot_load_is_added(self):
        data = self._post()
        assert "capture_outlinks" not in data
        assert "capture_screenshot" not in data

    def test_the_url_is_still_sent(self):
        assert self._post()["url"] == "https://example.com/"

    def test_default_timeout_covers_archive_orgs_documented_capture_ceiling(self):
        """archive.org's own SPN2 docs list a 2-minute max capture duration on
        the synchronous anonymous path; a shorter client default risks cutting
        off a slow-but-legitimate capture."""
        with patch(
            "spn_client.client.requests.post",
            return_value=_mock_response({"job_id": "spn2-x"}),
        ) as mock_post:
            wayback.submit("https://example.com/", access_key="AK", secret_key="SK")
        assert mock_post.call_args.kwargs["timeout"] == 120

    def test_capture_screenshot_is_opt_in(self):
        assert self._post(capture_screenshot=True)["capture_screenshot"] == "1"

    def test_outlinks_availability_is_opt_in(self):
        assert self._post(outlinks_availability=True)["outlinks_availability"] == "1"

    def test_skip_first_archive_is_opt_in(self):
        assert self._post(skip_first_archive=True)["skip_first_archive"] == "1"

    def test_js_behavior_timeout_is_forwarded(self):
        assert self._post(js_behavior_timeout=15)["js_behavior_timeout"] == "15"

    def test_target_username_and_password_are_forwarded(self):
        data = self._post(target_username="alice", target_password="hunter2")
        assert data["target_username"] == "alice"
        assert data["target_password"] == "hunter2"

    def test_target_password_is_redacted_out_of_an_error(self):
        """The same treatment ``secret_key`` already gets — a page-login
        credential is just as much a secret as the S3 key pair."""
        with patch(
            "spn_client.client.requests.post",
            side_effect=requests.exceptions.ConnectionError(
                "login failed with password hunter2"
            ),
        ):
            result = wayback.submit(
                "https://example.com/",
                access_key="AK",
                secret_key="SK",
                target_password="hunter2",
            )
        assert "hunter2" not in result["error"]

    def test_capture_cookie_and_user_agent_are_forwarded(self):
        data = self._post(capture_cookie="session=abc123", use_user_agent="MyBot/1.0")
        assert data["capture_cookie"] == "session=abc123"
        assert data["use_user_agent"] == "MyBot/1.0"

    def test_delay_wb_availability_is_opt_in(self):
        assert "delay_wb_availability" not in self._post()
        assert self._post(delay_wb_availability=True)["delay_wb_availability"] == "1"

    def test_capture_cookie_is_redacted_out_of_an_error(self):
        """A session cookie for the *target page* is just as much a secret as
        the S3 key pair or a target_password — it can carry a login session."""
        with patch(
            "spn_client.client.requests.post",
            side_effect=requests.exceptions.ConnectionError(
                "capture failed, cookie session=abc123 rejected"
            ),
        ):
            result = wayback.submit(
                "https://example.com/",
                access_key="AK",
                secret_key="SK",
                capture_cookie="session=abc123",
            )
        assert "abc123" not in result["error"]


class TestSubmitHonoursTheBreaker:
    def setup_method(self):
        wayback.reset_rate_limit_state()

    def teardown_method(self):
        wayback.reset_rate_limit_state()

    def test_a_tripped_breaker_stops_submissions_too(self):
        """Submissions used to ignore the breaker entirely: once five lookups
        had been refused the availability API went quiet while Save Page Now —
        the more expensive call, since it starts a real capture — kept firing."""
        wayback._rate_limited_lookups = wayback._CIRCUIT_TRIP_AFTER
        with (
            patch("spn_client.client.requests.get") as mock_get,
            patch("spn_client.client.requests.post") as mock_post,
        ):
            result = wayback.submit("https://example.com/")
        mock_get.assert_not_called()
        mock_post.assert_not_called()
        assert result["submitted"] is False
        assert result["rate_limited"] is True
        assert result["archived"] is False

    def test_an_untripped_breaker_submits_normally(self):
        with patch(
            "spn_client.client.requests.get",
            return_value=_mock_response({}),
        ) as mock_get:
            result = wayback.submit("https://example.com/")
        mock_get.assert_called_once()
        assert result["submitted"] is True


class TestCaptureCapacity:
    """archive.org will say how much capacity the account has. Every concurrency
    number governing archiving was otherwise invented."""

    def setup_method(self):
        wayback.reset_rate_limit_state()

    def teardown_method(self):
        wayback.reset_rate_limit_state()

    LIVE: ClassVar = {
        "processing": 0,
        "available": 3,
        "daily_captures": 49,
        "daily_captures_limit": 30000,
    }

    def _call(self, payload=None, side_effect=None, **kw):
        opts = {"access_key": "AK", "secret_key": "SK"}
        opts.update(kw)
        with (
            patch(
                "spn_client.client.requests.get",
                # `is not None`, not truthiness: an explicitly empty payload
                # ({}) must still build a real response — it's testing "a
                # 200 with no useful fields", not "no response configured".
                # (Found by the narrowed except in capture_capacity(): {}
                # used to silently fall through to `side_effect=None,
                # return_value=None`, which crashed _paced_get on
                # `resp.status_code` and was masked by the broad except that
                # used to be there — the test passed for an unrelated
                # reason.)
                return_value=_json_response(payload) if payload is not None else None,
                side_effect=side_effect,
            ) as mock_get,
            patch.object(wayback, "_MIN_INTERVAL_SECONDS", 0.0),
        ):
            return wayback.capture_capacity(**opts), mock_get

    def test_the_real_payload_shape_parses(self):
        """Measured live 2026-09-06 — this is verbatim what archive.org sent."""
        cap, _ = self._call(self.LIVE)
        assert cap["known"] is True
        assert cap["available"] == 3
        assert cap["daily_captures"] == 49
        assert cap["daily_captures_limit"] == 30000
        assert cap["daily_exhausted"] is False

    def test_an_exhausted_quota_is_recognised(self):
        cap, _ = self._call({**self.LIVE, "daily_captures": 30000})
        assert cap["daily_exhausted"] is True

    def test_unknown_never_collapses_into_exhausted(self):
        """ "We could not find out" must not stop the run archiving."""
        cap, _ = self._call({})
        assert cap["daily_exhausted"] is False
        assert cap["available"] is None

    def test_no_credentials_means_no_call(self):
        cap, mock_get = self._call(self.LIVE, access_key=None, secret_key=None)
        assert cap["known"] is False
        assert "authenticated" in cap["reason"]
        mock_get.assert_not_called()

    def test_a_tripped_breaker_skips_the_lookup(self):
        wayback._rate_limited_lookups = wayback._CIRCUIT_TRIP_AFTER
        cap, mock_get = self._call(self.LIVE)
        assert cap["known"] is False
        mock_get.assert_not_called()

    def test_a_transport_failure_is_a_sentence_not_a_stack(self):
        cap, _ = self._call(side_effect=requests.exceptions.ConnectionError("boom"))
        assert cap["known"] is False
        assert "could not reach archive.org" in cap["reason"]


class TestJobStatusSharesTheOneRateLimitScheme:
    """archive.org throttles per IP, not per endpoint.

    The job-status endpoint is a second archive.org caller added to a module
    that already had pacing, backoff and a circuit breaker. Giving it its own
    would mean two schemes each pacing against half the real request rate —
    which is how you get rate-limited while believing you are being polite.
    These tests pin it to the existing one.
    """

    def setup_method(self):
        wayback.reset_rate_limit_state()

    def teardown_method(self):
        wayback.reset_rate_limit_state()

    def test_refusals_come_out_of_the_one_shared_breaker_budget(self):
        """Three refused availability lookups plus two refused status lookups
        trip the breaker at five. Two separate budgets would not trip at all."""
        with (
            patch(
                "spn_client.client.requests.get",
                return_value=_rate_limited_response(),
            ),
            patch.object(wayback, "_MIN_INTERVAL_SECONDS", 0.0),
            patch.object(wayback, "_BACKOFF_BASE_SECONDS", 0.0),
        ):
            for i in range(3):
                wayback.check(f"https://example.com/{i}")
            assert wayback.rate_limited_out() is False
            for i in range(2):
                wayback.check_job_status(f"spn2-{i}", access_key="AK", secret_key="SK")

        assert wayback._rate_limited_lookups == wayback._CIRCUIT_TRIP_AFTER
        assert wayback.rate_limited_out() is True

    def test_a_429_from_a_status_call_backs_off_every_other_caller(self):
        """The backoff clock is shared, so a throttled status call slows the
        availability lookups too — not just itself."""
        with (
            patch(
                "spn_client.client.requests.get",
                return_value=_rate_limited_response(retry_after="30"),
            ),
            patch.object(wayback, "_MIN_INTERVAL_SECONDS", 0.0),
            patch.object(wayback, "_BACKOFF_BASE_SECONDS", 0.0),
            patch.object(wayback, "_MAX_ATTEMPTS", 1),
        ):
            before = time.monotonic()
            wayback.check_job_status(JOB_ID, access_key="AK", secret_key="SK")

        assert wayback._blocked_until >= before + 30.0


class TestSnapshotRawUrl:
    """``id_`` serves the original captured bytes; the ordinary form serves them
    wrapped in archive.org's banner and its wombat.js URL rewriter."""

    def test_the_id_form_is_produced(self):
        got = wayback.snapshot_raw_url(
            "http://web.archive.org/web/20260905123736/https://example.org/a"
        )
        assert got == (
            "https://web.archive.org/web/20260905123736id_/https://example.org/a"
        )

    def test_a_non_snapshot_url_yields_nothing(self):
        assert wayback.snapshot_raw_url("https://example.org/a") is None
        assert wayback.snapshot_raw_url("") is None
        assert wayback.snapshot_raw_url(None) is None

    def test_flagged_snapshot_forms_are_normalised(self):
        """Wayback URLs can already carry a mode flag (im_, js_, cs_)."""
        got = wayback.snapshot_raw_url(
            "https://web.archive.org/web/20200101000000im_/https://example.org/a"
        )
        assert "20200101000000id_/" in got


class TestSnapshotStatusIsKept:
    """The availability API reports the captured response's own HTTP status, and
    this discarded it. A snapshot of a 403 block page renders exactly like a
    snapshot of the document."""

    def _check(self, closest):
        payload = {"archived_snapshots": {"closest": closest}}
        with patch(
            "spn_client.client.requests.get",
            return_value=_mock_response(payload),
        ):
            return wayback.check("https://example.org/a")

    def _closest(self, **over):
        c = {
            "available": True,
            "url": "https://web.archive.org/web/20260905000000/https://example.org/a",
            "timestamp": "20260905000000",
        }
        c.update(over)
        return c

    def test_a_good_capture_is_marked_as_such(self):
        r = self._check(self._closest(status="200"))
        assert r["snapshot_status"] == "200"
        assert r["snapshot_is_error_capture"] is False

    def test_an_archived_error_page_is_flagged(self):
        r = self._check(self._closest(status="403"))
        assert r["snapshot_status"] == "403"
        assert r["snapshot_is_error_capture"] is True

    def test_an_absent_status_asserts_nothing(self):
        r = self._check(self._closest())
        assert "snapshot_status" not in r
        assert "snapshot_is_error_capture" not in r


class TestSystemStatus:
    """A 520, a read timeout and a refused connection look identical from inside
    the pipeline, and each is equally consistent with "we asked too often" and
    "the service is unwell". This is what tells them apart."""

    def setup_method(self):
        wayback.reset_rate_limit_state()

    def teardown_method(self):
        wayback.reset_rate_limit_state()

    LIVE: ClassVar = {
        "recent_captures": 941,
        "status": "ok",
        "queues": {"spn2-captures": 0, "spn2-api": 0, "spn2-screenshots": 0},
    }

    def _call(self, payload=None, side_effect=None):
        with (
            patch(
                "spn_client.client.requests.get",
                return_value=_json_response(payload) if payload is not None else None,
                side_effect=side_effect,
            ) as mock_get,
            patch.object(wayback, "_MIN_INTERVAL_SECONDS", 0.0),
        ):
            return wayback.system_status(), mock_get

    def test_the_real_payload_shape_parses(self):
        """Measured live 2026-09-06 — verbatim what archive.org sent."""
        st, _ = self._call(self.LIVE)
        assert st["known"] is True
        assert st["ok"] is True
        assert st["recent_captures"] == 941
        assert st["busiest_queue"] is None

    def test_the_deepest_backlog_is_identified(self):
        st, _ = self._call(
            {**self.LIVE, "queues": {"spn2-captures": 12, "spn2-api": 300}}
        )
        assert st["busiest_queue"] == ("spn2-api", 300)

    def test_a_degraded_service_is_reported_as_such(self):
        st, _ = self._call({**self.LIVE, "status": "degraded"})
        assert st["ok"] is False
        assert st["status"] == "degraded"

    def test_a_tripped_breaker_asks_nothing(self):
        """Diagnosis is not exempt from the budget it is diagnosing."""
        wayback._rate_limited_lookups = wayback._CIRCUIT_TRIP_AFTER
        st, mock_get = self._call(self.LIVE)
        assert st["known"] is False
        mock_get.assert_not_called()

    def test_a_transport_failure_is_a_sentence(self):
        st, _ = self._call(side_effect=requests.exceptions.ConnectionError("x"))
        assert st["known"] is False
        assert "could not reach archive.org" in st["reason"]


class TestServiceHealthNote:
    def test_an_unwell_service_takes_the_blame(self):
        note = wayback.service_health_note(
            {"known": True, "ok": False, "status": "degraded"}
        )
        assert "degraded" in note
        assert "not the caller" in note

    def test_a_healthy_service_says_so(self):
        note = wayback.service_health_note(
            {"known": True, "ok": True, "status": "ok", "busiest_queue": None}
        )
        assert "healthy" in note

    def test_healthy_but_backed_up_is_worth_saying(self):
        note = wayback.service_health_note(
            {
                "known": True,
                "ok": True,
                "status": "ok",
                "busiest_queue": ("spn2-api", 900),
            }
        )
        assert "busy" in note
        assert "900" in note

    def test_an_unknown_verdict_adds_nothing(self):
        """Appending "we could not tell" to a failure the reader is already
        looking at is noise, not information."""
        assert wayback.service_health_note({"known": False}) is None
        assert wayback.service_health_note(None) is None


class TestJobErrorCategorization:
    """``categorize_job_error`` — the retry-worthiness of each documented
    SPN2 ``status_ext`` code. Not exhaustive over all ~30 codes; one
    representative per bucket, plus the unknown-code case that matters most:
    a caller must not treat "we don't recognize this code" as "permanent"."""

    def test_a_permanent_failure_is_categorized(self):
        assert wayback.categorize_job_error("error:invalid-url-syntax") == "permanent"
        assert wayback.categorize_job_error("error:no-access") == "permanent"
        assert wayback.categorize_job_error("error:not-found") == "permanent"

    def test_a_transient_failure_is_categorized(self):
        assert wayback.categorize_job_error("error:bad-gateway") == "transient"
        assert wayback.categorize_job_error("error:gateway-timeout") == "transient"
        assert wayback.categorize_job_error("error:cannot-fetch") == "transient"
        # Observed live 2026-09-13, absent from archive.org's own fetched
        # docs entirely — see the comment above _JOB_ERROR_CATEGORIES.
        assert wayback.categorize_job_error("error:no-captures") == "transient"

    def test_a_quota_exhausted_failure_is_categorized(self):
        assert (
            wayback.categorize_job_error("error:too-many-requests") == "quota_exhausted"
        )
        assert (
            wayback.categorize_job_error("error:max-daily-bandwidth")
            == "quota_exhausted"
        )
        assert (
            wayback.categorize_job_error("error:user-session-limit")
            == "quota_exhausted"
        )

    def test_a_per_url_daily_cap_is_transient_not_a_run_wide_back_off(self):
        """``quota_exhausted`` tells a caller to stop submitting everything. A
        URL at its own daily capture cap says nothing about the next URL, so
        filing it there stopped a run that had nothing wrong with it. The
        evidence is on the table entry."""
        assert (
            wayback.categorize_job_error("error:too-many-daily-captures") == "transient"
        )

    def test_every_run_wide_quota_code_is_still_quota_exhausted(self):
        """The counterpart: moving one code out must not have loosened the
        bucket. The account, IP and host ceilings really do call for backing
        off the whole run."""
        run_wide = {
            "error:bandwidth-limit-exceeded",
            "error:too-many-requests",
            "error:user-session-limit",
            "error:max-daily-bandwidth",
            "error:max-daily-bandwidth-from-ip",
            "error:max-daily-bandwidth-host",
        }
        assert {
            code
            for code, category in wayback._JOB_ERROR_CATEGORIES.items()
            if category == "quota_exhausted"
        } == run_wide

    def test_an_unrecognized_code_is_none_not_a_guess(self):
        """A code archive.org adds tomorrow, or a typo, must not silently
        collapse into "permanent" — a caller that stops retrying on ``None``
        would give up on something that might just be new."""
        assert wayback.categorize_job_error("error:something-new-2027") is None

    def test_no_code_at_all_is_none(self):
        assert wayback.categorize_job_error(None) is None


def _refused_connect():
    """The exception ``requests`` raises for a refused TCP connect, layer for layer.

    The shape of the WinError 10061 seen against web.archive.org on 2026-11-10:
    ``ConnectionError`` -> ``MaxRetryError`` -> ``NewConnectionError`` ->
    ``ConnectionRefusedError``.
    """
    import urllib3

    inner = ConnectionRefusedError(
        10061,
        "No connection could be made because the target machine actively refused it",
    )
    nce = urllib3.exceptions.NewConnectionError(
        None, "Failed to establish a new connection: [WinError 10061]"
    )
    nce.__cause__ = inner
    mre = urllib3.exceptions.MaxRetryError(None, "/save", reason=nce)
    return requests.exceptions.ConnectionError(mre)


class TestARefusedConnectionBacksOff:
    """archive.org also throttles by refusing TCP connections, with no 429 first."""

    @pytest.fixture(autouse=True)
    def _fresh_clock(self):
        # A refused connect pushes the module's clock 60s out. Left behind, it
        # makes the next test that does not patch sleep wait it out for real.
        wayback.reset_rate_limit_state()
        yield
        wayback.reset_rate_limit_state()

    def test_the_real_exception_from_a_closed_port_is_recognised(self):
        import socket

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with pytest.raises(requests.exceptions.ConnectionError) as info:
            requests.get(f"http://127.0.0.1:{port}/", timeout=5)
        assert wayback._connect_refused(info.value) is True

    @pytest.mark.parametrize(
        "exc",
        [
            requests.exceptions.ConnectionError("connection reset by peer"),
            requests.exceptions.ReadTimeout("read timed out"),
            ValueError("not a transport failure at all"),
        ],
    )
    def test_other_failures_are_not_a_refused_connect(self, exc):
        assert wayback._connect_refused(exc) is False

    def test_a_refused_capture_is_not_retried_and_backs_everyone_off(self):
        # Politeness, not duplicate risk: a refusal is a firewall-level signal to
        # stop, so a refused submit is never sent again inside the same call.
        ok = MagicMock(
            status_code=302,
            url="https://web.archive.org/web/20261110000000/https://example.com/",
        )
        ok.raise_for_status.return_value = None
        backoffs = []
        with (
            patch.object(wayback.time, "sleep"),
            patch.object(wayback, "_note_rate_limited", side_effect=backoffs.append),
            patch(
                "spn_client.client.requests.get", side_effect=[_refused_connect(), ok]
            ) as get,
        ):
            result = wayback.submit("https://example.com/")
        assert get.call_count == 1
        assert backoffs == [wayback._REFUSED_BACKOFF_SECONDS]
        assert result["submitted"] is False

    def test_a_refused_capture_fails_at_once(self):
        with (
            patch.object(wayback.time, "sleep"),
            patch(
                "spn_client.client.requests.get", side_effect=_refused_connect()
            ) as get,
        ):
            result = wayback.submit("https://example.com/")
        assert get.call_count == 1
        assert result["submitted"] is False
        assert "outcome_unknown" not in result
        assert result["error_summary"].startswith("could not reach archive.org")

    def test_a_dropped_capture_is_still_never_retried(self):
        with patch(
            "spn_client.client.requests.get",
            side_effect=requests.exceptions.ConnectionError("connection reset by peer"),
        ) as get:
            wayback.submit("https://example.com/")
        assert get.call_count == 1

    def test_refused_submissions_trip_their_own_breaker(self):
        # Reversed from the earlier "never trips" rule: a run that keeps
        # submitting into a refusal window is the case this exists for.
        with (
            patch.object(wayback.time, "sleep"),
            patch("spn_client.client.requests.get", side_effect=_refused_connect()),
        ):
            for i in range(wayback._REFUSED_TRIP_AFTER):
                wayback.submit(f"https://example.com/{i}")
        assert wayback.rate_limited_out() is True

    def test_a_refused_lookup_backs_every_caller_off(self):
        slept = []
        with (
            patch.object(wayback.time, "sleep", side_effect=slept.append),
            patch("spn_client.client.requests.get", side_effect=_refused_connect()),
        ):
            wayback.check("https://example.com/")
            # The next caller, from any thread, waits out the refusal backoff.
            wayback._pace()
        assert any(s >= wayback._REFUSED_BACKOFF_SECONDS - 1 for s in slept), slept
