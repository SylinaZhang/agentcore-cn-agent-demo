"""One-time AgentCore Observability setup in cn-northwest-1.

1. CloudWatch Transaction Search: logs resource policy for X-Ray + trace segments -> CloudWatch Logs.
2. Gateway log + trace delivery (vended logs) so tool calls show up in the trace.
Runtime spans come from ADOT (aws-opentelemetry-distro + opentelemetry-instrument in the images).
"""
from __future__ import annotations

import json
import sys

import boto3

REGION = "cn-northwest-1"
PARTITION = "aws-cn"


def transaction_search_policy(account: str) -> dict:
    return {
        "Version": "2012-10-17",
        "Statement": [{
            "Sid": "TransactionSearchXRayAccess",
            "Effect": "Allow",
            "Principal": {"Service": "xray.amazonaws.com"},
            "Action": "logs:PutLogEvents",
            "Resource": [
                f"arn:{PARTITION}:logs:{REGION}:{account}:log-group:aws/spans:*",
                f"arn:{PARTITION}:logs:{REGION}:{account}:log-group:/aws/application-signals/data:*",
                f"arn:{PARTITION}:logs:{REGION}:{account}:log-group:/aws/bedrock-agentcore/runtimes/*:*",
            ],
            "Condition": {
                "ArnLike": {"aws:SourceArn": f"arn:{PARTITION}:xray:{REGION}:{account}:*"},
                "StringEquals": {"aws:SourceAccount": account},
            },
        }],
    }


def enable_transaction_search(logs, xray, account: str) -> None:
    logs.put_resource_policy(policyName="AgentCoreTransactionSearch",
                             policyDocument=json.dumps(transaction_search_policy(account)))
    dest = xray.get_trace_segment_destination()
    if dest.get("Destination") != "CloudWatchLogs":
        xray.update_trace_segment_destination(Destination="CloudWatchLogs")
    # 100% sampling for the demo so every attack/run can be replayed.
    xray.update_indexing_rule(Name="Default", Rule={"Probabilistic": {"DesiredSamplingPercentage": 100}})


def enable_gateway_delivery(logs, gateway_arn: str, gateway_id: str, account: str) -> None:
    group = f"/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/{gateway_id}"
    try:
        logs.create_log_group(logGroupName=group)
    except logs.exceptions.ResourceAlreadyExistsException:
        pass
    logs.put_retention_policy(logGroupName=group, retentionInDays=30)
    src_logs = logs.put_delivery_source(name=f"{gateway_id}-logs", logType="APPLICATION_LOGS", resourceArn=gateway_arn)
    src_traces = logs.put_delivery_source(name=f"{gateway_id}-traces", logType="TRACES", resourceArn=gateway_arn)
    dst_logs = logs.put_delivery_destination(
        name=f"{gateway_id}-logs-dst", deliveryDestinationType="CWL",
        deliveryDestinationConfiguration={"destinationResourceArn": f"arn:{PARTITION}:logs:{REGION}:{account}:log-group:{group}"})
    dst_traces = logs.put_delivery_destination(name=f"{gateway_id}-traces-dst", deliveryDestinationType="XRAY")
    for src, dst in ((src_logs, dst_logs), (src_traces, dst_traces)):
        try:
            logs.create_delivery(deliverySourceName=src["deliverySource"]["name"],
                                 deliveryDestinationArn=dst["deliveryDestination"]["arn"])
        except logs.exceptions.ConflictException:
            pass


def main(argv: list[str]) -> None:
    account = boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]
    logs = boto3.client("logs", region_name=REGION)
    enable_transaction_search(logs, boto3.client("xray", region_name=REGION), account)
    if len(argv) >= 2:
        enable_gateway_delivery(logs, argv[0], argv[1], account)
    print("observability enabled")


if __name__ == "__main__":
    main(sys.argv[1:])
