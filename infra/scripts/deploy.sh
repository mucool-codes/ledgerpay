#!/usr/bin/env bash
# Runs ON the EC2 host (started by the deploy workflow through SSM Run Command).
# Usage: deploy.sh <git-sha> <s3-uri-of-bundle.tgz> <ecr-repo-uri> <region>
set -euo pipefail

SHA=$1 BUNDLE=$2 REPO=$3 REGION=$4
APP=/opt/ledgerpay
mkdir -p "$APP" && cd "$APP"

aws s3 cp --region "$REGION" "$BUNDLE" bundle.tgz
rm -rf infra && tar xzf bundle.tgz

# Secrets come from SSM Parameter Store into a root-only file; they are never in git or in the
# workflow logs.
umask 077
{
  aws ssm get-parameters-by-path --region "$REGION" --path /ledgerpay --with-decryption \
    --query 'Parameters[].[Name,Value]' --output text |
    awk -F'\t' '{n=$1; sub(".*/","",n); print n"="$2}'
  echo "AWS_REGION=$REGION"
  echo "LEDGERPAY_IMAGE=$REPO:$SHA"
} > .env

aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "${REPO%%/*}"

C="docker compose --env-file .env -f infra/docker-compose.yml -f infra/docker-compose.prod.yml"

# Only services that exist in the base file are deployed, so this script keeps working while
# other threads are still adding theirs.
WANT="redis kafka kafka-topics payments-api outbox-relay webhook-dispatcher mock-acquirer reconciler"
HAVE=$(docker compose -f infra/docker-compose.yml --env-file .env config --services 2>/dev/null || true)
SERVICES=""
for s in $WANT; do
  if grep -qx "$s" <<<"$HAVE"; then
    # App services defined in the base file without a command would exit at once; skip them.
    SERVICES="$SERVICES $s"
  fi
done

$C pull $SERVICES migrate
$C up -d --wait redis kafka
$C run --rm kafka-topics
$C run --rm migrate
$C run --rm seed
APP_SERVICES=$(echo "$SERVICES" | tr ' ' '\n' | grep -vx -E 'redis|kafka|kafka-topics' | tr '\n' ' ')
[ -n "$APP_SERVICES" ] && $C up -d --remove-orphans $APP_SERVICES
$C ps
echo "deployed $SHA"
