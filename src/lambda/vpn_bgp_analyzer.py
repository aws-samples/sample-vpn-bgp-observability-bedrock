# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
AWS Site-to-Site VPN BGP/IKE Log Analyzer with Amazon Bedrock.

This Lambda function operates in two modes:
  1. Collector mode (triggered by CloudWatch Logs subscription filter):
     Sends a deduplicated message to SQS FIFO to batch events.
  2. Analyzer mode (triggered by SQS FIFO):
     Queries CloudWatch Logs for recent BGP/IKE events, sends them to
     Amazon Bedrock for AI analysis, and publishes results via SNS.
"""

import json
import os
import time
import boto3
from datetime import datetime

logs_client = boto3.client("logs")
bedrock = boto3.client("bedrock-runtime")
sns = boto3.client("sns")
sqs = boto3.client("sqs")

# Configuration via environment variables
SNS_TOPIC_ARN = os.environ.get("SNS_TOPIC_ARN", "")
MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "us.anthropic.claude-haiku-4-5-20251001-v1:0")
LOG_GROUP = os.environ.get("LOG_GROUP", "")
LOOKBACK_MINUTES = int(os.environ.get("LOOKBACK_MINUTES", "7"))
SQS_QUEUE_URL = os.environ.get("SQS_QUEUE_URL", "")
DEDUP_WINDOW_SECONDS = int(os.environ.get("DEDUP_WINDOW_SECONDS", "300"))

PROMPT_TEMPLATE = """You are an AWS networking expert analyzing Site-to-Site VPN logs \
from CloudWatch.

The following BGP and IKE log events were collected from VPN connection {vpn_id} over \
the last {minutes} minutes across all tunnels.

BGP Events ({bgp_count}):
{bgp_events}

IKE Events ({ike_count}):
{ike_events}

Provide a consolidated analysis in this exact format:

## INCIDENT SUMMARY
One paragraph describing what happened across all tunnels, correlating BGP and IKE events.

## SEVERITY
CRITICAL / WARNING / INFO — with one-line justification.

## TIMELINE
Chronological bullet list of key events with timestamps.

## POSSIBLE CAUSES
List 3-4 most likely reasons, referencing specific log messages where applicable.

## RELEVANT AWS DOCUMENTATION
List 3-5 specific AWS documentation links relevant to this issue.

