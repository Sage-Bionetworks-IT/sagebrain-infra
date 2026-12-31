import json
import os
from decimal import Decimal

import boto3
from sagebrain_core import limits  # Lambda layer
from sagebrain_core.failures import classify
from sagebrain_core.neptune import NeptuneConfig, execute_query
from sagebrain_core.validation import SERVICE_REJECTED, has_service_keyword

DYNAMODB_TABLE = os.environ["JOB_TABLE_NAME"]

_dynamodb = boto3.resource("dynamodb")


def _update_job(job_id: str, **fields):
    table = _dynamodb.Table(DYNAMODB_TABLE)
    update_expr = "SET " + ", ".join(f"#{k} = :{k}" for k in fields)
    expr_names = {f"#{k}": k for k in fields}
    # DynamoDB doesn't support float — convert to Decimal
    expr_values = {
        f":{k}": Decimal(str(v)) if isinstance(v, float) else v
        for k, v in fields.items()
    }
    table.update_item(
        Key={"job_id": job_id},
        UpdateExpression=update_expr,
        ExpressionAttributeNames=expr_names,
        ExpressionAttributeValues=expr_values,
    )


RESULT_TOO_LARGE = "Result exceeds 350 KB; add LIMIT or narrow the query"

# Removing whitespace shrinks Neptune's JSON to no less than about half, so a result above this
# can't fit. Parsing it anyway could exhaust the Lambda's memory.
_MAX_COMPACTABLE_BYTES = 3 * limits.MAX_RESULT_BYTES


def _compact(text: str) -> str:
    """Neptune's JSON without its pretty-print whitespace (about a third of a wide result).

    Text that isn't JSON, or is too large to ever fit, is returned as is.
    """
    if len(text.encode("utf-8")) > _MAX_COMPACTABLE_BYTES:
        return text
    try:
        compact = json.dumps(
            json.loads(text), separators=(",", ":"), ensure_ascii=False
        )
        compact.encode("utf-8")  # an escaped lone surrogate parses but can't be stored
    except ValueError:  # JSONDecodeError and UnicodeEncodeError
        return text
    return compact


def _execute_job(job: dict):
    """Run one admitted query job. Validation happened at submit time."""
    job_id = job["job_id"]
    if not job.get("user_id"):
        # Retrying can't fix a message with no caller; fail the job instead of the batch.
        _update_job(job_id, status="error", error="Query job message has no 'user_id'")
        return
    # Submit's validate_query already rejects SERVICE (spec 004 FR-15); this stops a message
    # that skipped it before Neptune sees it. A rejection fails the job, not the SQS message.
    if has_service_keyword(job["query"]):
        _update_job(job_id, status="error", error=SERVICE_REJECTED)
        return
    _update_job(job_id, status="running")
    try:
        # Signing, the Neptune timeout and the sparql_query audit log live in sagebrain_core.
        result = execute_query(
            job["query"],
            config=NeptuneConfig.from_env(),
            job_id=job_id,
            source=job.get("source", "direct"),
            principal=str(job["user_id"]),
            source_ip=job.get("source_ip", "unknown"),
            user_agent=job.get("user_agent", "unknown"),
        )
    except Exception as e:
        # The job's error goes to API callers, so it never carries str(e) (#111).
        f = classify(e, job_id)
        _update_job(job_id, status="error", error=f.message)
        print(
            json.dumps(
                {
                    "event": "query_job_failed",
                    "job_id": job_id,
                    "error_code": f.code,
                    "final": f.final,
                    "error": str(e),
                }
            )
        )
        # A query that timed out or was malformed fails again on retry, at double the cost (#113).
        if f.final:
            return
        raise
    # The result is stored in the job item, under DynamoDB's 400 KB item limit (spec 001 D-16).
    # Retrying returns the same result, so this fails the job, not the SQS message.
    text = _compact(result.text)
    if len(text.encode("utf-8")) > limits.MAX_RESULT_BYTES:
        _update_job(
            job_id,
            status="error",
            error=RESULT_TOO_LARGE,
            duration_ms=round(result.duration_ms, 2),
        )
        return
    _update_job(
        job_id,
        status="complete",
        results=text,
        content_type=result.content_type,
        duration_ms=round(result.duration_ms, 2),
    )


def handler(event, context):
    """SQS-triggered worker. Each record is one SPARQL query job."""
    for record in event["Records"]:
        _execute_job(json.loads(record["body"]))
