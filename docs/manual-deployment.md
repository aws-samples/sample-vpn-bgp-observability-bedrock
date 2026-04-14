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

```bash
QUEUE_URL=$(aws sqs create-queue \
  --queue-name vpn-bgp-alerts.fifo \
  --attributes '{"FifoQueue":"true","ContentBasedDeduplication":"false","MessageRetentionPeriod":"3600","VisibilityTimeout":"180","KmsMasterKeyId":"alias/aws/sqs"}' \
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

## Step 4: Create IAM Role

```bash
ACCOUNT_ID=$(aws sts get-caller-identity --query "Account" --output text)

# Create trust policy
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

ROLE_ARN=$(aws iam create-role \
  --role-name vpn-bgp-analyzer-role \
  --assume-role-policy-document file:///tmp/trust-policy.json \
  --query "Role.Arn" --output text)

# Attach basic Lambda execution policy
aws iam attach-role-policy \
  --role-name vpn-bgp-analyzer-role \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole

# Create inline policy for Bedrock, SNS, SQS, CloudWatch Logs
cat > /tmp/analyzer-policy.json << EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["bedrock:InvokeModel"],
      "Resource": "arn:aws:bedrock:us-east-1:*:inference-profile/us.anthropic.claude-haiku-4-5-20251001-v1:0"
    },
    {
      "Effect": "Allow",
      "Action": ["sns:Publish"],
      "Resource": "${SNS_ARN}"
    },
    {
      "Effect": "Allow",
      "Action": ["sqs:SendMessage","sqs:ReceiveMessage","sqs:DeleteMessage","sqs:GetQueueAttributes"],
      "Resource": ["${QUEUE_ARN}","${DLQ_ARN}"]
    },
    {
      "Effect": "Allow",
      "Action": ["logs:GetLogEvents","logs:DescribeLogStreams"],
      "Resource": "arn:aws:logs:us-east-1:${ACCOUNT_ID}:log-group:<YOUR_VPN_LOG_GROUP>:*"
    },
    {
      "Effect": "Allow",
      "Action": ["kms:GenerateDataKey","kms:Decrypt"],
      "Resource": "*",
      "Condition": {
        "StringEquals": {
          "kms:ViaService": ["sns.us-east-1.amazonaws.com","sqs.us-east-1.amazonaws.com"]
        }
      }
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

## Step 5: Package and Deploy Lambda

```bash
cd src/lambda
zip -j /tmp/vpn-bgp-analyzer.zip vpn_bgp_analyzer.py
cd ../..

aws lambda create-function \
  --function-name vpn-bgp-analyzer \
  --runtime python3.12 \
  --handler vpn_bgp_analyzer.lambda_handler \
  --role "$ROLE_ARN" \
  --zip-file fileb:///tmp/vpn-bgp-analyzer.zip \
  --timeout 120 \
  --memory-size 512 \
  --dead-letter-config "TargetArn=${DLQ_ARN}" \
  --environment "Variables={SNS_TOPIC_ARN=${SNS_ARN},SQS_QUEUE_URL=${QUEUE_URL},BEDROCK_MODEL_ID=us.anthropic.claude-haiku-4-5-20251001-v1:0,LOG_GROUP=<YOUR_VPN_LOG_GROUP>,LOOKBACK_MINUTES=7,DEDUP_WINDOW_SECONDS=300}"

aws lambda put-function-concurrency \
  --function-name vpn-bgp-analyzer \
  --reserved-concurrent-executions 5

LAMBDA_ARN=$(aws lambda get-function \
  --function-name vpn-bgp-analyzer \
  --query "Configuration.FunctionArn" --output text)
```

## Step 6: Create SQS → Lambda Event Source Mapping

```bash
aws lambda create-event-source-mapping \
  --function-name vpn-bgp-analyzer \
  --event-source-arn "$QUEUE_ARN" \
  --batch-size 1
```

## Step 7: Create CloudWatch Logs Subscription Filter

```bash
aws lambda add-permission \
  --function-name vpn-bgp-analyzer \
  --statement-id cloudwatch-logs-invoke \
  --principal logs.us-east-1.amazonaws.com \
  --action lambda:InvokeFunction \
  --source-arn "arn:aws:logs:us-east-1:${ACCOUNT_ID}:log-group:<YOUR_VPN_LOG_GROUP>:*"

aws logs put-subscription-filter \
  --log-group-name <YOUR_VPN_LOG_GROUP> \
  --filter-name vpn-bgp-anomaly-filter \
  --filter-pattern '?"Cease" ?"prefix limit" ?"\"status\":\"DOWN\"" ?"DENIED" ?"ike_phase1_state\":\"down" ?"ike_phase2_state\":\"down"' \
  --destination-arn "$LAMBDA_ARN"
```

## Step 8: Test

```bash
aws lambda invoke \
  --function-name vpn-bgp-analyzer \
  --payload '{}' \
  /tmp/lambda-output.json

cat /tmp/lambda-output.json
```

Check your email for the analysis report.
