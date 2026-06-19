# Manual Deployment Guide

Step-by-step CLI instructions for deploying the VPN BGP observability pipeline without CloudFormation.

## Prerequisites

- AWS CLI v2 configured with appropriate permissions
- An active Site-to-Site VPN connection with BGP logging enabled
- Amazon Bedrock model access enabled for your chosen model

## Step 1: Create SNS Topic

```bash
SNS_ARN=$(aws sns create-topic \
  --name vpn-bgp-alerts \
  --attributes '{"KmsMasterKeyId":"alias/aws/sns"}' \
  --query "TopicArn" --output text)

aws sns subscribe \
  --topic-arn "$SNS_ARN" \
  --protocol email \
  --notification-endpoint your-email@example.com

echo "Confirm the subscription in your email inbox."
```

## Step 2: Create SQS FIFO Queue

The `DelaySeconds=30` delivery delay defers the Analyzer until CloudWatch has ingested the incident's events (this replaces an in-function `sleep`).

```bash
QUEUE_URL=$(aws sqs create-queue \
  --queue-name vpn-bgp-alerts.fifo \
  --attributes '{"FifoQueue":"true","ContentBasedDeduplication":"false","DelaySeconds":"30","MessageRetentionPeriod":"3600","VisibilityTimeout":"180","KmsMasterKeyId":"alias/aws/sqs"}' \
  --query "QueueUrl" --output text)

QUEUE_ARN=$(aws sqs get-queue-attributes \
  --queue-url "$QUEUE_URL" \
  --attribute-names QueueArn \
  --query "Attributes.QueueArn" --output text)
```

## Step 3: Create Dead Letter Queue

```bash
DLQ_URL=$(aws sqs create-queue \
  --queue-name vpn-bgp-analyzer-dlq \
  --attributes '{"MessageRetentionPeriod":"1209600","KmsMasterKeyId":"alias/aws/sqs"}' \
  --query "QueueUrl" --output text)

DLQ_ARN=$(aws sqs get-queue-attributes \
  --queue-url "$DLQ_URL" \
  --attribute-names QueueArn \
  --query "Attributes.QueueArn" --output text)
```

## Step 4: Create IAM Roles (one per function, least privilege)

```bash
ACCOUNT_ID=$(aws sts get-caller-identity --query "Account" --output text)
REGION=$(aws configure get region)
MODEL_ID=us.anthropic.claude-haiku-4-5-20251001-v1:0

# Shared trust policy
cat > /tmp/trust-policy.json << 'EOF'
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": {"Service": "lambda.amazonaws.com"},
    "Action": "sts:AssumeRole"
  }]
}
EOF

# --- Collector role: enqueue only ---
COLLECTOR_ROLE_ARN=$(aws iam create-role \
  --role-name vpn-bgp-collector-role \
  --assume-role-policy-document file:///tmp/trust-policy.json \
  --query "Role.Arn" --output text)

aws iam attach-role-policy \
  --role-name vpn-bgp-collector-role \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole

cat > /tmp/collector-policy.json << EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "SqsSend",
      "Effect": "Allow",
      "Action": ["sqs:SendMessage"],
      "Resource": "${QUEUE_ARN}"
    },
    {
      "Sid": "KmsForSqs",
      "Effect": "Allow",
      "Action": ["kms:GenerateDataKey","kms:Decrypt"],
      "Resource": "*",
      "Condition": {"StringEquals": {"kms:ViaService": ["sqs.${REGION}.amazonaws.com"]}}
    }
  ]
}
EOF

aws iam put-role-policy \
  --role-name vpn-bgp-collector-role \
  --policy-name vpn-bgp-collector-policy \
  --policy-document file:///tmp/collector-policy.json

# --- Analyzer role: read logs, invoke Bedrock, publish SNS, consume SQS ---
ANALYZER_ROLE_ARN=$(aws iam create-role \
  --role-name vpn-bgp-analyzer-role \
  --assume-role-policy-document file:///tmp/trust-policy.json \
  --query "Role.Arn" --output text)

aws iam attach-role-policy \
  --role-name vpn-bgp-analyzer-role \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole

# Note the Bedrock resources: cross-region inference profiles are invoked through
# an inference-profile ARN, and the profile routes the call to the underlying
# foundation models in the Regions it spans.
cat > /tmp/analyzer-policy.json << EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "BedrockInvoke",
      "Effect": "Allow",
      "Action": ["bedrock:InvokeModel"],
      "Resource": [
        "arn:aws:bedrock:*:${ACCOUNT_ID}:inference-profile/${MODEL_ID}",
        "arn:aws:bedrock:*::foundation-model/*"
      ]
    },
    {
      "Sid": "SnsPublish",
      "Effect": "Allow",
      "Action": ["sns:Publish"],
      "Resource": "${SNS_ARN}"
    },
    {
      "Sid": "SqsConsume",
      "Effect": "Allow",
      "Action": ["sqs:ReceiveMessage","sqs:DeleteMessage","sqs:GetQueueAttributes"],
      "Resource": "${QUEUE_ARN}"
    },
    {
      "Sid": "SqsDlqSend",
      "Effect": "Allow",
      "Action": ["sqs:SendMessage"],
      "Resource": "${DLQ_ARN}"
    },
    {
      "Sid": "CloudWatchLogsRead",
      "Effect": "Allow",
      "Action": ["logs:GetLogEvents","logs:DescribeLogStreams"],
      "Resource": "arn:aws:logs:${REGION}:${ACCOUNT_ID}:log-group:<YOUR_VPN_LOG_GROUP>:*"
    },
    {
      "Sid": "KmsForEncryptedResources",
      "Effect": "Allow",
      "Action": ["kms:GenerateDataKey","kms:Decrypt"],
      "Resource": "*",
      "Condition": {"StringEquals": {"kms:ViaService": ["sns.${REGION}.amazonaws.com","sqs.${REGION}.amazonaws.com"]}}
    }
  ]
}
EOF

aws iam put-role-policy \
  --role-name vpn-bgp-analyzer-role \
  --policy-name vpn-bgp-analyzer-policy \
  --policy-document file:///tmp/analyzer-policy.json

echo "Waiting 10s for IAM propagation..."
sleep 10
```

