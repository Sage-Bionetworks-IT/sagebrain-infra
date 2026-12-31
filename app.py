import os

import aws_cdk as cdk

from src.api_edge_stack import ApiEdgeStack
from src.neptune_agent_stack import NeptuneAgentStack
from src.network_stack import NetworkStack
from src.neptune_api_stack import NeptuneApiStack
from src.neptune_pipeline_stack import NeptunePipelineStack
from src.neptune_stack import NeptuneStack
from src.neptune_viz_stack import NeptuneVizStack
from src.monitoring_stack import MonitoringStack
from src.utils import load_context_config

cdk_app = cdk.App()
env_name = cdk_app.node.try_get_context("env") or "dev"
config = load_context_config(env_name=env_name)
STACK_NAME_PREFIX = f"app-{env_name}"
TAGS = config["TAGS"]

# Resolved from active credentials (OIDC in CI, AWS profile locally)
env = cdk.Environment(
    account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
    region=os.environ.get("CDK_DEFAULT_REGION", "us-east-1"),
)

# recursively apply tags to all stack resources
if TAGS:
    for key, value in TAGS.items():
        cdk.Tags.of(cdk_app).add(key, value)

network_stack = NetworkStack(
    scope=cdk_app,
    construct_id=f"{STACK_NAME_PREFIX}-network",
    vpc_cidr=config["VPC_CIDR"],
    env=env,
)

neptune_stack = NeptuneStack(
    scope=cdk_app,
    construct_id=f"{STACK_NAME_PREFIX}-neptune",
    vpc=network_stack.vpc,
    neptune_config=config["NEPTUNE"],
    data_store_tags=config.get("DATA_STORE_TAGS"),
    env=env,
)
neptune_stack.add_dependency(network_stack)

# The pipeline's tracking table; its `_live` partition is the registry of each portal's latest
# published snapshot, which the query service scopes every query to (spec 004). The name is
# deterministic so the readers' grants need no cross-stack export.
PIPELINE_STACK_NAME = f"{STACK_NAME_PREFIX}-neptune-pipeline"
LIVE_REGISTRY_TABLE_NAME = f"{PIPELINE_STACK_NAME}-loads"
GRAPH_SCOPING = config["NEPTUNE_API"].get("graph_scoping", False)

# Graph Explorer visualization UI (skipped in envs where enabled=false)
if config.get("NEPTUNE_VIZ", {}).get("enabled", False):
    NeptuneVizStack(
        scope=cdk_app,
        construct_id=f"{STACK_NAME_PREFIX}-neptune-viz",
        vpc=network_stack.vpc,
        neptune_security_group=neptune_stack.neptune_security_group,
        neptune_cluster_resource_id=neptune_stack.neptune_cluster.attr_cluster_resource_id,
        # Reader endpoint: viz is read-only, so route to read replicas and keep
        # load off the writer/cluster endpoint.
        neptune_endpoint=neptune_stack.neptune_cluster.attr_read_endpoint,
        viz_config=config["NEPTUNE_VIZ"],
        env=env,
    )

# Query job backend (table, queue, worker) behind the unified API's /query routes
neptune_api_stack = NeptuneApiStack(
    scope=cdk_app,
    construct_id=f"{STACK_NAME_PREFIX}-neptune-api",
    vpc=network_stack.vpc,
    neptune_read_endpoint=neptune_stack.neptune_cluster.attr_read_endpoint,
    neptune_cluster_resource_id=neptune_stack.neptune_cluster.attr_cluster_resource_id,
    neptune_security_group=neptune_stack.neptune_security_group,
    query_worker_concurrency=config["NEPTUNE_API"]["query_worker_concurrency"],
    live_registry_table_name=LIVE_REGISTRY_TABLE_NAME,
    graph_scoping=GRAPH_SCOPING,
    env=env,
)
# Note: No explicit dependency needed as the direct references create implicit dependencies

# Bedrock Strands AI agent: job backend behind the unified API's /ask routes
neptune_agent_stack = NeptuneAgentStack(
    scope=cdk_app,
    construct_id=f"{STACK_NAME_PREFIX}-neptune-agent",
    vpc=network_stack.vpc,
    neptune_read_endpoint=neptune_stack.neptune_cluster.attr_read_endpoint,
    neptune_cluster_resource_id=neptune_stack.neptune_cluster.attr_cluster_resource_id,
    neptune_security_group=neptune_stack.neptune_security_group,
    bedrock_model_id=config["AGENT"]["bedrock_model_id"],
    live_registry_table_name=LIVE_REGISTRY_TABLE_NAME,
    graph_scoping=GRAPH_SCOPING,
    env=env,
)

# Unified API (spec 001): the one REST API in front of the job tables and queues.
# Its alarm topic (email to ALARM_EMAIL) is the env's one; the stacks below notify it too.
alarm_topic = None
if config.get("API_EDGE", {}).get("enabled", False):
    api_edge_stack = ApiEdgeStack(
        scope=cdk_app,
        construct_id=f"{STACK_NAME_PREFIX}-api",
        query_job_table=neptune_api_stack.job_table,
        query_job_queue=neptune_api_stack.job_queue,
        ask_job_table=neptune_agent_stack.job_table,
        ask_job_queue=neptune_agent_stack.job_queue,
        synapse_team_id=config["AUTH"]["synapse_team_id"],
        # The base URL ends in /{env}
        stage_name=env_name,
        alarm_thresholds=config["API_EDGE_ALARMS"],
        alarm_email=config["ALARM_EMAIL"],
        env=env,
    )
    alarm_topic = api_edge_stack.alarm_topic

# Append-only ingestion pipeline: S3 manifest.ttl → EventBridge → Step Functions
# → Neptune bulk loader (one named graph per snapshot).
if config.get("NEPTUNE_PIPELINE", {}).get("enabled", True):
    NeptunePipelineStack(
        scope=cdk_app,
        construct_id=PIPELINE_STACK_NAME,
        vpc=network_stack.vpc,
        data_bucket=neptune_stack.data_bucket,
        neptune_security_group=neptune_stack.neptune_security_group,
        # Bulk loads must target the writer/cluster endpoint, not the reader.
        neptune_cluster_endpoint=neptune_stack.neptune_cluster.attr_endpoint,
        neptune_cluster_resource_id=neptune_stack.neptune_cluster.attr_cluster_resource_id,
        neptune_load_role_arn=neptune_stack.neptune_load_role.role_arn,
        pipeline_config=config.get("NEPTUNE_PIPELINE", {}),
        alarm_topic=alarm_topic,
        env=env,
    )

monitoring_stack = MonitoringStack(
    scope=cdk_app,
    construct_id=f"{STACK_NAME_PREFIX}-monitoring",
    query_worker_fn=neptune_api_stack.query_fn,
    query_job_queue=neptune_api_stack.job_queue,
    query_dlq=neptune_api_stack.dlq,
    query_job_table=neptune_api_stack.job_table,
    agent_worker_fn=neptune_agent_stack.agent_fn,
    agent_job_queue=neptune_agent_stack.job_queue,
    agent_dlq=neptune_agent_stack.dlq,
    agent_job_table=neptune_agent_stack.job_table,
    neptune_cluster_id=neptune_stack.neptune_cluster.ref,
    alarm_topic=alarm_topic,
    alarm_thresholds=config["MONITORING_ALARMS"],
    env=env,
)

cdk_app.synth()
