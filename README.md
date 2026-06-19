# Building Intelligent VPN Observability: Decoding AWS Site-to-Site VPN Logs with Amazon Bedrock

> **Note:** This is sample code intended as a reference implementation. You can use it as a foundation for your own solution, but it is not production-ready out of the box. Before deploying, work with your security and compliance teams to apply appropriate hardening for your environment. Deploying this sample incurs AWS charges — see [Cost Considerations](#cost-considerations) and the [AWS Pricing page](https://aws.amazon.com/pricing/) for details. No warranty is implied.

This sample demonstrates how to build an AI-powered observability pipeline for AWS Site-to-Site VPN connections. It uses the BGP and IKE logging feature to stream VPN events to Amazon CloudWatch Logs, then automatically analyzes anomalies using Amazon Bedrock to generate actionable remediation recommendations.

## Architecture

```
CloudWatch Logs (VPN BGP + IKE logs)
  │
  ├─ Subscription Filter (BGP anomalies, IKE failures)
  │
  ▼
Collector Lambda (cloudwatch_handler)
  │
  ├─ Sends a small trigger token to SQS FIFO (constant dedup ID)
  │
  ▼
SQS FIFO Queue  (dedup + 30s delivery delay; holds a trigger token, not log data)
  │
  ▼
Analyzer Lambda (sqs_handler)
  │
  ├─ Queries CloudWatch Logs directly (last 7 min, all tunnel streams)
  ├─ Filters: BGP status changes + IKE down/error events only
  ├─ Calls Amazon Bedrock (Claude) with VPN-specific prompt
  └─ Publishes ONE consolidated analysis via Amazon SNS → email
```

The pipeline uses two single-purpose Lambda functions that share one code package, each with its own least-privilege IAM role:

- **Collector** (`cloudwatch_handler`) — invoked by the subscription filter; its only job is to enqueue a trigger token. Its role grants `sqs:SendMessage` only.
- **Analyzer** (`sqs_handler`) — invoked by the SQS queue; queries CloudWatch Logs, calls Bedrock, and publishes to SNS. Its role grants CloudWatch Logs read, `bedrock:InvokeModel`, `sns:Publish`, and SQS consume.

### Why SQS FIFO?

A single VPN event (for example, a tunnel failover) generates many log entries across the BGP and IKE streams, and each one trips the subscription filter. Without deduplication you would receive dozens of emails per incident. The Collector sends a small trigger token to the FIFO queue using a **constant deduplication ID**, so the SQS FIFO 5-minute deduplication interval (anchored at the first event) collapses all of an incident's triggers into a single message — **one analysis email per incident**, even when the incident spans a wall-clock boundary. The queue's **30-second delivery delay** gives CloudWatch time to ingest all correlated events before the Analyzer runs (this replaces an in-function `sleep`, so no Lambda compute is billed while waiting).

The queue carries only a trigger token — never log data. The Analyzer reads the events from CloudWatch Logs itself (a 7-minute lookback across all tunnel streams), so it always sees the full incident context, not just the single line that tripped the filter.

## Detected Scenarios

The pipeline detects and analyzes these VPN-specific BGP/IKE patterns:

| Scenario | BGP Log Indicators | AI Analysis |
|---|---|---|
| Prefix limit exceeded | Cease 6/1, max prefix warning | Identifies prefix count, recommends route summarization |
| AS path loop | DENIED, as-path contains own AS | Detects re-advertisement, recommends route-map filters |
| Connection collision | Cease 6/5, OpenSent → Deleted | Identifies simultaneous BGP OPEN, explains resolution |
| Hold timer expired | Established → Clearing → Idle | Correlates with IKE state, identifies keepalive failures |
| BGP session lifecycle | State transitions (Idle → Established) | Confirms healthy establishment, flags slow convergence |
| IKE tunnel failure | ike_phase1_state: down, ike_phase2_state: down | Correlates with BGP impact, recommends IKE troubleshooting |

## Prerequisites

- An AWS account with an active [AWS Site-to-Site VPN connection](https://docs.aws.amazon.com/vpn/latest/s2svpn/VPC_VPN.html) using BGP routing
- [BGP logging enabled](https://docs.aws.amazon.com/vpn/latest/s2svpn/monitoring-logging.html) on the VPN connection — this creates a CloudWatch Log Group with BGP/IKE event streams
- Note the CloudWatch Log Group name from the VPN console (you'll need it as a deployment parameter)
- [Amazon Bedrock model access](https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html) enabled for Anthropic Claude Haiku 4.5 (default) or your preferred model in your deployment region. You can use any Bedrock model by setting the `BedrockModelId` parameter (for example, `us.anthropic.claude-haiku-4-5-20251001-v1:0` or `us.anthropic.claude-sonnet-4-5-20250929-v1:0` for the Claude 4.5 family)
- An email address for SNS alert notifications
- [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html) installed
- AWS CLI v2 and Python 3.12+

## Deployment

### Option 1: CloudFormation (recommended)

```bash
# Clone the repository
git clone https://github.com/aws-samples/sample-vpn-bgp-observability-bedrock.git
cd sample-vpn-bgp-observability-bedrock

# Build and deploy with SAM CLI
sam build
sam deploy --guided \
  --parameter-overrides \
    VpnLogGroupName=<your-vpn-log-group> \
    NotificationEmail=<your-email> \
    BedrockModelId=us.anthropic.claude-haiku-4-5-20251001-v1:0
```

If you already have a VPN connection with BGP logging enabled (log group exists), add:
```
    CreateLogGroup=false
```

After deployment, confirm the SNS subscription email.

### Option 2: Manual deployment

See [docs/manual-deployment.md](docs/manual-deployment.md) for step-by-step CLI instructions.

## Configuration

The Collector and Analyzer functions each receive only the environment variables they need:

| Environment Variable | Function | Default | Description |
|---|---|---|---|
| `SQS_QUEUE_URL` | Collector | *(required)* | SQS FIFO queue URL the trigger token is sent to |
| `DEDUP_ID` | Collector | `vpn-bgp-incident` | Constant FIFO deduplication ID (one incident = one alert) |
| `LOG_GROUP` | Analyzer | *(required)* | CloudWatch Logs group name for VPN logs |
| `SNS_TOPIC_ARN` | Analyzer | *(required)* | SNS topic ARN for alert notifications |
| `BEDROCK_MODEL_ID` | Analyzer | `us.anthropic.claude-haiku-4-5-20251001-v1:0` | Bedrock model ID (inference profile) |
| `LOOKBACK_MINUTES` | Analyzer | `7` | Minutes of logs to query per analysis |

### Stack Parameters

| Parameter | Default | Description |
|---|---|---|
| `CreateLogGroup` | `true` | Set to `false` if the VPN log group already exists |
| `AnalysisDelaySeconds` | `30` | SQS delivery delay (seconds) before the Analyzer runs, so CloudWatch can finish ingesting the incident's events |

## Customizing the AI Prompt

The Bedrock prompt template is in `src/lambda/vpn_bgp_analyzer.py`. It's structured for VPN-specific analysis:

- **INCIDENT SUMMARY**: Correlates BGP and IKE events across tunnels
- **SEVERITY**: CRITICAL / WARNING / INFO classification
- **TIMELINE**: Chronological event reconstruction
- **POSSIBLE CAUSES**: VPN-specific root cause analysis
- **RELEVANT AWS DOCUMENTATION**: Links to applicable troubleshooting guides

You can customize the prompt for your environment by modifying the `PROMPT_TEMPLATE` variable.

> **Production tip:** For production, externalize the prompt to [Amazon Bedrock Prompt Management](https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-management.html) so it can be versioned and updated independently of the function code. This lets you iterate on prompt wording (and roll back) without redeploying the Lambda, and avoids losing prompt history if the function is edited.

## Cost Considerations

- **Lambda**: ~$0.01/month (invoked only on VPN anomalies)
- **SQS FIFO**: ~$0.01/month (minimal message volume)
- **Bedrock (Claude Haiku 4.5)**: ~$0.001 per analysis (input + output tokens)
- **CloudWatch Logs**: Standard log ingestion/storage rates apply
- **SNS**: Free tier covers most use cases

Total estimated cost: < $1/month for a typical VPN connection.

## Testing

To test the pipeline without waiting for real VPN events, see the [testing guide](docs/testing.md) which includes scripts to simulate BGP prefix limit scenarios using FRR on a strongSwan instance.

## Security

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information.

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
