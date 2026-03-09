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
│  Lambda (Collector Mode)                                         │
│  - Receives subscription filter event                            │
│  - Sends FIFO message with 5-min dedup ID                       │
│  - Dedup ID = vpn-alert-{epoch // 300}                          │
└────────────────────────┬────────────────────────────────────────┘
                         │
                         ▼
┌─────────────────────────────────────────────────────────────────┐
│  SQS FIFO Queue                                                  │
│  - MessageGroupId: vpn-bgp-alerts                                │
│  - 5-min dedup window collapses all events to 1 message          │
│  - Result: 1 analysis per incident, not 1 per log entry          │
└────────────────────────┬────────────────────────────────────────┘
                         │
                         ▼
┌─────────────────────────────────────────────────────────────────┐
│  Lambda (Analyzer Mode)                                          │
│  1. Queries CW Logs (last 7 min, all 4 streams)                 │
│  2. Filters: BGPStatus events + IKE down/error only             │
│  3. Builds VPN-specific prompt with event context                │
│  4. Calls Amazon Bedrock (Claude) with retry/backoff             │
│  5. Publishes ONE consolidated email via SNS                     │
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

Without deduplication, each log entry triggers a separate Lambda invocation and email. The FIFO queue uses a time-windowed deduplication ID (`vpn-alert-{epoch // 300}`) so all events within the same 5-minute window produce exactly one analysis.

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
