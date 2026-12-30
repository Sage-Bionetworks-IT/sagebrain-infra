"""Spec 001 Phase 1b — the agent worker calls sagebrain_core.run_query in-process (D-8, D-9).

Offline: Strands is stubbed, Bedrock is replaced by a scripted fake Agent that calls the tools,
DynamoDB writes go to an in-memory dict, and Neptune is patched at run_query/execute_query.
"""

import importlib.util
import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from sagebrain_core import limits
from sagebrain_core.errors import QueryRejected
from sagebrain_core.failures import TIMEOUT_MESSAGE
from sagebrain_core.neptune import NeptuneResult

AGENT_PY = Path(__file__).parents[2] / "src" / "lambda_agent" / "agent.py"
SELECT = "SELECT ?s WHERE { ?s ?p ?o } LIMIT 1"
RESULT = NeptuneResult(
    text='{"results":{"bindings":[]}}',
    content_type="application/sparql-results+json",
    status_code=200,
    duration_ms=1.0,
)
NEW_MESSAGE = {
    "job_id": "agent-job-1",
    "question": "q?",
    "user_id": "3412345",
    "source_ip": "198.51.100.7",
}
OTHER_MESSAGE = {
    "job_id": "agent-job-2",
    "question": "q?",
    "user_id": "3499999",
    "source_ip": "203.0.113.9",
}


def _stub_strands():
    strands = types.ModuleType("strands")
    strands.Agent = MagicMock(name="Agent")
    strands.tool = lambda fn: fn
    models = types.ModuleType("strands.models")
    bedrock = types.ModuleType("strands.models.bedrock")
    bedrock.BedrockModel = MagicMock(name="BedrockModel")
    return {
        "strands": strands,
        "strands.models": models,
        "strands.models.bedrock": bedrock,
    }