## Step 5: Package and Deploy the Two Lambda Functions

Both functions share the same code package but use different handlers.

```bash
cd src/lambda
zip -j /tmp/vpn-bgp.zip vpn_bgp_analyzer.py
cd ../..

# --- Collector function (handler: cloudwatch_handler) ---
aws lambda create-function \
  --function-name vpn-bgp-collector \
  --runtime python3.12 \
  --handler vpn_bgp_analyzer.cloudwatch_handler \
  --role "$COLLECTOR_ROLE_ARN" \
  --zip-file fileb:///tmp/vpn-bgp.zip \
  --timeout 30 \
  --memory-size 256 \
  --environment "Variables={SQS_QUEUE_URL=${QUEUE_URL}}"

aws lambda put-function-concurrency \
  --function-name vpn-bgp-collector \
  --reserved-concurrent-executions 5

COLLECTOR_ARN=$(aws lambda get-function \
  --function-name vpn-bgp-collector \
  --query "Configuration.FunctionArn" --output text)

# --- Analyzer function (handler: sqs_handler) ---
aws lambda create-function \
  --function-name vpn-bgp-analyzer \
  --runtime python3.12 \
  --handler vpn_bgp_analyzer.sqs_handler \
  --role "$ANALYZER_ROLE_ARN" \
  --zip-file fileb:///tmp/vpn-bgp.zip \
  --timeout 120 \
  --memory-size 512 \
  --dead-letter-config "TargetArn=${DLQ_ARN}" \
  --environment "Variables={SNS_TOPIC_ARN=${SNS_ARN},BEDROCK_MODEL_ID=${MODEL_ID},LOG_GROUP=<YOUR_VPN_LOG_GROUP>,LOOKBACK_MINUTES=7}"

aws lambda put-function-concurrency \
  --function-name vpn-bgp-analyzer \
  --reserved-concurrent-executions 2
```

## Step 6: Create SQS → Analyzer Event Source Mapping

```bash
aws lambda create-event-source-mapping \
  --function-name vpn-bgp-analyzer \
  --event-source-arn "$QUEUE_ARN" \
  --batch-size 1
```

## Step 7: Create CloudWatch Logs Subscription Filter (→ Collector)

```bash
aws lambda add-permission \
  --function-name vpn-bgp-collector \
  --statement-id cloudwatch-logs-invoke \
  --principal logs.${REGION}.amazonaws.com \
  --action lambda:InvokeFunction \
  --source-arn "arn:aws:logs:${REGION}:${ACCOUNT_ID}:log-group:<YOUR_VPN_LOG_GROUP>:*" \
  --source-account "${ACCOUNT_ID}"

aws logs put-subscription-filter \
  --log-group-name <YOUR_VPN_LOG_GROUP> \
  --filter-name vpn-bgp-anomaly-filter \
  --filter-pattern '?"Cease" ?"prefix limit" ?"\"status\":\"DOWN\"" ?"DENIED" ?"ike_phase1_state\":\"down" ?"ike_phase2_state\":\"down"' \
  --destination-arn "$COLLECTOR_ARN"
```

## Step 8: Test

Invoke the Analyzer directly (an empty event runs the analysis path):

```bash
aws lambda invoke \
  --function-name vpn-bgp-analyzer \
  --payload '{}' \
  /tmp/lambda-output.json

cat /tmp/lambda-output.json
```

Check your email for the analysis report.
