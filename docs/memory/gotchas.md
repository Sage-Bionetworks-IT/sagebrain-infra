# Gotchas

Symptom → cause → fix. Add one when something cost you more than 15 minutes.

## AWS access
- **Laptop → Neptune times out on :8182.** The cluster is in private subnets only, and there's no
  bastion or SageMaker anymore. Use the [temporary bastion](runbooks/direct-neptune-access.md).
- **`iam:CreateRole` AccessDenied** on the SSO `Developer` role. Developers can't create IAM roles
  or instance profiles by hand, but CloudFormation can (via the CDK bootstrap exec role), so put any
  IAM you need in a stack.
- **zsh doesn't word-split `$VAR`**: `P="--profile x"; aws $P …` passes one argument and the CLI
  rejects it. Write flags out, or use `AWS_PROFILE=…`.
- **Bedrock `AccessDeniedException` mentioning Marketplace `ViewSubscriptions`/`Subscribe`**: the
  model's Marketplace agreement hasn't been accepted in this account. Open the model once in the
  Bedrock console (per model, per account). Don't grant `aws-marketplace:*` to the worker role.
- **`cdk synth` fails on `DescribeAvailabilityZones`** with default credentials. Log in with SSO and
  pass `--profile`.
- **A stack shows `UPDATE_ROLLBACK_COMPLETE` for months after one failed update.** A later deploy
  with no changes doesn't update the status. Check `cdk diff` before assuming it's broken:
  `app-dev-monitoring` has shown it since the 2026-09-04 cost-anomaly attempt (#55, reverted in
  #57) with no differences from the code.
- **Deleting a resource another stack references fails the deploy** ("Cannot delete export … as it
  is in use by …"). CDK turns every cross-stack reference into an auto-generated export, and
  CloudFormation updates the producer first. Two deploys: drop the reference and keep the export
  with `producer.export_value(...)`, then delete both. Find importers with
  `aws cloudformation list-imports --export-name <name>` (spec 001 T126, T502).
- **Strands prints the streamed answer to stdout by default**, glued onto the next log line, so
  JSON log events stop parsing in Insights. Pass `callback_handler=None` to `Agent`.
- **An unknown API Gateway route returns 403 `IncompleteSignatureException` when the request has a
  Bearer header**, even with `MISSING_AUTHENTICATION_TOKEN` remapped to 404. API Gateway parses the
  header as SigV4, and that error has no gateway response type (it falls to `DEFAULT_4XX`, whose
  status applies to everything). Route the request instead: mock `ANY` methods plus a root
  `{proxy+}` (`src/api_edge_stack.py`). A mock can't parse a passed-through body, so give it
  request templates and `PassthroughBehavior.NEVER` (other types get 415, not 500).
- **Setting `AWS_REGION` in a Lambda's environment fails the deploy**: it's reserved, and the runtime
  always sets it. Read it; don't set it.

## Neptune
- **`DROP GRAPH` on ~2M triples → `TimeLimitExceededException` after 120s** (the default
  `neptune_query_timeout`). The update rolls back atomically, so nothing is deleted. Delete in
  `LIMIT 300000` batches instead (≈50s each on prod serverless). `bastion.sh drop` does this.
- **A tag stuck `in_progress` skips every new manifest** (spec 004 FR-9). Any failed step after
  Prepare marks the row `error` (Abort), but an execution that's stopped by hand or times out
  (12 h) leaves it `in_progress`. Check no load is running for it, set the row's `status` to
  `error` in `app-{env}-neptune-pipeline-loads`, and re-upload the manifest.
  **First ask Neptune about the row's `load_id`** (invoke the loader with
  `{"action":"check","load_id":…}`): the load keeps running after its execution gives up. Prod
  `nf/2026-09-28` sat `in_progress` from 2026-09-28 (the old CheckLoad timed out after 40 min,
  before Abort existed) although its load finished at 58 min; on 2026-12-10 the row was set
  `complete` from that status instead of dropping and reloading 27M triples.
- **A load's `totalRecords` can undercount after internal retries.** That `nf/2026-09-28` load
  reported 26.6M records (`retryNumber` 9) but its graph holds 27.4M triples, in line with its S3
  size against `09-24`'s. Compare graph counts (`bastion.sh graphs`), not `totalRecords`.
- **`SELECT DISTINCT ?g WHERE { GRAPH ?g { ?s ?p ?o } }` reads every triple** to deduplicate: on
  dev it pinned FreeableMemory at 0 for ~5 minutes (2026-12-10), failing other queries and filling
  the job DLQ. Without `DISTINCT`, `LIMIT` stops early; for an inventory use `bastion.sh graphs`.
- **`default-graph-uri` / `named-graph-uri` work on Neptune but must be sent together** (spec 004
  research Q4). Only `default-graph-uri` → `GRAPH ?g` patterns match nothing; only
  `named-graph-uri` → plain patterns match nothing. Repeated values merge. They override `FROM`.
- **`SERVICE` can exhaust Neptune's memory.** A self-`SERVICE` to the cluster's own endpoint (not
  SigV4-signed, so it fails after ~43 s) pinned dev's FreeableMemory at 0 for ~7 minutes, during
  which every query fast-failed with `MemoryLimitExceededException`. `validate_query` rejects it.
- **`TimeLimitExceededException` arrives as HTTP 500**, with the reason only in the JSON body
  (`{"code":"TimeLimitExceededException", ...}`). Classify Neptune errors by `code`, not status
  (`sagebrain_core/failures.py`, #113); `sparql_query` logs it as `error_code`.
- **A few heavy queries exhaust prod's memory at 16 NCU, and it comes back minutes later.**
  2026-12-16: 4 concurrent heavy `/query` jobs (each run twice) held prod at its 16 NCU max for
  15 min, FreeableMemory hit 0 twice and two in-flight queries got 503 at the same instant; the
  engine didn't restart. Timed alone (2026-12-22), one heavy query pins 16 NCU and nearly empties
  memory, which Neptune frees only 4–5 min after the query ends. The `FreeableMemory` alarm fires
  below ~1 GiB. Prod's maximum was raised to 32 NCU on 2026-12-30 (decisions).
- **A slow query is usually Neptune's join order, not graph size.** A variant lookup for one
  individual via `FILTER(STRENDS(STR(?individual), …))` hit 120 s on prod, and binding the
  individual's IRI alone still did. Binding it **plus** `hint:Query hint:joinOrder "Ordered"`
  (`PREFIX hint: <http://aws.amazon.com/neptune/vocab/v01/QueryHints#>`), with that individual's
  1,580 observations as the first pattern, returned the same 6 rows in 1.2 s (2026-12-22). Bind
  specific IRIs rather than filtering on strings, put the most selective pattern first, and force
  the order when Neptune's plan is bad. A study summary (four `COUNT(DISTINCT …)` over 620,565
  variant observations) also hit 120 s and hasn't been rewritten.
- **`joinOrder "Ordered"` follows the order you wrote, including a bad one.** Two Sage Brain portal
  queries timed out at 120 s until pinned (2026-12-30): shared assays → 11 s, drug screening → 2 s.
  Its RNA-seq query timed out *because* it was pinned: `?f a nf:File ; nf:parentStudy ?study` pairs
  every dataset with all ~572k NF files, and `?f nf:parentStudy ?study ; … ; a nf:File` took 11 s.
  Start each block from a variable that is already bound, and put `a <Class>` last. Time candidates
  one at a time: a query that times out leaves prod short of memory for about 6 minutes.
- **Never `DROP DEFAULT` / `CLEAR DEFAULT`** to remove "default graph" data. In Neptune the default
  graph is the union of every graph. Name `<http://aws.amazon.com/neptune/vocab/v01/DefaultNamedGraph>`
  explicitly.
- **Plain `curl` → `AccessDeniedException`**: IAM auth is on. Use `curl --aws-sigv4
  'aws:amz:us-east-1:neptune-db'` plus `x-amz-security-token` (curl ≥ 7.75, present on AL2023).
- **Counting a whole named-graph inventory takes ~50s** on prod (68.5M triples, 2026-12-22). Fine for a one-off,
  but it would time out a synchronous API Gateway call.

## Tooling
- **An env file's top-level key replaces base.yaml's whole block.** `load_context_config` merges
  shallowly (`{**base, **env}`), so `API_EDGE: {enabled: true}` in `dev.yaml` drops every other
  `API_EDGE` key from `base.yaml`. Put shared settings under their own top-level key
  (`API_EDGE_ALARMS`), or repeat them in the env file.
- **A `cw.Alarm` without `add_alarm_action` notifies nobody.** The job DLQ and pipeline alarms
  had none until 2026-10-16; prod's query DLQ alarm had sat in `ALARM` since 2026-09-16 unseen.
  Actions fire only on a transition into `ALARM`, so wiring one to an alarm already in `ALARM`
  sends nothing until it clears and fires again. That also makes an alarm one email per
  incident: failures while it's in `ALARM` stay silent. For one email per failure, use an
  EventBridge rule on the event (the pipeline's `PipelineFailureEmailRule`).
- **An SNS topic-policy grant to `events.amazonaws.com` has no source condition**, so any
  account's rule could publish, and the new policy replaces SNS's default one. Use
  `targets.SnsTopic(..., authorize_using_role=True)` instead.
- **A CDK metric with a `label` makes an alarm use the `Metrics` (math) form**, with no top-level
  `MetricName`. Label the dashboard copy (`metric.with_(label=…)`), not the alarm's metric.
- **An API Gateway REST throttle is not a strict token bucket.** 300 concurrent `POST /query` (273
  of them in one second) all got through a 50 / 100 stage on both the old and the unified API;
  600 got 60, then 179, 429s (dev, 2026-10-13). A burst probe can show the throttle engages, not
  where.
- **API Gateway's `5XXError` includes the authorizer's 503** (D-13), which it returns for the ~30 min
  every Sunday that Synapse is down for maintenance. Alarm on server errors from an access-log
  metric filter that excludes 503 (`src/api_edge_monitoring.py`). Check a filter pattern with
  `aws logs test-metric-filter` before relying on it.
- **CDK Docker bundling mounts the raw source directory**, so `exclude=` doesn't filter what the
  bundling command sees. Clean up inside the command (see `src/core_layer.py`).
- **Stack tests still run Docker bundling.** Their `@aws-cdk/core:bundlingStacks` context key isn't
  the one CDK reads (`aws:cdk:bundling-stacks`), so `pytest tests/` needs Docker and network
  (pip, and npm for the docs Lambda's Swagger UI).
- **A bundling `volumes` mount isn't part of the asset hash.** The docs Lambda mounts
  `api/openapi.yaml` from outside its asset dir, so it sets a custom hash over both
  (`src/api_edge_stack.py`); without it a contract-only change wouldn't redeploy the docs.
- **PyPI `swagger-ui-bundle` ships Swagger UI 4**, which can't render OpenAPI 3.1. The docs Lambda
  fetches `swagger-ui-dist` 5 from npm at bundle time instead.
- **`pre-commit run --all-files` only checks tracked files.** `git add` new files first.
- **Copilot coding agent fails to start on issues** with "insufficient GitHub AI Credits". It's a
  billing problem, not a bug in the issue.
