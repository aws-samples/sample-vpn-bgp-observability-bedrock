# Building Intelligent VPN Observability: Decoding AWS Site-to-Site VPN Logs with Amazon Bedrock

> **Note:** This is sample code intended as a reference implementation. You can use it as a foundation for your own solution, but it is not production-ready out of the box. Before deploying, work with your security and compliance teams to apply appropriate hardening for your environment. Deploying this sample may incur AWS charges for Lambda, SQS, SNS, CloudWatch Logs, and Amazon Bedrock usage — see the [AWS Pricing page](https://aws.amazon.com/pricing/) for details. No warranty is implied.

This sample demonstrates how to build an AI-powered observability pipeline for AWS Site-to-Site VPN connections. It uses the BGP and IKE logging feature to stream VPN events to Amazon CloudWatch Logs, then automatically analyzes anomalies using Amazon Bedrock to generate actionable remediation recommendations.

## Architecture

```
CloudWatch Logs (VPN BGP + IKE logs)
  │
  ├─ Subscription Filter (BGP anomalies, IKE failures)
  │
  ▼
Lambda (collector mode)
  │
  ├─ Sends message to SQS FIFO with 5-min dedup window
  │
  ▼
SQS FIFO Queue
  │
  ▼
Lambda (analyzer mode)
  │
  ├─ Queries CloudWatch Logs (last 7 min, all tunnel streams)
  ├─ Filters: BGP status changes + IKE down/error events only
  ├─ Calls Amazon Bedrock (Claude) with VPN-specific prompt
  └─ Publishes consolidated analysis via Amazon SNS
```

### Why SQS FIFO?

A single VPN event (e.g., tunnel failover) generates multiple log entries across BGP and IKE streams. Without deduplication, you'd receive dozens of emails per incident. The FIFO queue uses a 5-minute deduplication window so all events within the same window produce exactly one analysis email.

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

| Environment Variable | Default | Description |
|---|---|---|
| `LOG_GROUP` | *(required)* | CloudWatch Logs group name for VPN logs |
| `SNS_TOPIC_ARN` | *(required)* | SNS topic ARN for alert notifications |
| `SQS_QUEUE_URL` | *(required)* | SQS FIFO queue URL for deduplication |
| `BEDROCK_MODEL_ID` | `us.anthropic.claude-haiku-4-5-20251001-v1:0` | Bedrock model ID (inference profile) |
| `LOOKBACK_MINUTES` | `7` | Minutes of logs to query per analysis |
| `DEDUP_WINDOW_SECONDS` | `300` | SQS FIFO dedup window (seconds) |

### Stack Parameters

| Parameter | Default | Description |
|---|---|---|
| `CreateLogGroup` | `true` | Set to `false` if the VPN log group already exists |

## Customizing the AI Prompt

The Bedrock prompt template is in `src/lambda/vpn_bgp_analyzer.py`. It's structured for VPN-specific analysis:

- **INCIDENT SUMMARY**: Correlates BGP and IKE events across tunnels
- **SEVERITY**: CRITICAL / WARNING / INFO classification
- **TIMELINE**: Chronological event reconstruction
- **POSSIBLE CAUSES**: VPN-specific root cause analysis
- **RELEVANT AWS DOCUMENTATION**: Links to applicable troubleshooting guides

You can customize the prompt for your environment by modifying the `PROMPT_TEMPLATE` variable.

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
