#!/usr/bin/env bash
# The live measurements, in one go: load test against the deployed URL, processor use of the
# server and the database, then the reconciler on the server. Run it once after a deploy, commit
# the three result files, then `make destroy`.
#
#   API_URL=http://<ip> INSTANCE_ID=i-... AWS_REGION=ap-south-1 load/live.sh
#
# Uses your own AWS login to read one SSM parameter, read CloudWatch, and run one read-only job on
# the server. It creates no AWS resources. The test payments stay in the live database, which
# `make destroy` removes. No webhooks are sent: the test merchant does not run in production.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${API_URL:?http://<public ip>, from terraform output api_url}"
: "${INSTANCE_ID:?from terraform output instance_id}"
: "${AWS_REGION:?for example ap-south-1}"
DB_ID=${DB_ID:-$(aws rds describe-db-instances --region "$AWS_REGION" \
  --query "DBInstances[?starts_with(DBInstanceIdentifier, 'ledgerpay')].DBInstanceIdentifier | [0]" --output text)}
MACHINE=$(aws ec2 describe-instances --region "$AWS_REGION" --instance-ids "$INSTANCE_ID" \
  --query 'Reservations[0].Instances[0].InstanceType' --output text)
DB_CLASS=$(aws rds describe-db-instances --region "$AWS_REGION" --db-instance-identifier "$DB_ID" \
  --query 'DBInstances[0].DBInstanceClass' --output text)
LEDGERPAY_ADMIN_API_KEY=$(aws ssm get-parameter --region "$AWS_REGION" --with-decryption \
  --name /ledgerpay/LEDGERPAY_ADMIN_API_KEY --query Parameter.Value --output text)
export LEDGERPAY_ADMIN_API_KEY

began=$(date -u +%Y-%m-%dT%H:%M:%SZ)
.venv/bin/python -m load.run rates --rates "${RATES:-5,10,20}" --seconds "${SECONDS_EACH:-60}" \
  --api "$API_URL" --name live-load \
  --live "EC2 $MACHINE with RDS $DB_CLASS in $AWS_REGION; k6 on ${CLIENT:-a laptop}, so times include the network"

# Reports the bank missed are re-sent within a minute; CloudWatch also needs time to catch up.
echo "waiting 3 minutes for background work and CloudWatch"; sleep 180
ended=$(date -u +%Y-%m-%dT%H:%M:%SZ)

metric() { # namespace, dimension name, dimension value, period
  aws cloudwatch get-metric-statistics --region "$AWS_REGION" --namespace "$1" \
    --metric-name CPUUtilization --dimensions "Name=$2,Value=$3" --period "$4" \
    --statistics Average Maximum --start-time "$began" --end-time "$ended" --output json
}
{
  echo "{\"note\": \"CPUUtilization in percent, from CloudWatch, during live-load\","
  echo "\"server\": $(metric AWS/EC2 InstanceId "$INSTANCE_ID" 300),"
  echo "\"database\": $(metric AWS/RDS DBInstanceIdentifier "$DB_ID" 60)}"
} | python3 -m json.tool > docs/results/live-cpu.json

CMD="cd /opt/ledgerpay && docker compose --env-file .env -f infra/docker-compose.yml -f infra/docker-compose.prod.yml run --rm --no-deps -T reconciler python -m services.reconciler run --grace-seconds 0 2>/dev/null"
id=$(aws ssm send-command --region "$AWS_REGION" --instance-ids "$INSTANCE_ID" \
  --document-name AWS-RunShellScript --parameters "commands=[\"$CMD\"]" --query Command.CommandId --output text)
aws ssm wait command-executed --region "$AWS_REGION" --command-id "$id" --instance-id "$INSTANCE_ID" || true
aws ssm get-command-invocation --region "$AWS_REGION" --command-id "$id" --instance-id "$INSTANCE_ID" \
  --query StandardOutputContent --output text > docs/results/live-reconciliation.json
python3 - <<'PY'
import json
r = json.load(open("docs/results/live-reconciliation.json"))
print(f"live reconciler: {r['payments_checked']} payments, {r['mismatch_count']} mismatches")
raise SystemExit(r["mismatch_count"] != 0)
PY
