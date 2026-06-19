# Changelog

## 2.0.0 (2026-06-16)

### Changed (architecture)
- Split the single dual-mode Lambda into two single-purpose functions sharing one code package: **Collector** (`cloudwatch_handler`) and **Analyzer** (`sqs_handler`), each with its own least-privilege IAM role (Collector: `sqs:SendMessage` only; Analyzer: CloudWatch Logs read, `bedrock:InvokeModel`, `sns:Publish`, SQS consume)
- Replaced the in-function `time.sleep(30)` with an SQS FIFO **delivery delay** (new `AnalysisDelaySeconds` parameter, default 30) — no Lambda compute billed while waiting for log ingestion

### Bug Fixes
- **Duplicate emails:** replaced the time-bucketed deduplication ID (`vpn-alert-{epoch // 300}`) with a constant ID (`vpn-bgp-incident`). The old fixed wall-clock buckets split an incident that spanned a 5-minute boundary into two emails; a constant ID makes the FIFO 5-minute interval a sliding window anchored at the first event, so one incident produces one email. Removed the now-unused `DedupWindowSeconds` parameter / `DEDUP_WINDOW_SECONDS` variable
- **Bedrock access denied:** the default model is a cross-region inference profile, but the IAM policy scoped `bedrock:InvokeModel` to a `foundation-model/${BedrockModelId}` ARN, causing AccessDenied. Policy now grants invoke on the `inference-profile` ARN and the underlying `foundation-model/*` the profile routes to

### Verified
- Template validated with `sam validate --lint`; `sam build` succeeds for both functions
- End-to-end tested against a live Site-to-Site VPN (StrongSwan/FRR customer gateway): BGP-only reset (FRR restart) and full BGP+IKE outage (IPsec down) each produced exactly one consolidated email with correct AI correlation
- Also deployed via both `sam deploy` and `aws cloudformation package`/`deploy` (customer path)

## 1.3.0 (2026-04-14)

### Changed
- Upgraded default Bedrock model from `anthropic.claude-3-haiku-20240307-v1:0` to `us.anthropic.claude-haiku-4-5-20251001-v1:0` (Claude Haiku 4.5 via US inference profile)
- Updated IAM policy ARN format from `foundation-model` to `inference-profile` for Haiku 4.5 compatibility

## 1.2.0 (2026-03-10)

### Bug Fixes
- Re-raise SNS publish exception so failed alerts retry via SQS and route to DLQ
- Upgrade IPSec crypto defaults from AES-128/SHA-1/modp1024 to AES-256/SHA-256/modp2048
- Add KMS encryption to manual deployment guide (SNS and SQS CLI commands)
- Scope Bedrock IAM in manual deployment to specific model instead of wildcard

## 1.1.0 (2026-03-09)

### Security Hardening
- Enable encryption at rest for SNS topic (KMS: alias/aws/sns)
- Enable encryption at rest for SQS FIFO queue (KMS: alias/aws/sqs)
- Add Dead Letter Queue (DLQ) for failed Lambda invocations with 14-day retention and KMS encryption
- Add Lambda concurrency limit (ReservedConcurrentExecutions: 5)
- Add KMS permissions (kms:GenerateDataKey, kms:Decrypt) scoped to SNS/SQS via kms:ViaService condition
- Add DLQ to IAM policy SQS resource list

### CloudFormation Best Practices
- Add Metadata::CloudFormation::Interface for console parameter grouping and labels
- Add parameter constraints (MinLength, MaxLength, AllowedPattern, MinValue, MaxValue)
- Add email validation pattern on NotificationEmail parameter
- Use AWS::Partition pseudo parameter for partition-agnostic ARNs (supports aws, aws-cn, aws-us-gov)
- Scope Bedrock IAM to specific model ID instead of foundation-model wildcard
- Add Sid to all IAM policy statements for audit readability
- Add resource tags (Application: stack name) on all taggable resources
- Remove hardcoded resource names to support multiple stack deployments in same account
- Add DLQ URL to stack Outputs

### Infrastructure
- Add optional CloudWatch Log Group creation for testing/demo scenarios
- Log group conditionally created via `CreateLogGroup` parameter (default: true)
- Log group automatically deleted on stack teardown to prevent orphaned resources
- Set 30-day log retention for cost optimization
- Add UpdateReplacePolicy: Delete on conditional log group
- Switch from AWS::Lambda::Function (placeholder ZipFile) to AWS::Serverless::Function with CodeUri
- Users can now clone and deploy directly with `sam build && sam deploy`

### Documentation
- Update prerequisites with complete deployment requirements (BGP routing, Bedrock region, SAM CLI)
- Allow any Bedrock model via BedrockModelId parameter
- Update deployment instructions for SAM CLI workflow

### Verified
- Template validated with cfn-lint (0 errors) and Checkov (17 passed, 3 remaining not requested)
- Successfully deployed and torn down in AWS account (all 10 resources created/deleted cleanly)

## 1.0.0 (2026-03-04)

- Initial release
- CloudWatch Logs subscription filter for BGP/IKE anomaly detection
- SQS FIFO deduplication to consolidate alerts
- Amazon Bedrock (Claude) AI-powered log analysis
- SNS email notifications with incident summary
- CloudFormation template for one-click deployment
