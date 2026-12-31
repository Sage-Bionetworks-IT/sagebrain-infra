# sage-brain-infra

AWS CDK (Python) infrastructure for the Sage Brain project. Deploys an Amazon Neptune graph database with a Synapse-authenticated read-only API (API Gateway + Lambda) and a Bedrock Strands AI agent API.

**Memory bank:** start with [docs/memory/README.md](docs/memory/README.md). It holds the decisions
and their PRs, open work by theme, gotchas, and runbooks (e.g. direct Neptune access via a
temporary bastion). Update it in the same PR that changes a fact it records.

## AWS Profile

Each environment has its own AWS account and profile:

| Env | Profile | Stacks |
|---|---|---|
| dev | `--profile sagebrain-dev` | `app-dev-*` |
| prod | `--profile sagebrain` | `app-prod-*` |

Examples below use `sagebrain`. Substitute `sagebrain-dev` (and `app-dev-*`) for dev. Log in first:

```bash
aws --profile sagebrain-dev sso login   # dev
aws --profile sagebrain sso login       # prod
```

## Stacks

| Stack | Name | Purpose |
|---|---|---|
| NetworkStack | `app-dev-network` | VPC, subnets, VPC endpoints |
| NeptuneStack | `app-dev-neptune` | Neptune cluster + S3 data bucket + load role |
| NeptuneApiStack | `app-dev-neptune-api` | Query job backend: table, queue and SPARQL worker behind `/query` |
| NeptuneAgentStack | `app-dev-neptune-agent` | Agent job backend: table, queue and Bedrock Strands worker behind `/ask` (async NL-to-SPARQL) |
| NeptuneVizStack | `app-dev-neptune-viz` | Open-source Graph Explorer on Fargate behind an IP-restricted ALB (VPN-only). **Dev only**: not in prod |
| NeptunePipelineStack | `app-dev-neptune-pipeline` | Append-only ingestion — S3 `manifest.ttl` → EventBridge → Step Functions → Neptune bulk loader (one named graph per snapshot) |
| ApiEdgeStack | `app-dev-api` | Unified API (spec 001): the one REST API: `/query`, `/ask` and public docs at `/api`, in front of the job tables/queues. `API_EDGE.enabled` (on in dev and prod) |
| MonitoringStack | `app-dev-monitoring` | Dashboard for the workers, queues/DLQs, job tables and Neptune, plus the DLQ and Neptune low-memory (`FreeableMemory`, `MONITORING_ALARMS`) alarms (the API's own alarms and dashboard are in `app-dev-api`) |

## S3 Data Bucket

Each contribution is a snapshot per portal, keyed by a date or a release tag, preserving a historical data lake. The
ingestion pipeline (below) loads it into its own named graph:

```
s3://<NeptuneDataBucketName>/
  {portal}/{tag}/   ← tag: YYYY-MM-DD, or a release such as v97
    data/          ← Turtle only; this whole prefix is bulk loaded
    other/         ← optional: anything that is not Turtle
    manifest.ttl   ← written LAST; its arrival triggers the load
```

Any principal authenticated to the AWS account can upload to the bucket. Bucket name, cluster endpoint, and load role ARN are all in the `app-dev-neptune` CloudFormation outputs (`NeptuneDataBucketName`, `NeptuneClusterEndpoint`, `NeptuneLoadRoleArn`).

## Automated Ingestion Pipeline: src/neptune_pipeline_stack.py

Data reaches Neptune only through the **append-only pipeline**: a transform pipeline deposits a snapshot per portal in S3 and writes
`manifest.ttl` **last** as the completion sentinel; its arrival drives a Neptune bulk load
with no human in the loop.

### S3 layout it expects
```
s3://<NeptuneDataBucketName>/
  nf/2026-10-14/          ← or reactome/v97/
    data/
      <anything>.ttl      ← full Turtle snapshot files (any names) — THE LOAD PATH
    other/                ← optional: anything that is not Turtle lives outside data/
    manifest.ttl          ← written LAST; its ObjectCreated event triggers the load
```
Generic across portals — any `{portal}/{tag}/manifest.ttl` works, where `tag` is `YYYY-MM-DD` or
`v` + a digit + `[0-9A-Za-z.-]*` (`v97`, `v3.1`, `v1.0.0-rc1`); any other key fails as `BadManifestKey`.
Portals starting with `_` are reserved. `nf` is the first portal. **Tags are immutable once
published:** a correction goes under a new tag (the next date, or a new version).

**Only `{portal}/{tag}/data/` is loaded.** Neptune's bulk loader takes a literal S3
prefix — there is no include/exclude, glob, or extension filter, and it parses *every*
object under `source` as Turtle. With `failOnError=TRUE`, one non-RDF object fails the
entire snapshot load rather than being skipped. So the contract for depositors is
"only Turtle lives under `data/`"; put README/CSV/logs/etc. in a sibling folder.

### Flow
```
S3 "Object Created" (EventBridge) → EventBridge Rule (key suffix "manifest.ttl")
  → Step Functions:  Prepare → Route
       ├─ duplicate event / load in progress → Skip (Succeed)
       ├─ tag already loaded  → Publish → Succeed             (rollback or no-op; no reload)
       ├─ tag's last load failed → DropBatch (loop) ─┐
       └─ new tag ───────────────────────────────────┴→ StartLoad → Wait 30s → CheckLoad → Choice
                                                 ├─ IN_PROGRESS → Wait (loop)
                                                 ├─ LOAD_COMPLETED → RecordSuccess → Publish → Succeed
                                                 └─ failed → RecordFailure → Fail → Alarm
     any step after Prepare fails → Abort (row → error) → Fail → Alarm
```
- **Step Functions** (not a polling Lambda) owns the Wait/Check and drop loops, so very large
  loads aren't bounded by the 15-min Lambda timeout. Each `loader.py` invocation is one
  SigV4-signed HTTP call to Neptune or one DynamoDB write (`prepare` / `drop` / `start` / `check`
  / `record` / `publish` / `abort` via the `action` field); the Lambda timeout is 150 s for a drop batch.
- **Live registry** — `Publish` writes `{portal: "_live", snapshot: <portal>, named_graph,
  released_at}` into the tracking table, only if absent or older than this arrival. Of a portal's
  loaded snapshots, the **last to arrive** (`released_at` = execution start time) is live; a failed
  load is never published. Re-uploading an older tag's `manifest.ttl` rolls the portal back without
  a reload. Re-uploading a failed tag first deletes its (never-published) graph in
  `NEPTUNE_PIPELINE.drop_batch_size` batches (dev 100k, prod 300k), then reloads it.
- **One named graph per snapshot** — each snapshot's `data/` prefix loads into
  `urn:sagebrain:{portal}:{tag}` (via the bulk loader's `parserConfiguration.namedGraphUri`),
  so every historical version stays isolated. `manifest.ttl` is the trigger only and is **not**
  loaded (it sits outside the load path) — snapshot lineage lives in the DynamoDB tracking table.
- Loads target the **writer/cluster endpoint** (bulk loads can't go to the reader).
  `failOnError=TRUE` (append-only surfaces bad data); `queueRequest=TRUE` (queue behind an
  in-flight load).
- **Idempotent** — the tracking table stores each manifest PUT's S3 `sequencer`. A duplicate S3
  event (same sequencer) is skipped; any re-upload is a new PUT with a new sequencer, even when its
  bytes and etag are identical. Each row also records `released_at`, the execution start time.
- **DynamoDB tracking table** (`app-dev-neptune-pipeline-loads`, PK `portal` / SK `snapshot`)
  is the append-only lineage/audit trail — no TTL. **Each** failed or timed-out execution emails
  `ALARM_EMAIL` once (EventBridge rule → the API's alarm topic) with its error, cause and a console
  link. The Fail states carry the real error (`cause_path`): the loader's exception for a bad key
  or for a step that failed after the claim (`LoadAborted`), or the snapshot plus Neptune's load errors (`record` returns `error`). The rule-DLQ alarm emails too;
  the failed-executions alarm has no action, since an alarm emails once per incident. A descending query gives the latest
  snapshot graph per portal. Every load emits a structured `{"event":"kg_load", ...}` log line.

### Sample manifest.ttl
See [docs/manifest.ttl.example](docs/manifest.ttl.example). The pipeline does **not** parse the
manifest for control flow (it derives everything from the key and loads the whole `data/`
prefix) — the manifest is purely the completion sentinel. A future Strategy-A delta mode could
parse it for explicit insert/delete file lists.

### Querying a snapshot
Neptune's own SPARQL **default graph is the union of all named graphs**. With
`NEPTUNE_API.graph_scoping` on (dev and prod), `/query` and `/ask` don't see
that union: `sagebrain_core.execute_query` sends each portal's live graph from the registry as
**both** `default-graph-uri` and `named-graph-uri` (one alone empties either plain patterns or
`GRAPH` patterns). Those protocol parameters override `FROM` / `FROM NAMED`, so callers can't
reach older, failed or unregistered graphs. An empty registry sends `urn:sagebrain:none`
(matches nothing, never the union); a registry read error fails the query. The list is cached
60 s (`live_graphs_cache_seconds`) per Lambda instance, and logged as `graphs` in `sparql_query`.

Graph Explorer and the bastion still see every graph. To read one version directly there:
```sparql
SELECT (COUNT(*) AS ?n) WHERE { GRAPH <urn:sagebrain:nf:2026-04-25> { ?s ?p ?o } }
```

### Deploy / operate
```bash
# Deployed by CI with the rest (see Deployment); app-dev-neptune holds EventBridge on the bucket
# Watch executions
aws --profile sagebrain stepfunctions list-executions \
  --state-machine-arn $(aws --profile sagebrain cloudformation describe-stacks \
    --stack-name app-dev-neptune-pipeline \
    --query "Stacks[0].Outputs[?OutputKey=='LoadPipelineStateMachineArn'].OutputValue" --output text)
```
Config lives under `NEPTUNE_PIPELINE` in `config/base.yaml` (`enabled`, `graph_uri_template`,
`parallelism`, `wait_seconds`, `drop_batch_size`). `config/dev.yaml` repeats the whole block
(shallow merge).

Seed the registry from the tracking table once per env, before turning on query scoping:
`python tools/backfill_live_registry.py --profile sagebrain-dev --env dev --portal nf --dry-run`
(then without `--dry-run`). It never overwrites an existing entry.

## Deployment

Never run `cdk deploy`. CI deploys on push to the env branch: merging to `dev` runs
`.github/workflows/deploy-dev.yaml` and merging to `prod` runs `deploy-prod.yaml`, each
`cdk deploy --all --require-approval never`. Promotion to prod is a `dev` → `prod` PR. Because every
stack deploys at once, ordering constraints between stacks (e.g. dropping a cross-stack export
that a deployed stack still imports) need separate PRs, each deployed before the next merges.

```bash
cdk diff --context env=dev --profile sagebrain-dev   # what a merge to dev would change
```

## Query jobs: src/lambda/ (async job pattern)

`POST /query` and `GET /query/{job_id}` are served by the unified API (`src/lambda_edge/jobs.py`,
below); this stack holds the job table, the queue and the worker.

### query.py — SQS worker
- SQS-triggered (batch size 1), runs in VPC to reach Neptune
- **Reserved concurrency per env** (`NEPTUNE_API.query_worker_concurrency`: dev 5, prod 10) — extra jobs
  wait in SQS rather than pushing the single serverless Neptune instance to max NCU (spec 001 D-14)
- Neptune's JSON is stored without its pretty-print whitespace. A result still over 350 KB
  (`limits.MAX_RESULT_BYTES`) marks the job `error` instead of failing the DynamoDB
  write (D-16)
- Thin wrapper: job state (running → complete/error) in DynamoDB; the Neptune call itself is
  `sagebrain_core.neptune.execute_query` from the **`sagebrain_core` Lambda layer** (`core/`,
  built by `src/core_layer.py`)
- Signs requests with SigV4 (`neptune-db` service)
- **120 s Neptune timeout** (`limits.NEPTUNE_QUERY_TIMEOUT_SECONDS`, Neptune's own `neptune_query_timeout`). The
  HTTP wait is 125 s (`NEPTUNE_CLIENT_TIMEOUT_SECONDS`), so Neptune stops a slow query itself with
  `TimeLimitExceededException` and the worker never abandons one still running (#112). Lambda timeout 150 s, SQS visibility 180 s
- **Final vs retried failures** (`sagebrain_core.failures.classify`, #111/#113): a job `error` is a stable message that's safe
  to show users, never the raw exception. A timeout, malformed query, memory/limit exhaustion or other 4xx fails the job with
  no SQS retry (Neptune already did the work); connection errors, throttling, 429, other 5xx and registry read errors are
  retried. Classified by Neptune's JSON `code`, not HTTP status; `sparql_query` logs `error_code` on failures
- Only has `ReadDataViaQuery`, `GetEngineStatus`, `GetQueryStatus` IAM permissions
- **Logs every query** to CloudWatch as structured JSON: `job_id`, `source`, `principal`, IP, user agent, duration, status.
  `principal` is the message's `user_id` (D-19); a message without one fails its job

### core/sagebrain_core — shared server-side query service
- `limits.py` — every threshold value; a test asserts it equals `api/openapi.yaml` `x-sagebrain-limits`
- `validation.py` — `validate_query` / `validate_question` (trim, type, length, no `SERVICE`;
  contract error strings)
- `neptune.py` — `execute_query`: SigV4, timeout, graph scoping, `sparql_query` audit log
- `graphs.py` — `live_graphs`: the registry's live graph per portal, cached 60 s (spec 004)
- `query_service.py` — `run_query` = validate + execute, for in-process callers (the agent)
- No rate limiting here (spec 001 R-5): API Gateway throttles HTTP callers, each worker's reserved
  concurrency bounds its own. `POST /query` validates at submit; the worker only executes, after
  re-checking `SERVICE` (spec 004 FR-15) for a message that skipped validation
- Tests: `tests/unit/core/`; `tests/conftest.py` puts `core/` on `sys.path`

## Agent jobs: src/lambda_agent/ (async job pattern)

SQS + DynamoDB implement a fire-and-poll pattern that eliminates the 29s API Gateway timeout.

### Flow
```
POST /ask (app-*-api)  →  SQS  →  agent.py (worker)  →  DynamoDB
GET /ask/{job_id} (app-*-api)  →  DynamoDB
```

### agent.py — SQS worker
- SQS-triggered (batch size 1). Uses [Strands Agents SDK](https://strandsagents.com) with a `query_neptune` tool
- Model: `us.anthropic.claude-sonnet-5-5` in dev, `us.anthropic.claude-sonnet-4-6` in prod (cross-region inference profiles), set per environment by
  `AGENT.bedrock_model_id` in `config/base.yaml` (override in `config/<env>.yaml`). Each model needs its
  Bedrock Marketplace agreement accepted once per account, or calls fail with `AccessDeniedException`
- Calls `sagebrain_core.query_service.run_query` **in-process** (spec 001 Phase 1b): validation, the 120 s
  Neptune timeout and the `sparql_query` audit log (`source=agent`, `principal=<user_id>`) all come from
  `sagebrain_core`. `_safe_sparql` (SELECT-only) runs first. Over-length queries and final query failures (e.g. a timeout) become
  `tool_result` error steps, so the model can narrow its query, and the job continues. Runs in VPC with read-only `neptune-db` IAM + 8182 ingress.
  Its rate bound is the reserved concurrency of 10 (`agent_worker_concurrency` in the contract)
- SQS message: `{job_id, question, user_id, source_ip}`; one without `user_id` fails its job. No credential
  is ever in the message
- Writes `status=complete` (with `answer`/`steps`) or `status=error` to DynamoDB when done
- **Logs every invocation** to CloudWatch: `job_id`, question, status, step count, duration
- Concurrency capped at 10 — prevents Bedrock/Neptune overload under burst traffic
- Failed jobs retry twice then land in the DLQ. The job's `error` is a safe message. Lambda timeout 600 s, SQS visibility 720 s
- Requires **Bedrock model access** enabled in AWS Console → Bedrock → Model access (one-time account setup)

### DynamoDB job items
- TTL: 24 hours after creation
- `status`: `pending` → `running` → `complete` | `error`

## Unified API (spec 001): src/api_edge_stack.py

One REST API (stage named after the env: `/dev` in dev, `/prod` in prod). It replaced the two old
APIs, deleted in Phase 5 (T503). The tables, queues and workers stay in `app-*-neptune-api` /
`app-*-neptune-agent`.
- `src/lambda_edge/jobs.py` — the four submit/status handlers (one module, one handler per Lambda),
  on the `sagebrain_core` layer. The old Lambdas' responses plus the spec deviations: lowercase
  headers (D-1), 400 for non-string/non-object bodies (D-2), 413 over 256 KiB (D-5), `X-Source` ≤ 64
  (D-11), `Retry-After: 2` while pending/running (D-15), `user_id` in the query message (D-19), and
  no credential in the `/ask` message (D-8). Held to `tests/contract/cases.yaml` `expect`.
- `src/lambda_docs/` — `GET /api` (Swagger UI, assets inlined), `/api/openapi.{json,yaml}` (the
  contract, `servers` set to the calling stage). `bundle.py` copies the contract in and fetches a
  pinned Swagger UI 5 from npm with an integrity check at bundle time (needs Docker + network).
- Every throttle/timeout/retry value is read from `api/openapi.yaml` `x-sagebrain-limits` via
  `src/contract.py`; `tests/unit/test_api_edge_stack.py` checks routes equal the contract's paths.
- Unknown paths and methods: 404 `Not Found` from mock `ANY` methods on every resource plus a root
  `{proxy+}` (a gateway response alone misses requests that carry a Bearer header; see gotchas).
- Gateway responses: 401 `Unauthorized` for every denial, 404 `Not Found` for unknown routes, 503 +
  `Retry-After: 300` when the authorizer raises, 429 + `Retry-After: 1` when throttled; all with CORS.
- Alarms and dashboard (`app-{env}-api-overview`, Phase 3): `src/api_edge_monitoring.py`. 5XX except
  503, Synapse unavailable (60 min of 503s; the ~30 min Sunday maintenance stays quiet), 15 min of
  429s on a status method, requests/day (1M reopens R-1), oldest queued job. 5XX/503/429 come from
  access-log metric filters: `5XXError` includes the authorizer's 503. Thresholds in `API_EDGE_ALARMS` (`config/base.yaml`); alarms
  email `ALARM_EMAIL` (per env) via SNS, which needs a one-time subscription confirmation. That topic
  is the env's only alarm topic: `app.py` passes it (`ApiEdgeStack.alarm_topic`) to the monitoring
  stack's job DLQ alarms, the pipeline's rule-DLQ alarm and its per-failure email rule
- Probes: `tools/parity_probe.py` (same base twice; compares deployments, e.g. dev vs prod) and
  `tools/load_probe.py` (`load`: design-target polling; `burst`: 600 POSTs → some 429s, each with D-18's headers). Dev results (T210) are in
  the spec's `research.md`.

```bash
aws --profile sagebrain-dev cloudformation describe-stacks --stack-name app-dev-api \
  --query "Stacks[0].Outputs" --output table      # ApiBaseUrl, ApiDocsUrl
```

Test with curl (`<base>` is `ApiBaseUrl`, ending in `/dev` or `/prod`):
```bash
JOB_ID=$(curl -s -X POST <base>/query \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <synapse-pat>" \
  -d '{"query": "SELECT * WHERE { ?s ?p ?o } LIMIT 5"}' \
  | python3 -c "import sys,json; print(json.load(sys.stdin)['job_id'])")
curl -H "Authorization: Bearer <synapse-pat>" <base>/query/$JOB_ID   # same for /ask {"question": ...}
```

## Graph Explorer Visualization: src/neptune_viz_stack.py

Open-source [Graph Explorer](https://github.com/aws/graph-explorer) for visually browsing the knowledge graph — for non-technical users.
**Dev only** (SKG-230): it has no user identity and no audit log, so prod doesn't run it. Prod users go
through `/query` and `/ask`.

### Architecture
- Single **Fargate** task running `public.ecr.aws/neptune/graph-explorer:latest` (X86_64) in **private subnets**, no public IP.
- The task signs Neptune requests with **SigV4** (`IAM=true`, `SERVICE_TYPE=neptune-db`) using a least-privilege task role — read-only `neptune-db` actions only (same set as the query worker). `GRAPH_TYPE=sparql` (RDF triplestore). The proxy is locked to our cluster via `PROXY_SERVER_ALLOWED_DB_ORIGINS`.
- Fronted by an **internet-facing ALB on plain HTTP (port 80)** whose security group admits **only Sage's network egress IP** (`52.44.61.21/32`, set in `config/*.yaml` as `NEPTUNE_VIZ.allowed_cidrs`). Graph Explorer has no auth of its own — **the SG IP allow-list IS the access control**. Reach it over the Sage VPN.
- Gated by `NEPTUNE_VIZ.enabled` (default `false`; only `config/dev.yaml` enables it, and a test pins prod off).

### Access
```bash
# Get the URL (only resolves/loads from the Sage VPN)
aws --profile sagebrain-dev cloudformation describe-stacks \
  --stack-name app-dev-neptune-viz \
  --query "Stacks[0].Outputs[?OutputKey=='GraphExplorerUrl'].OutputValue" --output text
# → http://<alb-dns>/explorer
```
A default connection to Neptune is pre-configured, so the graph loads on first open. To grant more users, add their egress CIDR to `NEPTUNE_VIZ.allowed_cidrs` and redeploy.

### Caveats
- Queries go **directly** to Neptune via SigV4 — they do **not** pass through the audit-logged `/query` chokepoint, so Graph Explorer activity is not captured in the SPARQL audit log.
- HTTP only (no TLS): traffic between the VPN client and the ALB is unencrypted within the Sage network. To add TLS, supply an ACM cert + DNS and switch the listener to HTTPS.
- Defaults to the `latest` image tag — set `NEPTUNE_VIZ.image` in `config/<env>.yaml` to a pinned tag or `@sha256:<digest>` for reproducible deploys.

## Query Audit Logging

All queries (`/query` worker and the agent's in-process `run_query`) are logged as `{"event": "sparql_query", ...}`. Agent invocations are logged as `{"event": "agent_invocation", ...}` in the agent Lambda log group. Use `"source": "agent"` vs `"source": "direct"` to distinguish callers.

CloudWatch Insights query:
```
fields @timestamp, source, query, duration_ms
| filter event = "sparql_query"
| sort @timestamp desc
```

## Bedrock / Agent: Known Gotchas

- Claude 4 models require **cross-region inference profile IDs** (prefix `us.`) — base model IDs like `anthropic.claude-sonnet-4-6` return `ValidationException`
- Model access must be enabled per-account in the Bedrock console before first use — the Lambda IAM role alone is not sufficient
- Claude 3.x models are marked Legacy in this account — use Claude 4+ only
- Lambda architecture must be `ARM_64` when bundling on Apple Silicon — `pydantic_core` and other compiled deps will fail on x86 otherwise

## Environment / Config

Environments are selected via CDK context: `--context env=dev` (default: `dev`).
Config files live in `config/`. `base.yaml` is merged with the env-specific file.

## Spec-Driven Development

Rules are in [docs/memory/constitution.md](docs/memory/constitution.md); each feature gets
`specs/NNN-name/{spec,plan,tasks}.md` (copy `specs/_template/`). Active feature:
[specs/001-unified-api](specs/001-unified-api/spec.md) — merging the two REST APIs into one
API Gateway endpoint (`/query`, `/ask`, public docs at `/api`) with an OpenAPI contract; see its
[parity-matrix.md](specs/001-unified-api/parity-matrix.md) for where every threshold is enforced.
Draft: [specs/002-kg-governance-rebac](specs/002-kg-governance-rebac/spec.md) — per-caller KG
governance, always enforced and fail-closed: query-time ACL (open to registered users) and
managed-ACT access-requirement checks in Cedar/AVP, over two DynamoDB tables exported from the
Synapse warehouse; Stage 2: per-user and team ACLs.
Draft: [specs/003-agent-memory-hindsight](specs/003-agent-memory-hindsight/spec.md) — a local,
rebuildable Hindsight bank per computer, synced on a schedule from this repo, the depositor repos,
GitHub and SKG Jira, so agents recall facts instead of reading `docs/memory/`.
Draft: [specs/004-latest-graph-scoping](specs/004-latest-graph-scoping/spec.md) — queries see only
the latest published snapshot of each portal (via `default-graph-uri`/`named-graph-uri`),
release-keyed tags (#61), invisible failed loads (#51).

- **Query limits are server-side.** The agent calls the shared query service in-process (not
  `POST /query` over HTTP), so every query limit and the `sparql_query` audit log live in that
  service — never only in API Gateway. Rate is the exception: API Gateway throttles HTTP callers
  and the agent worker's reserved concurrency bounds the agent.
- `tests/contract/cases.yaml` — shared request/response vectors; the edge handlers must pass
  every one (`tests/unit/test_edge_handlers.py`).
- `tests/contract/test_cases_match_spec.py` — every expected body validates against the spec.
- `tools/parity_probe.py` — replays the vectors against live deployments and diffs them.

## Testing

```bash
# All unit tests
python -m pytest tests/ -s -v

# Validate synthesis
cdk synth --context env=dev

# Pre-commit (lint/validate)
pre-commit run --all-files

# Lint the OpenAPI contract (CI also runs oasdiff breaking-change checks on PRs)
npx --yes @redocly/cli@2 lint api/openapi.yaml --config api/.redocly.yaml
```

The API contract is [api/openapi.yaml](api/openapi.yaml): change it first, then the code
(constitution I). Thresholds are declared in its `info.x-sagebrain-limits`; per-env values
live in `config/`.

Tests live in `tests/unit/`. Lambda handler tests import from `src/lambda/` via a `sys.path` insert at the top of [test_query_handler.py](tests/unit/test_query_handler.py).

## Key Design Decisions

- Neptune has **IAM auth enabled** — all requests must be SigV4-signed. Plain `curl` returns `AccessDeniedException`.
- Neptune security group has **no broad ingress rules**. Each consumer stack (Lambda) adds a targeted SG-to-SG `CfnSecurityGroupIngress` rule on port 8182 to avoid cross-stack cyclic references.
- The query and agent workers use the **read endpoint** only, scoped to read-only IAM actions.
- The API is **POST only** — GET was removed to avoid URL length limits for complex SPARQL queries.
- **Synapse team-gated auth** — the API requires a valid Synapse PAT/OAuth token and membership in the environment's Synapse team (dev: 273957, prod: 3605470) (`AUTH.synapse_team_id`). The Lambda authorizer validates via Synapse's `/userProfile` + `/team/{id}/member/{userId}/membershipStatus` endpoints; successful results are cached 5 min in the authorizer Lambda's memory (API Gateway caching is off).
- **S3 bulk loader** is used for all data loading — not SPARQL INSERT batches. Neptune assumes `NeptuneLoadRole` (trusted by `rds.amazonaws.com`) to read from S3.
- **Snapshot-partitioned S3 layout** (`{portal}/{tag}/data/`, tag a date or `v…` release) preserves a historical data lake. Each snapshot loads append-only into its own named graph; nothing resets Neptune.
- **`/query` and `/ask` are async (submit + poll)** — Neptune SPARQL on prod's ~32M live triples takes seconds to the 120 s limit; synchronous API Gateway has a hard 29s limit. SQS + DynamoDB decouples HTTP from execution for both `/query` and `/ask`.
- **Agent calls the shared query service in-process** (`sagebrain_core.run_query`), not `/query` over HTTP. The chokepoint is the library, not the endpoint: the same validation, Neptune timeout and `sparql_query` audit log apply to every caller.
- **Worker concurrency is capped** — query worker per env (dev 5, prod 10) to protect the single Neptune instance; agent worker capped at 10 concurrent invocations to prevent Bedrock rate-limit errors under burst traffic.
- **Agent Lambda is ARM_64** — bundled with `platform=linux/arm64` to match compiled dependencies on Apple Silicon dev machines.