@pytest.fixture
def agent(monkeypatch):
    """A fresh import of agent.py per test, with no query-API URL in the environment."""
    monkeypatch.setenv("JOB_TABLE_NAME", "agent-jobs")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.delenv("NEPTUNE_QUERY_URL", raising=False)
    monkeypatch.delenv("NEPTUNE_QUERY_STATUS_URL", raising=False)
    for name, module in _stub_strands().items():
        monkeypatch.setitem(sys.modules, name, module)
    spec = importlib.util.spec_from_file_location("agent_worker_under_test", AGENT_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    jobs: dict = {}

    def update_job(job_id, **fields):
        # Snapshot lists so later in-place appends don't rewrite history.
        jobs.setdefault(job_id, {}).update(
            {k: list(v) if isinstance(v, list) else v for k, v in fields.items()}
        )

    monkeypatch.setattr(module, "_update_job", update_job)
    module.jobs = jobs
    return module


class ScriptedAgent:
    """Stands in for strands.Agent: each call runs `script(tools)` and returns its answer."""

    instances: list = []

    def __init__(self, script):
        self.script = script

    def factory(self, *, model, system_prompt, tools, **options):
        self.tools = {t.__name__: t for t in tools}
        self.options = options
        ScriptedAgent.instances.append(self)
        return self

    def __call__(self, question):
        return self.script(self.tools)


def _use_agent(agent, monkeypatch, script):
    scripted = ScriptedAgent(script)
    monkeypatch.setattr(agent, "Agent", scripted.factory)
    return scripted


def _run(agent, message):
    agent.handler({"Records": [{"body": json.dumps(message)}]}, None)
    return agent.jobs[message["job_id"]]


def _no_http():
    return patch.object(
        requests.Session,
        "request",
        side_effect=AssertionError("the agent worker must not make HTTP calls"),
    )


# ---------------------------------------------------------------------------
# T121 — the tool calls run_query in-process and records the same steps
# ---------------------------------------------------------------------------


def test_agent_streams_nothing_to_stdout(agent, monkeypatch, capsys):
    """Strands' default callback prints the streamed answer to stdout, which glued it onto the
    front of the agent_invocation line, so Insights couldn't parse it, and logged every answer.
    """
    scripted = _use_agent(agent, monkeypatch, lambda tools: "the answer")
    _run(agent, NEW_MESSAGE)

    assert "callback_handler" in scripted.options
    assert scripted.options["callback_handler"] is None
    for line in capsys.readouterr().out.splitlines():
        assert line.startswith("{"), line


def test_module_imports_without_query_api_urls(agent):
    assert not hasattr(agent, "NEPTUNE_QUERY_URL")
    assert not hasattr(agent, "requests")


def test_query_tool_calls_run_query_as_the_caller(agent, monkeypatch):
    _use_agent(agent, monkeypatch, lambda tools: tools["query_neptune"](SELECT))
    run_query = MagicMock(return_value=RESULT)
    monkeypatch.setattr(agent, "run_query", run_query)

    with _no_http():
        job = _run(agent, NEW_MESSAGE)

    run_query.assert_called_once_with(
        SELECT,
        principal="3412345",
        source="agent",
        job_id="agent-job-1",
        source_ip="198.51.100.7",
    )
    assert job["status"] == "complete"


def test_query_tool_returns_results_and_records_same_steps(agent, monkeypatch):
    long_text = '{"results":{"bindings":[' + ",".join(["{}"] * 400) + "]}}"
    returned = []
    _use_agent(
        agent,
        monkeypatch,
        lambda tools: returned.append(tools["query_neptune"](SELECT)) or "answer",
    )
    monkeypatch.setattr(
        agent,
        "run_query",
        MagicMock(return_value=NeptuneResult(long_text, "x", 200, 1.0)),
    )

    with _no_http():
        job = _run(agent, NEW_MESSAGE)

    assert returned == [long_text]
    assert job["steps"] == [
        {"type": "tool_call", "tool": "query_neptune", "sparql": SELECT},
        {"type": "tool_result", "tool": "query_neptune", "preview": long_text[:500]},
    ]
    assert job["status"] == "complete"
    assert job["answer"] == "answer"


def test_get_schema_goes_through_run_query(agent, monkeypatch):
    _use_agent(agent, monkeypatch, lambda tools: tools["get_schema"]("nf-osi"))
    run_query = MagicMock(return_value=RESULT)
    monkeypatch.setattr(agent, "run_query", run_query)

    job = _run(agent, NEW_MESSAGE)

    (sparql,), kwargs = run_query.call_args
    assert 'STRSTARTS(STR(?term), "http://nf-osi.github.com/terms#")' in sparql
    assert kwargs["source"] == "agent"
    assert job["steps"][0] == {
        "type": "tool_call",
        "tool": "query_neptune",
        "sparql": sparql,
    }


def test_non_select_is_rejected_before_run_query(agent, monkeypatch):
    errors = []

    def script(tools):
        try:
            tools["query_neptune"]("DELETE WHERE { ?s ?p ?o }")
        except ValueError as e:
            errors.append(str(e))
        return "answer"

    _use_agent(agent, monkeypatch, script)
    run_query = MagicMock()
    monkeypatch.setattr(agent, "run_query", run_query)

    job = _run(agent, NEW_MESSAGE)

    assert errors and "Only SPARQL SELECT" in errors[0]
    run_query.assert_not_called()
    assert job["steps"] == []


HOSTNAME = "neptunedbcluster-x.cluster-ro-y.us-east-1.neptune.amazonaws.com"


def test_neptune_timeout_is_an_error_step_the_model_can_narrow(
    agent, monkeypatch, capsys
):
    """#111/#113: a timeout goes back to the model safely, and the job carries on."""
    returned = []
    _use_agent(
        agent,
        monkeypatch,
        lambda tools: returned.append(tools["query_neptune"](SELECT)) or "answer",
    )
    monkeypatch.setattr(
        agent,
        "run_query",
        MagicMock(
            side_effect=requests.exceptions.ReadTimeout(
                f"HTTPSConnectionPool(host='{HOSTNAME}', port=8182): Read timed out."
            )
        ),
    )

    job = _run(agent, NEW_MESSAGE)  # no raise

    assert returned == [f"Error: {TIMEOUT_MESSAGE}"]
    assert job["steps"][-1] == {
        "type": "tool_result",
        "tool": "query_neptune",
        "error": TIMEOUT_MESSAGE,
    }
    assert HOSTNAME not in json.dumps(job)
    assert job["status"] == "complete"
    # Operators still get the full exception.
    (failed,) = [
        json.loads(line)
        for line in capsys.readouterr().out.splitlines()
        if '"agent_query_failed"' in line
    ]
    assert failed["error_code"] == "ReadTimeout" and failed["final"] is True
    assert HOSTNAME in failed["error"]


def test_transient_neptune_failure_raises_without_the_raw_text(agent, monkeypatch):
    raised = []

    def script(tools):
        try:
            tools["query_neptune"](SELECT)
        except RuntimeError as e:
            raised.append(str(e))
        return "answer"

    _use_agent(agent, monkeypatch, script)
    monkeypatch.setattr(
        agent,
        "run_query",
        MagicMock(
            side_effect=requests.exceptions.ConnectionError(f"cannot reach {HOSTNAME}")
        ),
    )

    job = _run(agent, NEW_MESSAGE)

    assert raised == ["SPARQL query failed (ConnectionError)"]
    assert job["steps"][-1] == {
        "type": "tool_result",
        "tool": "query_neptune",
        "error": "Sage Brain could not run this query (job agent-job-1).",
    }
    assert HOSTNAME not in json.dumps(job)


def test_job_failure_stores_a_safe_error_and_logs_the_exception(
    agent, monkeypatch, capsys
):
    def script(tools):
        raise RuntimeError(f"boom from {HOSTNAME}")

    _use_agent(agent, monkeypatch, script)

    with pytest.raises(RuntimeError):  # still re-raised for SQS
        _run(agent, NEW_MESSAGE)

    job = agent.jobs["agent-job-1"]
    assert job["status"] == "error"
    assert (
        job["error"] == "Sage Brain could not answer this question (job agent-job-1)."
    )
    events = [
        json.loads(line)
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("{")
    ]
    (event,) = [e for e in events if e["event"] == "agent_invocation"]
    assert event["error"] == f"boom from {HOSTNAME}"


# ---------------------------------------------------------------------------
# An over-length query becomes an error step; the job continues
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc, message",
    [
        (
            QueryRejected("Query exceeds maximum length of 8000 characters"),
            "Query exceeds maximum length of 8000 characters",
        ),
    ],
)
def test_rejection_is_tool_result_error_and_job_continues(
    agent, monkeypatch, exc, message
):
    returned = []

    def script(tools):
        returned.append(tools["query_neptune"](SELECT))
        returned.append(tools["query_neptune"](SELECT))  # the model tries again
        return "answer"

    _use_agent(agent, monkeypatch, script)
    monkeypatch.setattr(agent, "run_query", MagicMock(side_effect=[exc, RESULT]))

    job = _run(agent, NEW_MESSAGE)  # handler did not raise: the SQS message succeeds

    assert returned == [f"Error: {message}", RESULT.text]
    assert job["steps"] == [
        {"type": "tool_call", "tool": "query_neptune", "sparql": SELECT},
        {"type": "tool_result", "tool": "query_neptune", "error": message},
        {"type": "tool_call", "tool": "query_neptune", "sparql": SELECT},
        {"type": "tool_result", "tool": "query_neptune", "preview": RESULT.text},
    ]
    assert job["status"] == "complete"
    assert job["answer"] == "answer"


