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

ARGS=(--env-file .env -f infra/docker-compose.yml -f infra/docker-compose.prod.yml)
docker pull -q "$REPO:$SHA"
bash infra/scripts/start_stack.sh "${ARGS[@]}"
echo "deployed $SHA"
