"""What a failed query tells its caller, and whether retrying it can help (#111, #113).

A job's `error` is shown to users as-is, so it never carries the raw exception (which names
the Neptune endpoint). The full exception is logged server-side instead.

Retry only when Neptune didn't do the work: a query that timed out, ran out of memory or
was malformed would fail the same way again, and a retry doubles its cost on the cluster.
"""

import json
from dataclasses import dataclass

import requests

from . import limits

TIMEOUT_MESSAGE = (
    f"The query ran for longer than {limits.NEPTUNE_QUERY_TIMEOUT_SECONDS} seconds and was "
    "stopped. Narrow it (more specific patterns, filters or a LIMIT) and try again."
)
BUSY_MESSAGE = (
    "Sage Brain's database was too busy to finish this query. Try again in a few minutes, "
    "or narrow the query."
)

TIMEOUT_CODES = {"TimeLimitExceededException"}
MALFORMED_CODE = "MalformedQueryException"
BUSY_CODES = {"MemoryLimitExceededException", "QueryLimitExceededException"}
RETRY_CODES = {
    "ThrottlingException",
    "TooManyRequestsException",
    "ConcurrentModificationException",
}


def generic_message(job_id: str) -> str:
    return f"Sage Brain could not run this query (job {job_id})."


@dataclass(frozen=True)
class QueryFailure:
    message: str  # safe to show users
    final: bool  # True: fail the job without an SQS retry
    code: str  # Neptune's error code, or the exception's class name


def neptune_error(response) -> tuple[str | None, str | None]:
    """Neptune's JSON error body as (code, detailedMessage); (None, None) if it isn't one."""
    try:
        body = json.loads(response.text)
    except (TypeError, ValueError):
        return None, None
    if not isinstance(body, dict):
        return None, None
    code, detail = body.get("code"), body.get("detailedMessage")
    return (
        code if isinstance(code, str) else None,
        detail if isinstance(detail, str) else None,
    )


def classify(exc: BaseException, job_id: str) -> QueryFailure:
    generic = generic_message(job_id)
    # ConnectTimeout is also a Timeout, but Neptune never received the query.
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return QueryFailure(generic, final=False, code="ConnectTimeout")
    if isinstance(exc, requests.exceptions.Timeout):
        return QueryFailure(TIMEOUT_MESSAGE, final=True, code="ReadTimeout")
    response = getattr(exc, "response", None)
    if not isinstance(exc, requests.exceptions.HTTPError) or response is None:
        return QueryFailure(generic, final=False, code=type(exc).__name__)

    code, detail = neptune_error(response)
    status = response.status_code
    label = code or f"HTTP {status}"
    if code in TIMEOUT_CODES:
        return QueryFailure(TIMEOUT_MESSAGE, final=True, code=label)
    if code == MALFORMED_CODE:
        return QueryFailure(detail or generic, final=True, code=label)
    # Neptune answers 503 when it is out of memory (2026-12-16 incident).
    if code in BUSY_CODES or status == 503:
        return QueryFailure(BUSY_MESSAGE, final=True, code=label)
    if code in RETRY_CODES or status == 429:
        return QueryFailure(generic, final=False, code=label)
    if 400 <= status < 500:
        return QueryFailure(generic, final=True, code=label)
    return QueryFailure(generic, final=False, code=label)
