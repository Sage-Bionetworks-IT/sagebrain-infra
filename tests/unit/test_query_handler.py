import importlib
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

LAMBDA_DIR = str(Path(__file__).parents[2] / "src" / "lambda")
if LAMBDA_DIR not in sys.path:
    sys.path.insert(0, LAMBDA_DIR)


@pytest.fixture(autouse=True)
def set_env(monkeypatch):
    monkeypatch.setenv(
        "NEPTUNE_ENDPOINT", "test-neptune.cluster.us-east-1.neptune.amazonaws.com"
    )
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("JOB_TABLE_NAME", "test-job-table")


@pytest.fixture
def mock_table():
    table = MagicMock()
    with patch("boto3.resource") as mock_resource:
        mock_resource.return_value.Table.return_value = table
        yield table


@pytest.fixture
def handler(mock_table):
    sys.modules.pop("query", None)
    import query as q

    importlib.reload(q)
    q._dynamodb.Table.return_value = mock_table
    return q.handler


def sparql_response(body: dict, status: int = 200):
    mock = MagicMock()
    mock.status_code = status
    mock.text = json.dumps(body)
    mock.headers = {"Content-Type": "application/sparql-results+json"}
    mock.raise_for_status = MagicMock()
    return mock


def make_sqs_event(*jobs):
    """Build a minimal SQS event with one record per job dict."""
    return {"Records": [{"body": json.dumps(job)} for job in jobs]}


