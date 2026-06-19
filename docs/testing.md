# Testing Guide

## Testing with Real VPN Events

The simplest way to test is to trigger a real BGP event on your VPN connection. If you have a strongSwan/FRR-based customer gateway, you can:

### Scenario 1: BGP Prefix Limit Warning/Exceeded

Advertise more than 100 prefixes from your on-premises router to trigger the AWS VPN prefix limit:

```bash
# On your strongSwan/FRR instance:
# Add static routes so FRR can advertise them
for i in $(seq 0 100); do
  sudo ip route add 172.16.${i}.0/24 dev lo 2>/dev/null
done

# Add network statements to BGP (via vtysh)
sudo vtysh -c "conf t" -c "router bgp <YOUR_ASN>" -c "address-family ipv4 unicast" \
  $(for i in $(seq 0 100); do echo -n "-c \"network 172.16.${i}.0/24\" "; done) \
  -c "end" -c "wr"
```

This generates BGP prefix limit warnings at 76 prefixes and a Cease notification at 101.

To clean up:
```bash
sudo vtysh -c "conf t" -c "router bgp <YOUR_ASN>" -c "address-family ipv4 unicast" \
  $(for i in $(seq 0 100); do echo -n "-c \"no network 172.16.${i}.0/24\" "; done) \
  -c "end" -c "wr"

for i in $(seq 0 100); do
  sudo ip route del 172.16.${i}.0/24 dev lo 2>/dev/null
done
```

### Scenario 2: BGP Session Reset

Restart the IPSec tunnel to trigger BGP session teardown and re-establishment:

```bash
# On your strongSwan instance:
sudo ipsec down AWS-VPC-GW1
sleep 5
sudo ipsec up AWS-VPC-GW1
```

This generates Hold Timer Expired, BGP state transitions (Established → Clearing → Idle → Connect → Established), and IKE renegotiation events.

### Scenario 3: Manual Lambda Invocation

Test the Analyzer directly without waiting for VPN events (an empty event runs the analysis path):

```bash
aws lambda invoke \
  --function-name vpn-bgp-analyzer \
  --payload '{}' \
  /tmp/test-output.json

cat /tmp/test-output.json
```

This queries the last N minutes of logs and runs the full analysis pipeline.

## Verifying the Pipeline

After triggering a test scenario:

1. Check CloudWatch Logs for the subscription filter matches
2. Check the **Collector** logs — it should enqueue one trigger token to SQS FIFO (dedup ID `vpn-bgp-incident`)
3. Check the **Analyzer** logs — after the SQS delivery delay it queries CloudWatch Logs, calls Bedrock, and publishes one SNS message
4. Check your email for the single consolidated AI analysis report

```bash
# Collector logs (enqueue)
aws logs tail /aws/lambda/vpn-bgp-collector --since 5m

# Analyzer logs (query + Bedrock + SNS publish)
aws logs tail /aws/lambda/vpn-bgp-analyzer --since 5m

# SQS queue depth (holds at most one trigger token per incident window)
aws sqs get-queue-attributes \
  --queue-url <YOUR_QUEUE_URL> \
  --attribute-names ApproximateNumberOfMessages
```

> **Tip:** A single incident can trip the subscription filter many times across both tunnels and both BGP/IKE streams. You should still receive exactly **one** email — the constant FIFO deduplication ID collapses the incident into one analysis, even if its events span a 5-minute wall-clock boundary.
