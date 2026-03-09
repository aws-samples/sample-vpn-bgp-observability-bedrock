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

Test the analyzer directly without waiting for VPN events:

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
2. Check SQS FIFO queue for the deduplicated message
3. Check Lambda CloudWatch Logs for execution output
4. Check your email for the AI analysis report

```bash
# Check Lambda logs
aws logs tail /aws/lambda/vpn-bgp-analyzer --since 5m

# Check SQS queue depth
aws sqs get-queue-attributes \
  --queue-url <YOUR_QUEUE_URL> \
  --attribute-names ApproximateNumberOfMessages
```