def default_job(**overrides):
    base = {
        "job_id": "abc-123",
        "query": "SELECT * WHERE { ?s ?p ?o } LIMIT 5",
        "source": "direct",
        "user_id": "3412345",
        "source_ip": "1.2.3.4",
        "user_agent": "test-agent",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Status transitions — pending → running → complete
# ---------------------------------------------------------------------------


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_sets_running_before_neptune_call(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    mock_post.return_value = sparql_response({"results": {"bindings": []}})

    handler(make_sqs_event(default_job()), {})

    calls = mock_table.update_item.call_args_list
    # First update must be status=running
    first_values = calls[0].kwargs["ExpressionAttributeValues"]
    assert first_values[":status"] == "running"


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_sets_complete_with_results_on_success(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    result_body = {"results": {"bindings": [{"s": {"value": "x"}}]}}
    mock_post.return_value = sparql_response(result_body)

    handler(make_sqs_event(default_job()), {})

    calls = mock_table.update_item.call_args_list
    final_values = calls[-1].kwargs["ExpressionAttributeValues"]
    assert final_values[":status"] == "complete"
    assert json.loads(final_values[":results"]) == result_body


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_sets_complete_with_content_type(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    mock_post.return_value = sparql_response({"results": {"bindings": []}})

    handler(make_sqs_event(default_job()), {})

    final_values = mock_table.update_item.call_args_list[-1].kwargs[
        "ExpressionAttributeValues"
    ]
    assert final_values[":content_type"] == "application/sparql-results+json"


HOSTNAME = "neptunedbcluster-x.cluster-ro-y.us-east-1.neptune.amazonaws.com"


def error_response(status: int, text: str):
    """A Neptune error response whose raise_for_status raises, as requests' does."""
    mock = MagicMock()
    mock.status_code = status
    mock.text = text
    mock.headers = {}
    mock.raise_for_status.side_effect = requests.exceptions.HTTPError(
        f"{status} Server Error for url: https://{HOSTNAME}:8182/sparql",
        response=mock,
    )
    return mock


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_sets_error_on_neptune_http_error(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    """A 4xx without Neptune's JSON body: the generic message, and a retry can't help."""
    from sagebrain_core.failures import generic_message

    mock_post.return_value = error_response(400, "bad request")

    handler(make_sqs_event(default_job()), {})

    final_values = mock_table.update_item.call_args_list[-1].kwargs[
        "ExpressionAttributeValues"
    ]
    assert final_values[":status"] == "error"
    assert final_values[":error"] == generic_message("abc-123")


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_sets_error_on_unexpected_exception(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    from sagebrain_core.failures import generic_message

    mock_post.side_effect = Exception(f"connection refused by {HOSTNAME}")

    with pytest.raises(Exception, match="connection refused"):
        handler(make_sqs_event(default_job()), {})

    final_values = mock_table.update_item.call_args_list[-1].kwargs[
        "ExpressionAttributeValues"
    ]
    assert final_values[":status"] == "error"
    assert final_values[":error"] == generic_message("abc-123")


# ---------------------------------------------------------------------------
# #111 / #113 — a safe error for callers; SQS retries only transient failures
# ---------------------------------------------------------------------------


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_neptune_time_limit_fails_the_job_without_retry(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    from sagebrain_core.failures import TIMEOUT_MESSAGE

    mock_post.return_value = error_response(
        500,
        json.dumps(
            {
                "code": "TimeLimitExceededException",
                "detailedMessage": "Operation terminated (deadline exceeded)",
            }
        ),
    )

    handler(make_sqs_event(default_job()), {})  # no raise: a retry would time out again

    final_values = _final_values(mock_table)
    assert final_values[":status"] == "error"
    assert final_values[":error"] == TIMEOUT_MESSAGE


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_read_timeout_fails_the_job_without_the_hostname(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    from sagebrain_core.failures import TIMEOUT_MESSAGE

    mock_post.side_effect = requests.exceptions.ReadTimeout(
        f"HTTPSConnectionPool(host='{HOSTNAME}', port=8182): Read timed out. "
        "(read timeout=125)"
    )

    handler(make_sqs_event(default_job()), {})

    final_values = _final_values(mock_table)
    assert final_values[":status"] == "error"
    assert final_values[":error"] == TIMEOUT_MESSAGE
    assert HOSTNAME not in final_values[":error"]


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_malformed_query_error_is_neptunes_detailed_message(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    detail = 'Malformed query: Encountered " "}" at line 1, column 20.'
    mock_post.return_value = error_response(
        400,
        json.dumps({"code": "MalformedQueryException", "detailedMessage": detail}),
    )

    handler(make_sqs_event(default_job()), {})

    final_values = _final_values(mock_table)
    assert final_values[":status"] == "error"
    assert final_values[":error"] == detail


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_neptune_503_is_busy_without_retry(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    from sagebrain_core.failures import BUSY_MESSAGE

    mock_post.return_value = error_response(503, "<html>Service Unavailable</html>")

    handler(make_sqs_event(default_job()), {})

    final_values = _final_values(mock_table)
    assert final_values[":status"] == "error"
    assert final_values[":error"] == BUSY_MESSAGE


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_throttling_raises_for_sqs_retry(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    from sagebrain_core.failures import generic_message

    mock_post.return_value = error_response(
        500,
        json.dumps({"code": "ThrottlingException", "detailedMessage": "slow down"}),
    )

    with pytest.raises(requests.exceptions.HTTPError):
        handler(make_sqs_event(default_job()), {})

    final_values = _final_values(mock_table)
    assert final_values[":status"] == "error"
    assert final_values[":error"] == generic_message("abc-123")
    assert "abc-123" in final_values[":error"]


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_connection_error_raises_for_sqs_retry(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    mock_post.side_effect = requests.exceptions.ConnectionError(
        f"Failed to establish a new connection to {HOSTNAME}"
    )

    with pytest.raises(requests.exceptions.ConnectionError):
        handler(make_sqs_event(default_job()), {})

    assert HOSTNAME not in _final_values(mock_table)[":error"]


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_failure_logs_the_full_exception_for_operators(
    mock_session, mock_sigv4, mock_post, handler, mock_table, capsys
):
    mock_post.side_effect = requests.exceptions.ReadTimeout(f"{HOSTNAME}: timed out")

    handler(make_sqs_event(default_job()), {})

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    (event,) = [e for e in lines if e.get("event") == "query_job_failed"]
    assert event == {
        "event": "query_job_failed",
        "job_id": "abc-123",
        "error_code": "ReadTimeout",
        "final": True,
        "error": f"{HOSTNAME}: timed out",
    }


# ---------------------------------------------------------------------------
# DynamoDB key — job_id is threaded through correctly
# ---------------------------------------------------------------------------


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_update_item_uses_correct_job_id(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    mock_post.return_value = sparql_response({"results": {"bindings": []}})

    handler(make_sqs_event(default_job(job_id="job-xyz")), {})

    for c in mock_table.update_item.call_args_list:
        assert c.kwargs["Key"] == {"job_id": "job-xyz"}


# ---------------------------------------------------------------------------
# Neptune request construction
# ---------------------------------------------------------------------------


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_neptune_called_with_sparql_query(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    mock_post.return_value = sparql_response({"results": {"bindings": []}})
    query_str = "SELECT * WHERE { ?s ?p ?o } LIMIT 5"

    handler(make_sqs_event(default_job(query=query_str)), {})

    from urllib.parse import unquote_plus

    mock_post.assert_called_once()
    sent_body = mock_post.call_args.kwargs.get("data") or mock_post.call_args[1].get(
        "data"
    )
    assert query_str in unquote_plus(sent_body)


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_sigv4_auth_applied(mock_session, mock_sigv4, mock_post, handler, mock_table):
    mock_post.return_value = sparql_response({"results": {"bindings": []}})

    handler(make_sqs_event(default_job()), {})

    mock_sigv4.assert_called_once()
    mock_sigv4.return_value.add_auth.assert_called_once()


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_neptune_url_uses_endpoint_env_var(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    mock_post.return_value = sparql_response({"results": {"bindings": []}})

    handler(make_sqs_event(default_job()), {})

    called_url = mock_post.call_args.kwargs.get("url") or mock_post.call_args[0][0]
    assert (
        called_url
        == "https://test-neptune.cluster.us-east-1.neptune.amazonaws.com:8182/sparql"
    )


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_duration_ms_stored_as_decimal(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    """DynamoDB rejects plain floats — _update_job must convert them to Decimal."""
    from decimal import Decimal

    mock_post.return_value = sparql_response({"results": {"bindings": []}})

    handler(make_sqs_event(default_job()), {})

    final_values = mock_table.update_item.call_args_list[-1].kwargs[
        "ExpressionAttributeValues"
    ]
    assert isinstance(final_values[":duration_ms"], Decimal)


# ---------------------------------------------------------------------------
# Optional SQS message fields default correctly
# ---------------------------------------------------------------------------


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_missing_optional_fields_default(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    """source/source_ip/user_agent are optional in the SQS message."""
    mock_post.return_value = sparql_response({"results": {"bindings": []}})
    minimal_job = {
        "job_id": "min-1",
        "query": "SELECT * WHERE { ?s ?p ?o } LIMIT 1",
        "user_id": "3412345",
    }

    # Should not raise
    handler(make_sqs_event(minimal_job), {})

    final_values = mock_table.update_item.call_args_list[-1].kwargs[
        "ExpressionAttributeValues"
    ]
    assert final_values[":status"] == "complete"


# ---------------------------------------------------------------------------
# Batch: multiple SQS records processed in one invocation
# ---------------------------------------------------------------------------


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_processes_multiple_records(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    mock_post.return_value = sparql_response({"results": {"bindings": []}})
    job_a = default_job(job_id="job-a")
    job_b = default_job(job_id="job-b")

    handler(make_sqs_event(job_a, job_b), {})

    assert mock_post.call_count == 2
    job_ids_written = [
        c.kwargs["Key"]["job_id"] for c in mock_table.update_item.call_args_list
    ]
    assert "job-a" in job_ids_written
    assert "job-b" in job_ids_written


# ---------------------------------------------------------------------------
# Result size (spec 001 D-16)
# ---------------------------------------------------------------------------


def _final_values(mock_table):
    return mock_table.update_item.call_args_list[-1].kwargs["ExpressionAttributeValues"]


def _response_with_text(text):
    response = sparql_response({})
    response.text = text
    return response


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_result_over_max_result_bytes_marks_job_error_without_raising(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    from sagebrain_core import limits

    mock_post.return_value = _response_with_text("x" * (limits.MAX_RESULT_BYTES + 1))

    handler(make_sqs_event(default_job()), {})  # no raise: a retry gets the same result

    final_values = _final_values(mock_table)
    assert final_values[":status"] == "error"
    assert (
        final_values[":error"] == "Result exceeds 350 KB; add LIMIT or narrow the query"
    )
    assert ":results" not in final_values


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_result_size_is_measured_in_utf8_bytes(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    from sagebrain_core import limits

    # 2 bytes per character, so under the limit in characters but over it in bytes
    mock_post.return_value = _response_with_text(
        "é" * (limits.MAX_RESULT_BYTES // 2 + 1)
    )

    handler(make_sqs_event(default_job()), {})

    assert _final_values(mock_table)[":status"] == "error"


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_result_at_max_result_bytes_completes(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    from sagebrain_core import limits

    mock_post.return_value = _response_with_text("x" * limits.MAX_RESULT_BYTES)

    handler(make_sqs_event(default_job()), {})

    assert _final_values(mock_table)[":status"] == "complete"


def _pretty_result(rows):
    """A SPARQL JSON result laid out the way Neptune sends it."""
    cell = {"type": "literal", "value": "é"}
    body = {
        "head": {"vars": ["a", "b"]},
        "results": {"bindings": [{"a": cell, "b": cell}] * rows},
    }
    return json.dumps(body, indent=2, separators=(",", " : "), ensure_ascii=False)


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_result_that_fits_without_whitespace_completes(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    from sagebrain_core import limits

    pretty = _pretty_result(rows=3000)
    assert len(pretty.encode("utf-8")) > limits.MAX_RESULT_BYTES
    mock_post.return_value = _response_with_text(pretty)

    handler(make_sqs_event(default_job()), {})

    final_values = _final_values(mock_table)
    assert final_values[":status"] == "complete"
    stored = final_values[":results"]
    assert len(stored.encode("utf-8")) <= limits.MAX_RESULT_BYTES
    assert json.loads(stored) == json.loads(pretty)


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_result_over_the_limit_without_whitespace_is_an_error(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    mock_post.return_value = _response_with_text(_pretty_result(rows=6000))

    handler(make_sqs_event(default_job()), {})

    assert _final_values(mock_table)[":status"] == "error"


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_result_too_large_to_ever_fit_is_not_parsed(
    mock_session, mock_sigv4, mock_post, handler, mock_table
):
    from sagebrain_core import limits

    text = json.dumps(["x"]) + " " * (3 * limits.MAX_RESULT_BYTES)
    mock_post.return_value = _response_with_text(text)

    handler(make_sqs_event(default_job()), {})

    assert _final_values(mock_table)[":status"] == "error"


@pytest.mark.parametrize("text", ["not json", '{"value": "\\ud800"}'])
@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_result_that_cannot_be_compacted_is_stored_as_is(
    mock_session, mock_sigv4, mock_post, text, handler, mock_table
):
    mock_post.return_value = _response_with_text(text)

    handler(make_sqs_event(default_job()), {})

    final_values = _final_values(mock_table)
    assert final_values[":status"] == "complete"
    assert final_values[":results"] == text


# ---------------------------------------------------------------------------
# Principal in the sparql_query audit event (spec 001 D-19)
# ---------------------------------------------------------------------------


def _audit_event(capsys):
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    return next(e for e in lines if e.get("event") == "sparql_query")


@patch("sagebrain_core.neptune.requests.post")
@patch("sagebrain_core.neptune.SigV4Auth")
@patch("sagebrain_core.neptune.botocore.session.Session")
def test_principal_is_the_messages_user_id(
    mock_session, mock_sigv4, mock_post, handler, mock_table, capsys
):
    mock_post.return_value = sparql_response({"results": {"bindings": []}})

    handler(make_sqs_event(default_job()), {})

    assert _audit_event(capsys)["principal"] == "3412345"


@patch("sagebrain_core.neptune.requests.post")
def test_message_without_user_id_fails_the_job_without_running(
    mock_post, handler, mock_table
):
    """Spec 001 Constraints: with the old /query API gone, every message names its caller."""
    job = default_job()
    del job["user_id"]

    handler(make_sqs_event(job), {})  # no raise: a retry can't add a user_id

    mock_post.assert_not_called()
    final_values = _final_values(mock_table)
    assert final_values[":status"] == "error"
    assert "user_id" in final_values[":error"]


# ---------------------------------------------------------------------------
# Spec 004 FR-15: SERVICE in a message that skipped submit's validation
# ---------------------------------------------------------------------------


@patch("sagebrain_core.neptune.requests.post")
def test_service_query_marks_job_error_without_calling_neptune(
    mock_post, handler, mock_table
):
    job = default_job(query="SELECT * WHERE { SERVICE <https://x> { ?s ?p ?o } }")
    handler(make_sqs_event(job), None)

    mock_post.assert_not_called()
    (call,) = mock_table.update_item.call_args_list
    values = call.kwargs["ExpressionAttributeValues"]
    assert values[":status"] == "error"
    assert values[":error"] == "SERVICE (federated query) is not permitted"
