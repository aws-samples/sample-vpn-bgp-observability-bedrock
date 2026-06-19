# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Local smoke test for the split Lambda entry points (cloudwatch_handler /
sqs_handler). Uses lightweight mocks so it runs without AWS credentials or
network access. Verifies:

  1. cloudwatch_handler enqueues exactly one FIFO message and does NOT
     query logs, call Bedrock, or publish SNS.
  2. sqs_handler runs the analysis path and does NOT sleep or send to SQS.
  3. Neither handler calls time.sleep at the handler level (the 30s wait
     was moved to the SQS queue delivery delay).
"""

import importlib
import os
import sys
import types

# --- Configure environment before importing the module ---
os.environ["SNS_TOPIC_ARN"] = "arn:aws:sns:us-east-1:111122223333:test-topic"
os.environ["SQS_QUEUE_URL"] = "https://sqs.us-east-1.amazonaws.com/111122223333/test.fifo"
os.environ["LOG_GROUP"] = "/aws/vpn/test"
os.environ["BEDROCK_MODEL_ID"] = "us.anthropic.claude-haiku-4-5-20251001-v1:0"

CALLS = {"sqs_send": 0, "sleep": 0, "describe_streams": 0, "bedrock": 0, "sns": 0}


class FakeSqs:
    def __init__(self):
        self.dedup_ids = []

    def send_message(self, **kwargs):
        CALLS["sqs_send"] += 1
        self.dedup_ids.append(kwargs["MessageDeduplicationId"])
        assert kwargs["QueueUrl"].endswith(".fifo")
        assert kwargs["MessageGroupId"] == "vpn-bgp-alerts"
        # Fix: a constant dedup ID gives SQS FIFO a sliding 5-min window so an
        # incident that straddles a wall-clock boundary still yields one alert.
        assert kwargs["MessageDeduplicationId"] == "vpn-bgp-incident"
        return {"MessageId": "fake-id"}


class FakeLogs:
    def describe_log_streams(self, **kwargs):
        CALLS["describe_streams"] += 1
        return {"logStreams": []}

    def get_log_events(self, **kwargs):
        return {"events": []}


class FakeBedrock:
    def invoke_model(self, **kwargs):
        CALLS["bedrock"] += 1
        body = types.SimpleNamespace(read=lambda: b'{"content":[{"text":"ok"}]}')
        return {"body": body}


class FakeSns:
    def publish(self, **kwargs):
        CALLS["sns"] += 1
        return {"MessageId": "fake-sns"}


# Import the Lambda module and swap in fakes for its module-level clients.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "lambda"))
mod = importlib.import_module("vpn_bgp_analyzer")
mod.sqs = FakeSqs()
mod.logs_client = FakeLogs()
mod.bedrock = FakeBedrock()
mod.sns = FakeSns()

# Fail loudly if any handler tries to sleep at invocation time.
_real_sleep = mod.time.sleep


def _tracking_sleep(seconds):
    CALLS["sleep"] += 1
    raise AssertionError(f"Handler called time.sleep({seconds}) - delay should be on the SQS queue")


mod.time.sleep = _tracking_sleep


def test_cloudwatch_handler_enqueues_only():
    CALLS.update({k: 0 for k in CALLS})
    event = {"awslogs": {"data": "base64blob"}}
    result = mod.cloudwatch_handler(event, None)
    assert result["statusCode"] == 200, result
    assert CALLS["sqs_send"] == 1, "collector must enqueue exactly one message"
    assert CALLS["describe_streams"] == 0, "collector must not query logs"
    assert CALLS["bedrock"] == 0, "collector must not call Bedrock"
    assert CALLS["sns"] == 0, "collector must not publish SNS"
    print("PASS: cloudwatch_handler enqueues one FIFO message, no analysis")


def test_sqs_handler_analyzes_without_sleep():
    CALLS.update({k: 0 for k in CALLS})
    event = {"Records": [{"eventSource": "aws:sqs", "body": "{}"}]}
    result = mod.sqs_handler(event, None)
    assert result["statusCode"] == 200, result
    assert CALLS["sqs_send"] == 0, "analyzer must not send to SQS"
    assert CALLS["describe_streams"] == 1, "analyzer must query log streams once"
    assert CALLS["sleep"] == 0, "analyzer must not sleep at the handler level"
    print("PASS: sqs_handler runs analysis with no handler-level sleep")


def test_collector_missing_queue_url_is_safe():
    CALLS.update({k: 0 for k in CALLS})
    saved = mod.SQS_QUEUE_URL
    mod.SQS_QUEUE_URL = ""
    try:
        result = mod.cloudwatch_handler({"awslogs": {}}, None)
        assert result["statusCode"] == 500, result
        assert CALLS["sqs_send"] == 0
        print("PASS: collector returns 500 when SQS_QUEUE_URL missing (no crash)")
    finally:
        mod.SQS_QUEUE_URL = saved


def test_collector_dedup_id_is_constant_across_invocations():
    CALLS.update({k: 0 for k in CALLS})
    mod.sqs.dedup_ids = []
    mod.cloudwatch_handler({"awslogs": {"data": "a"}}, None)
    mod.cloudwatch_handler({"awslogs": {"data": "b"}}, None)
    ids = mod.sqs.dedup_ids
    assert len(ids) == 2 and ids[0] == ids[1] == "vpn-bgp-incident", ids
    print("PASS: collector uses a constant dedup ID across invocations (no boundary split)")


if __name__ == "__main__":
    test_cloudwatch_handler_enqueues_only()
    test_sqs_handler_analyzes_without_sleep()
    test_collector_missing_queue_url_is_safe()
    test_collector_dedup_id_is_constant_across_invocations()
    print("\nALL HANDLER SPLIT TESTS PASSED")