# ---------------------------------------------------------------------------
# T123 / T503 — only the {job_id, question, user_id, source_ip} shape; never a credential
# ---------------------------------------------------------------------------


def test_invocation_log_carries_principal(agent, monkeypatch, capsys):
    _use_agent(agent, monkeypatch, lambda tools: "answer")

    _run(agent, NEW_MESSAGE)
    _run(agent, OTHER_MESSAGE)

    out = capsys.readouterr().out
    events = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    invocations = [e for e in events if e["event"] == "agent_invocation"]
    assert [e["principal"] for e in invocations] == ["3412345", "3499999"]


def test_old_api_message_fails_the_job_and_never_keeps_the_token(
    agent, monkeypatch, capsys
):
    """A straggler from the deleted /ask API has no user_id: fail it, don't run or log the token."""
    scripted = _use_agent(agent, monkeypatch, lambda tools: "answer")
    ScriptedAgent.instances.clear()
    token = "Bearer legacy-secret-token"

    _run(agent, {"job_id": "agent-job-4", "question": "q?", "authorization": token})

    assert agent.jobs["agent-job-4"]["status"] == "error"
    assert scripted not in ScriptedAgent.instances
    assert "legacy-secret-token" not in capsys.readouterr().out
    assert token not in json.dumps(agent.jobs)


def test_message_without_identity_fails_the_job_without_running(agent, monkeypatch):
    scripted = _use_agent(agent, monkeypatch, lambda tools: "answer")
    ScriptedAgent.instances.clear()

    _run(agent, {"job_id": "agent-job-3", "question": "q?"})

    assert agent.jobs["agent-job-3"]["status"] == "error"
    assert "user_id" in agent.jobs["agent-job-3"]["error"]
    assert scripted not in ScriptedAgent.instances


# ---------------------------------------------------------------------------
# Warm-instance isolation: nothing from one job leaks into the next
# ---------------------------------------------------------------------------


def test_no_state_leaks_between_jobs_on_a_warm_instance(agent, monkeypatch):
    captured_tools = []

    def script(tools):
        captured_tools.append(tools)
        tools["query_neptune"](SELECT)
        return "answer"

    _use_agent(agent, monkeypatch, script)
    run_query = MagicMock(return_value=RESULT)
    monkeypatch.setattr(agent, "run_query", run_query)

    _run(agent, NEW_MESSAGE)
    _run(agent, OTHER_MESSAGE)

    first, second = run_query.call_args_list
    assert first.kwargs["principal"] == "3412345"
    assert first.kwargs["source_ip"] == "198.51.100.7"
    assert second.kwargs["principal"] == "3499999"
    assert second.kwargs["source_ip"] == "203.0.113.9"
    assert second.kwargs["job_id"] == "agent-job-2"
    # Each job's trace holds only its own steps.
    assert len(agent.jobs["agent-job-1"]["steps"]) == 2
    assert len(agent.jobs["agent-job-2"]["steps"]) == 2
    # A tool kept from the first job still runs as the first job's caller.
    captured_tools[0]["query_neptune"](SELECT)
    assert run_query.call_args.kwargs["principal"] == "3412345"
    assert len(agent.jobs["agent-job-2"]["steps"]) == 2


