# Architecture Deep Dive

## Problem Statement

Network operations teams troubleshooting AWS Site-to-Site VPN connectivity issues spend hours manually analyzing BGP session logs, route updates, and AS path changes. With BGP logging for Site-to-Site VPN, teams can now stream BGP events to CloudWatch Logs — but the volume and complexity of these logs still requires expert interpretation.

## Solution Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                    CloudWatch Logs                               │
│  ┌──────────────────┐  ┌──────────────────┐                    │
│  │ vpn-xxx-T1-BGP   │  │ vpn-xxx-T1-IKE   │                    │
│  │ vpn-xxx-T2-BGP   │  │ vpn-xxx-T2-IKE   │                    │
│  └────────┬─────────┘  └────────┬─────────┘                    │
│           │  Subscription Filter │                               │
│           │  (BGP anomalies +    │                               │
│           │   IKE failures)      │                               │
└───────────┼──────────────────────┼──────────────────────────────┘
            │                      │
            ▼                      ▼
┌─────────────────────────────────────────────────────────────────┐
│  Collector Lambda  (handler: cloudwatch_handler)                 │
│  - Invoked by the subscription filter                            │
│  - Sends a small trigger token to SQS FIFO                       │
│  - Constant dedup ID: "vpn-bgp-incident"                        │
│  - Least-privilege role: sqs:SendMessage only                    │
└────────────────────────┬────────────────────────────────────────┘
                         │
                         ▼
┌─────────────────────────────────────────────────────────────────┐
│  SQS FIFO Queue                                                  │
│  - MessageGroupId: vpn-bgp-alerts                                │
│  - Constant dedup ID + 5-min FIFO interval = sliding window      │
│    that collapses an incident to 1 message (even across a        │
│    wall-clock boundary)                                          │
│  - 30s delivery delay lets CloudWatch finish ingesting events    │
│  - Holds a trigger token only, never log data                    │
│  - Result: 1 analysis per incident, not 1 per log entry          │
└────────────────────────┬────────────────────────────────────────┘
                         │
                         ▼
┌─────────────────────────────────────────────────────────────────┐
│  Analyzer Lambda  (handler: sqs_handler)                         │
│  1. Queries CW Logs itself (last 7 min, all 4 streams)          │
│  2. Filters: BGPStatus events + IKE down/error only             │
│  3. Builds VPN-specific prompt with event context                │
│  4. Calls Amazon Bedrock (Claude) with retry/backoff             │
│  5. Publishes ONE consolidated email via SNS                     │
│  - Least-privilege role: logs read, bedrock:InvokeModel,         │
│    sns:Publish, SQS consume                                      │
└────────────────────────┬────────────────────────────────────────┘
                         │
                         ▼
┌─────────────────────────────────────────────────────────────────┐
│  Amazon SNS → Email                                              │
│  - Incident summary, severity, timeline                          │
│  - Root cause analysis with specific log references              │
│  - Relevant AWS documentation links                              │
└─────────────────────────────────────────────────────────────────┘
```

## Why SQS FIFO for Deduplication?

A single VPN incident generates multiple log entries:

| Event | Log Entries Generated |
|---|---|
| Tunnel failover | ~20 (BGP state transitions + IKE renegotiation) |
| Prefix limit exceeded | ~10 (warnings + Cease + route withdrawals) |
| Hold timer expired | ~6 (BGP clearing + IKE DPD timeout) |

Without deduplication, each log entry triggers a separate Lambda invocation and email. The Collector sends a small trigger token to the FIFO queue using a **constant deduplication ID** (`vpn-bgp-incident`). Because the SQS FIFO deduplication interval is a fixed 5 minutes anchored at the first accepted message, a constant ID acts as a sliding window: all of an incident's triggers collapse into exactly one message, even when the incident straddles a wall-clock boundary.

> **Note:** An earlier version used a time-bucketed ID (`vpn-alert-{epoch // 300}`). Because those buckets align to fixed wall-clock boundaries (:00, :05, :10…), an incident whose events span a boundary was split across two buckets and produced two emails. A constant ID avoids that.

The queue carries only a trigger token, never log data — the Analyzer reads the events from CloudWatch Logs itself. The queue's 30-second delivery delay defers the Analyzer until CloudWatch has ingested the incident's correlated BGP and IKE events.

## Subscription Filter Pattern

The filter targets VPN-specific anomaly indicators:

```
?"Cease" ?"prefix limit" ?"\"status\":\"DOWN\"" ?"DENIED" ?"ike_phase1_state\":\"down" ?"ike_phase2_state\":\"down"
```

| Pattern | Detects |
|---|---|
| `Cease` | BGP Cease notifications (prefix limit, admin shutdown, connection rejected) |
| `prefix limit` | Approaching or exceeding the 100-prefix VPN limit |
| `"status":"DOWN"` | BGP session going down |
| `DENIED` | Route denied (AS path loop, policy rejection) |
| `ike_phase1_state":"down"` | IKE Phase 1 failure |
| `ike_phase2_state":"down"` | IKE Phase 2 failure |

## IKE Event Filtering

The Lambda function applies additional filtering on IKE events to reduce noise:

- **Kept**: `ike_phase1_state: down`, `ike_phase2_state: down`, `No Proposal`, errors
- **Skipped**: established, negotiating, rekeying, DPD keepalives

This ensures the AI analysis focuses on actionable events rather than routine IKE maintenance.

## Prompt Engineering

The Bedrock prompt is structured for VPN-specific analysis:

1. **Context**: VPN connection ID, time window, event counts
2. **Raw data**: Full JSON of BGP and IKE events (truncated to fit token limits)
3. **Output format**: INCIDENT SUMMARY → SEVERITY → TIMELINE → POSSIBLE CAUSES → AWS DOCS
4. **Instructions**: Correlate across tunnels, reference specific timestamps/IPs/ASNs

This structure ensures the AI produces actionable output rather than generic networking advice.
