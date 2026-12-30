"""#111/#113 — classify: a safe job error, and whether a retry can help."""

from unittest.mock import MagicMock

import pytest
import requests

from sagebrain_core import limits
from sagebrain_core.failures import (
    BUSY_MESSAGE,
    TIMEOUT_MESSAGE,
    classify,
    generic_message,
    neptune_error,
)

JOB = "job-1"
HOST = "neptunedbcluster-abc.cluster-ro-xyz.us-east-1.neptune.amazonaws.com"


def _http_error(status, text):
    resp = MagicMock()
    resp.status_code = status
    resp.text = text
    return requests.exceptions.HTTPError(
        f"{status} Server Error for url: https://{HOST}:8182/sparql", response=resp
    )


def _neptune(status, code, detail="details"):
    return _http_error(
        status, f'{{"code":"{code}","detailedMessage":"{detail}","requestId":"r"}}'
    )


def test_timeout_message_names_neptunes_limit():
    assert f"{limits.NEPTUNE_QUERY_TIMEOUT_SECONDS} seconds" in TIMEOUT_MESSAGE
    assert "120 seconds" in TIMEOUT_MESSAGE


@pytest.mark.parametrize(
    "exc, message, final, code",
    [
        # Neptune stopped the query at its own limit (500, as seen in prod 2026-12-22).
        (
            _neptune(500, "TimeLimitExceededException"),
            TIMEOUT_MESSAGE,
            True,
            "TimeLimitExceededException",
        ),
        (
            requests.exceptions.ReadTimeout(
                f"HTTPSConnectionPool(host='{HOST}', port=8182): Read timed out."
            ),
            TIMEOUT_MESSAGE,
            True,
            "ReadTimeout",
        ),
        (
            _neptune(400, "MalformedQueryException", "Malformed query: bad token"),
            "Malformed query: bad token",
            True,
            "MalformedQueryException",
        ),
        (
            _neptune(500, "MemoryLimitExceededException"),
            BUSY_MESSAGE,
            True,
            "MemoryLimitExceededException",
        ),
        (
            _neptune(500, "QueryLimitExceededException"),
            BUSY_MESSAGE,
            True,
            "QueryLimitExceededException",
        ),
        # The 2026-12-16 out-of-memory 503s.
        (_http_error(503, "Service Unavailable"), BUSY_MESSAGE, True, "HTTP 503"),
        (
            _neptune(400, "BadRequestException"),
            generic_message(JOB),
            True,
            "BadRequestException",
        ),
        (
            _neptune(403, "AccessDeniedException"),
            generic_message(JOB),
            True,
            "AccessDeniedException",
        ),
        # Neptune didn't do the work: a retry can succeed.
        (
            _neptune(500, "ThrottlingException"),
            generic_message(JOB),
            False,
            "ThrottlingException",
        ),
        (
            _neptune(429, "TooManyRequestsException"),
            generic_message(JOB),
            False,
            "TooManyRequestsException",
        ),
        (
            _neptune(500, "ConcurrentModificationException"),
            generic_message(JOB),
            False,
            "ConcurrentModificationException",
        ),
        (_http_error(429, ""), generic_message(JOB), False, "HTTP 429"),
        (
            _neptune(500, "InternalFailureException"),
            generic_message(JOB),
            False,
            "InternalFailureException",
        ),
        (
            _http_error(502, "<html>Bad Gateway</html>"),
            generic_message(JOB),
            False,
            "HTTP 502",
        ),
        (
            requests.exceptions.ConnectTimeout(f"connect to {HOST} timed out"),
            generic_message(JOB),
            False,
            "ConnectTimeout",
        ),
        (
            requests.exceptions.ConnectionError(f"Failed to resolve {HOST}"),
            generic_message(JOB),
            False,
            "ConnectionError",
        ),
        (RuntimeError("registry down"), generic_message(JOB), False, "RuntimeError"),
    ],
)
def test_classify(exc, message, final, code):
    failure = classify(exc, JOB)
    assert (failure.message, failure.final, failure.code) == (message, final, code)
    assert HOST not in failure.message
    assert "amazonaws" not in failure.message


def test_malformed_without_detail_falls_back_to_generic():
    failure = classify(_http_error(400, '{"code":"MalformedQueryException"}'), JOB)
    assert (failure.message, failure.final) == (generic_message(JOB), True)


def test_generic_message_carries_the_job_id():
    assert JOB in generic_message(JOB)


@pytest.mark.parametrize(
    "text, expected",
    [
        ('{"code":"X","detailedMessage":"d"}', ("X", "d")),
        ("not json", (None, None)),
        ("[1, 2]", (None, None)),
        ('{"code": 5, "detailedMessage": null}', (None, None)),
        (None, (None, None)),
    ],
)
def test_neptune_error_parses_defensively(text, expected):
    resp = MagicMock()
    resp.text = text
    assert neptune_error(resp) == expected