def test_no_module_level_caller_state(agent):
    for name in ("_auth_header", "_current_job_id", "_steps"):
        assert not hasattr(agent, name)


def test_retry_attempt_starts_a_clean_trace(agent, monkeypatch):
    calls = []

    def script(tools):
        calls.append(1)
        tools["query_neptune"](SELECT)
        if len(calls) == 1:
            raise RuntimeError("ServiceUnavailableException: try later")
        return "answer"

    _use_agent(agent, monkeypatch, script)
    monkeypatch.setattr(agent, "run_query", MagicMock(return_value=RESULT))
    monkeypatch.setattr(agent.time, "sleep", lambda s: None)

    job = _run(agent, NEW_MESSAGE)

    assert len(calls) == 2
    assert len(job["steps"]) == 2
    assert job["status"] == "complete"


# ---------------------------------------------------------------------------
# Parity rows 12a, 16 — real sagebrain_core on the agent path (Neptune patched)
# ---------------------------------------------------------------------------


@pytest.fixture
def neptune(monkeypatch):
    monkeypatch.setenv("NEPTUNE_ENDPOINT", "reader.example")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    resp = MagicMock(status_code=200, text=RESULT.text, headers={})
    with patch(
        "sagebrain_core.neptune.requests.post", return_value=resp
    ) as post, patch("sagebrain_core.neptune.SigV4Auth"), patch(
        "sagebrain_core.neptune.botocore.session.Session"
    ):
        yield post


def _queries(n):
    return lambda tools: [tools["query_neptune"](SELECT) for _ in range(n)] and "a"


def test_agent_path_sparql_audit_event(agent, monkeypatch, neptune, capsys):
    _use_agent(agent, monkeypatch, _queries(1))

    _run(agent, NEW_MESSAGE)

    events = [
        json.loads(line)
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("{")
    ]
    (event,) = [e for e in events if e["event"] == "sparql_query"]
    assert set(event) == {
        "event",
        "job_id",
        "query",
        "query_length",
        "source",
        "principal",
        "source_ip",
        "user_agent",
        "status_code",
        "duration_ms",
        "timestamp",
    }
    assert event["source"] == "agent"
    assert event["principal"] == "3412345"
    assert event["job_id"] == "agent-job-1"
    assert event["source_ip"] == "198.51.100.7"
    assert event["query"] == SELECT
    assert event["status_code"] == 200


def test_over_length_agent_query_never_reaches_neptune(agent, monkeypatch, neptune):
    over = "SELECT ?s WHERE { ?s ?p ?o }" + " " * limits.QUERY_MAX_CHARS + "LIMIT 1"
    returned = []
    _use_agent(
        agent,
        monkeypatch,
        lambda tools: returned.append(tools["query_neptune"](over)) or "answer",
    )

    job = _run(agent, NEW_MESSAGE)

    neptune.assert_not_called()
    message = f"Query exceeds maximum length of {limits.QUERY_MAX_CHARS} characters"
    assert returned == [f"Error: {message}"]
    assert job["steps"][-1] == {
        "type": "tool_result",
        "tool": "query_neptune",
        "error": message,
    }
    assert job["status"] == "complete"


def test_service_agent_query_never_reaches_neptune(agent, monkeypatch, neptune):
    """Spec 004 FR-15: a federated query is the model's to fix, like an over-length one."""
    federated = "SELECT * WHERE { SERVICE <https://example.org/sparql> { ?s ?p ?o } }"
    returned = []
    _use_agent(
        agent,
        monkeypatch,
        lambda tools: returned.append(tools["query_neptune"](federated)) or "answer",
    )

    job = _run(agent, NEW_MESSAGE)

    neptune.assert_not_called()
    message = "SERVICE (federated query) is not permitted"
    assert returned == [f"Error: {message}"]
    assert job["steps"][-1] == {
        "type": "tool_result",
        "tool": "query_neptune",
        "error": message,
    }
    assert job["status"] == "complete"


def test_system_prompt_says_the_default_graph_is_the_latest_snapshot(agent):
    """Spec 004 FR-17: versions aren't the model's to choose."""
    prompt = agent.SYSTEM_PROMPT
    assert "latest published snapshot of each portal" in prompt
    assert "Do not use FROM, FROM NAMED or GRAPH" in prompt
    assert "SERVICE" in prompt
