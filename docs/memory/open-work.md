# Open work, by theme

Durable context only. Check current status with `gh issue view N`. Delete an entry in the PR that
resolves it.

## Ingestion pipeline
- **Retention of old snapshots** (#88): nothing deletes superseded graphs, so storage grows by
  ~200 B/triple per snapshot (spec 004 research Q8). A staging cluster (#52) is a separate thread.
- **Bulk loader mode**: `NEW` vs the inherited `AUTO` (#44). Move the loader to the boto3
  `neptunedata` client (#50). Note: `neptunedata` has **no SPARQL execute API**, only loader,
  openCypher and Gremlin.
- **Turtle file size vs serverless capacity** (#10): aim for 100 MB–1 GB per file.

## Query path / agent
- **Scoped query cost grows with portals listed** (spec 004 research Q6): two or more listed
  graphs add a de-duplicating merge (~1.5× summed execution time at 2 graphs, ~2× at 3). Signal:
  summed execution time of scoped queries vs portal count. Graph Explorer and the bastion are
  still unscoped (they see every snapshot).
- **Heavy queries vs one Neptune instance** (scaling path, 2026-12-22): at 120 s each, prod's
  `query_worker_concurrency` of 10 lets 10 heavy queries run at once on the single serverless
  instance, and 4 exhausted 16 NCU on 2026-12-16 (gotchas). Prod's maximum went from 16 to 32 NCU
  on 2026-12-30; a load test with real queries is still open. Signal: the `FreeableMemory` and
  oldest-queued-job alarms. Options: lower prod's concurrency (longer queue waits); raise
  `serverless_max_capacity` again; read replicas (`instance_count`: the first only takes reads off
  the writer, so doubling query capacity takes two, in promotion tier 2+ to scale separately, plus a
  higher `query_worker_concurrency`); per-user concurrency (#75); sweep superseded snapshots (#88:
  36.5M of prod's 68.5M triples).
- **Join-order guidance** for query authors and the agent's prompt (bind IRIs, `hint:joinOrder`;
  see gotchas) is open.
- Neptune audit/slow-query logs are exported but disabled.
- Agent hardening: sanitize `/ask` errors (#22, PR #53); avoid logging full questions (#21);
  CORS / abuse protections (#23); `get_schema` can be unbounded (#30).
- Normalize header keys in the query Lambda's logs (#20).
- **Status polling cost** (spec 001 plan, scaling path): each poll is billed per request; at a
  sustained ~1M requests/day a fixed-cost front door is cheaper. The request-volume alarm
  reopens spec 001 R-1. Related levers to evaluate then: API Gateway's authorizer cache (R-18).
- **Results over 350 KB fail** (spec 001 D-16) because results live in a DynamoDB item. The size is
  measured after removing Neptune's whitespace (the Sage Brain portal's RNA-seq query: 357 → 234 KB).
  Offloading them to S3 needs its own spec.
- **Custom domain for the unified API** (spec 001 R-16): needs a certificate and DNS from IT, and
  one more client URL change. Deferred until someone needs a stable vanity URL. Before it lands,
  escape `<` in the `/api` page's spec URL (`src/lambda_docs/docs.py`): a mapping changes what
  `requestContext.path` can contain (security review 2026-10-13).

## Spec 001 follow-ups
- **Retained leftovers** (T504): the old APIs' `Neptune{,Agent}ApiCloudWatchRole*` roles and
  access-log groups are `Retain`, so they outlive the stacks in each account. The prod account
  also still holds `app-dev-neptune-{api,agent}-*` roles and log groups from before dev moved to
  its own account. Delete by hand or leave.

## Infra hygiene
- Narrow Neptune SG egress to the S3 prefix list (#15). Make the endpoint configurable per env (#14).
- Extract the Synapse authorizer into a reusable construct (#32). Stop reading env at import time (#8).
- #4 and #13 refer to the removed SageMaker stack and are likely obsolete.
