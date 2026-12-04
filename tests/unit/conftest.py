import boto3
import pytest
from moto import mock_aws

from agents.common.push import ConnectionRegistry
from agents.common.task_store import TaskStore

REGION = "cn-northwest-1"


def create_tasks_table(ddb):
    ddb.create_table(
        TableName="agent_tasks", KeySchema=[{"AttributeName": "task_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "task_id", "AttributeType": "S"},
                              {"AttributeName": "session_id", "AttributeType": "S"},
                              {"AttributeName": "created_ms", "AttributeType": "N"}],
        GlobalSecondaryIndexes=[{"IndexName": "session_id-created_ms-index",
                                 "KeySchema": [{"AttributeName": "session_id", "KeyType": "HASH"},
                                               {"AttributeName": "created_ms", "KeyType": "RANGE"}],
                                 "Projection": {"ProjectionType": "ALL"}}],
        BillingMode="PAY_PER_REQUEST")


@pytest.fixture
def aws():
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name=REGION)
        create_tasks_table(ddb)
        ddb.create_table(
            TableName="ws_connections",
            KeySchema=[{"AttributeName": "connection_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "connection_id", "AttributeType": "S"},
                                  {"AttributeName": "session_id", "AttributeType": "S"}],
            GlobalSecondaryIndexes=[{"IndexName": "session_id-index",
                                     "KeySchema": [{"AttributeName": "session_id", "KeyType": "HASH"}],
                                     "Projection": {"ProjectionType": "ALL"}}],
            BillingMode="PAY_PER_REQUEST")
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket="test-artifacts", CreateBucketConfiguration={"LocationConstraint": REGION})
        sns = boto3.client("sns", region_name=REGION)
        topic = sns.create_topic(Name="task-events")["TopicArn"]
        sqs = boto3.client("sqs", region_name=REGION)
        q = sqs.create_queue(QueueName="events-probe")["QueueUrl"]
        qarn = sqs.get_queue_attributes(QueueUrl=q, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        sns.subscribe(TopicArn=topic, Protocol="sqs", Endpoint=qarn,
                      Attributes={"RawMessageDelivery": "true"})
        yield {
            "ddb": ddb, "s3": s3, "sns": sns, "sqs": sqs, "topic": topic, "queue": q,
            "store": TaskStore("agent_tasks", resource=ddb),
            "registry": ConnectionRegistry("ws_connections", resource=ddb),
        }


def drain_events(aws):
    import json
    out = []
    while True:
        msgs = aws["sqs"].receive_message(QueueUrl=aws["queue"], MaxNumberOfMessages=10).get("Messages", [])
        if not msgs:
            return out
        for m in msgs:
            out.append(json.loads(m["Body"]))
            aws["sqs"].delete_message(QueueUrl=aws["queue"], ReceiptHandle=m["ReceiptHandle"])