Correlate events across both tunnels and both BGP/IKE logs. Be specific — reference \
timestamps, IPs, AS numbers, and BGP state transitions from the logs."""


def summarize_bgp_event(event):
    """Format a BGP log event into a human-readable one-liner."""
    ts = event.get("timestamp", "")
    rid = event.get("resource_id", "")
    tunnel_ip = rid.split("_")[1] if "_" in rid else "unknown"
    evt_type = event.get("type", "")
    status = event.get("status", "")
    msg = event.get("message", {})

    if evt_type == "BGPStatus":
        details = msg.get("details", "")
        details = details.replace("AWS-side peer ", "").replace(
            "BGP session state has changed from ", ""
        )
        return f"[{ts}] [{tunnel_ip}] BGP {status}: {details}"
    elif evt_type == "RouteStatus":
        prefix_val = msg.get("prefix", "")
        route_details = msg.get("details", "")
        if route_details:
            return f"[{ts}] [{tunnel_ip}] Route {status}: {prefix_val} - {route_details}"
        return (
            f"[{ts}] [{tunnel_ip}] Route {status}: {prefix_val} "
            f"AS:{msg.get('asPath', '')} MED:{msg.get('med', '')}"
        )
    return f"[{ts}] [{tunnel_ip}] {evt_type} {status}"


def summarize_ike_event(event):
    """Format an IKE log event into a human-readable one-liner."""
    ts = event.get("timestamp", "")
    details = event.get("details", "").replace("AWS tunnel ", "")
    p1 = event.get("ike_phase1_state", "")
    p2 = event.get("ike_phase2_state", "")
    return f"[{ts}] IKE(p1:{p1},p2:{p2}): {details}"


def _query_bgp_events(streams, start_ms, end_ms):
    """Query CloudWatch Logs for BGP status and route denial events."""
    bgp_events = []
    for stream in [s for s in streams if "BGP" in s]:
        try:
            resp = logs_client.get_log_events(
                logGroupName=LOG_GROUP,
                logStreamName=stream,
                startTime=start_ms,
                endTime=end_ms,
                startFromHead=True,
                limit=50,
            )
            for ev in resp.get("events", []):
                try:
                    parsed = json.loads(ev["message"])
                    if parsed.get("type") == "BGPStatus" or "DENIED" in str(
                        parsed.get("message", {}).get("details", "")
                    ):
                        bgp_events.append(parsed)
                except json.JSONDecodeError:
                    pass
        except Exception as e:
            print(f"Error reading {stream}: {e}")
    return bgp_events


def _query_ike_events(streams, start_ms, end_ms):
    """Query CloudWatch Logs for IKE failure events (phase down, errors)."""
    ike_events = []
    for stream in [s for s in streams if "IKE" in s]:
        try:
            resp = logs_client.get_log_events(
                logGroupName=LOG_GROUP,
                logStreamName=stream,
                startTime=start_ms,
                endTime=end_ms,
                startFromHead=True,
                limit=200,
            )
            for ev in resp.get("events", []):
                try:
                    parsed = json.loads(ev["message"])
                    p1 = parsed.get("ike_phase1_state", "")
                    p2 = parsed.get("ike_phase2_state", "")
                    details = parsed.get("details", "")
                    # Only keep events where IKE phase is DOWN or contains errors
                    if p1 == "down" or p2 == "down":
                        ike_events.append(parsed)
                    elif any(
                        kw in details for kw in ("No Proposal", "error", "DELETE")
                    ):
                        ike_events.append(parsed)
                except json.JSONDecodeError:
                    pass
        except Exception as e:
            print(f"Error reading {stream}: {e}")
    return ike_events


def _invoke_bedrock(prompt):
    """Call Amazon Bedrock with retry and exponential backoff."""
    for attempt in range(3):
        try:
            response = bedrock.invoke_model(
                modelId=MODEL_ID,
                contentType="application/json",
                accept="application/json",
                body=json.dumps(
                    {
                        "anthropic_version": "bedrock-2023-05-31",
                        "max_tokens": 2048,
                        "messages": [{"role": "user", "content": prompt}],
                    }
                ),
            )
            result = json.loads(response["body"].read())
            return result["content"][0]["text"]
        except Exception as e:
            print(f"Bedrock attempt {attempt + 1} failed: {e}")
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
    return "Bedrock analysis failed after 3 attempts."


def collect_and_analyze():
    """Query CloudWatch Logs for recent VPN events, analyze with Bedrock, publish via SNS."""
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - (LOOKBACK_MINUTES * 60 * 1000)

    try:
        streams_resp = logs_client.describe_log_streams(
            logGroupName=LOG_GROUP,
            orderBy="LastEventTime",
            descending=True,
            limit=10,
        )
        all_streams = [
            s["logStreamName"]
            for s in streams_resp.get("logStreams", [])
            if not s["logStreamName"].startswith("log_stream_created")
        ]
    except Exception as e:
        print(f"Error listing streams: {e}")
        return

    bgp_events = _query_bgp_events(all_streams, start_ms, now_ms)
    ike_events = _query_ike_events(all_streams, start_ms, now_ms)

    total = len(bgp_events) + len(ike_events)
    print(f"Collected {len(bgp_events)} BGP + {len(ike_events)} IKE events")

    if total == 0:
        print("No interesting events. Skipping.")
        return

    bgp_events.sort(key=lambda x: x.get("event_timestamp", 0))
    ike_events.sort(key=lambda x: x.get("event_timestamp", 0))

    # Extract VPN connection ID from resource_id field
    vpn_id = "unknown"
    for e in bgp_events:
        rid = e.get("resource_id", "")
        if "vpn-" in rid:
            vpn_id = rid.split("_")[0]
            break

    bgp_text = json.dumps(bgp_events, indent=2) if bgp_events else "No BGP events"
    ike_text = json.dumps(ike_events, indent=2) if ike_events else "No IKE events"

    prompt = PROMPT_TEMPLATE.format(
        vpn_id=vpn_id,
        minutes=LOOKBACK_MINUTES,
        bgp_count=len(bgp_events),
        bgp_events=bgp_text[:8000],
        ike_count=len(ike_events),
        ike_events=ike_text[:4000],
    )

    analysis = _invoke_bedrock(prompt)

    # Build human-readable summaries
    bgp_summary = "\n".join(summarize_bgp_event(e) for e in bgp_events)
    ike_summary = "\n".join(summarize_ike_event(e) for e in ike_events)

    timestamp = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    subject = f"VPN Alert: {vpn_id} ({len(bgp_events)} BGP + {len(ike_events)} IKE events)"

    message = (
        f"AWS Site-to-Site VPN - Consolidated BGP/IKE Analysis\n"
        f"{'=' * 60}\n"
        f"Time: {timestamp}\n"
        f"VPN: {vpn_id}\n"
        f"Window: Last {LOOKBACK_MINUTES} minutes\n"
        f"Events: {len(bgp_events)} BGP + {len(ike_events)} IKE = {total} total\n\n"
        f"AI Analysis (Amazon Bedrock):\n"
        f"{'-' * 60}\n"
        f"{analysis}\n\n"
        f"Key BGP Events ({len(bgp_events)}):\n"
        f"{'-' * 60}\n"
        f"{bgp_summary}\n\n"
        f"Key IKE Events ({len(ike_events)}):\n"
        f"{'-' * 60}\n"
        f"{ike_summary}\n"
    )

    if SNS_TOPIC_ARN:
        try:
            sns.publish(
                TopicArn=SNS_TOPIC_ARN,
                Subject=subject[:100],
                Message=message[:262144],
            )
            print(f"Published to SNS: {subject}")
        except Exception as e:
            print(f"SNS publish failed: {e}")
            raise  # Re-raise to prevent SQS message deletion on failure


def lambda_handler(event, context):
    """
    Entry point. Routes to collector or analyzer mode based on event source.

    - SQS trigger → analyzer mode (query logs, call Bedrock, publish SNS)
    - CloudWatch Logs trigger → collector mode (send dedup message to SQS FIFO)
    - Direct invoke → analyzer mode
    """
    # Mode 1: SQS trigger (delayed analysis)
    if "Records" in event and event["Records"][0].get("eventSource") == "aws:sqs":
        print(f"SQS trigger: {len(event['Records'])} messages. Waiting 30s for log ingestion...")
        time.sleep(30)  # Wait for CloudWatch to ingest all BGP + IKE events from the incident
        print("Running analysis.")
        collect_and_analyze()
        return {"statusCode": 200, "body": "Analyzed"}

    # Mode 2: CloudWatch Logs subscription filter trigger (collector)
    if "awslogs" in event:
        print("CW Logs trigger. Sending FIFO SQS message.")
        if SQS_QUEUE_URL:
            try:
                dedup_id = f"vpn-alert-{int(time.time()) // DEDUP_WINDOW_SECONDS}"
                sqs.send_message(
                    QueueUrl=SQS_QUEUE_URL,
                    MessageBody=json.dumps(
                        {"trigger": "cwlogs", "time": int(time.time())}
                    ),
                    MessageGroupId="vpn-bgp-alerts",
                    MessageDeduplicationId=dedup_id,
                )
                print(f"Queued FIFO message (dedup: {dedup_id})")
            except Exception as e:
                print(f"SQS send failed: {e}. Running analysis directly.")
                collect_and_analyze()
        else:
            print("No SQS_QUEUE_URL configured. Running analysis directly.")
            collect_and_analyze()
        return {"statusCode": 200, "body": "Queued"}

    # Mode 3: Manual or EventBridge invoke
    print("Direct invoke. Running analysis.")
    collect_and_analyze()
    return {"statusCode": 200, "body": "Analyzed"}
