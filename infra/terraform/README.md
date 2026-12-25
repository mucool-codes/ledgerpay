# Terraform: the AWS environment

Creates (see [ADR 002](../../docs/adr/002-single-ec2-host-and-managed-postgres.md)): a VPC with public and
private subnets, one EC2 host for the services plus Kafka and Redis containers, RDS PostgreSQL in
private subnets, an ECR repository, SSM Parameter Store secrets, a CloudWatch log group, a deploy
bucket, a GitHub OIDC role, and an AWS Budgets alarm. It was applied once, on 2026-12-25, measured and
destroyed ([journal 05f](../../docs/learn/journal/05-cloud-live-run.md)).

## What Mukul does (about 20 minutes, once)

Never paste AWS secrets into chat or into GitHub. You only ever type credentials into your own
terminal, through the AWS CLI's login.

1. **Create the AWS account** at aws.amazon.com and choose the **Free plan** if offered (no charges
   until you upgrade). Turn on MFA for the root user, then create an admin IAM Identity Center
   user (or an IAM user) for daily use. Do not use root keys.
2. **Install** the AWS CLI and Terraform (>= 1.6) on your computer, run `aws configure sso` (or
   `aws configure`) and check `aws sts get-caller-identity` works.
   If you signed in with `aws login`, Terraform can't use that profile directly. Add a second
   profile to `~/.aws/config` that asks the AWS CLI for fresh credentials whenever it needs them,
   then set `AWS_PROFILE=ledgerpay-tf` for the `make` commands below (replace `ledgerpay` with your
   own profile name):

   ```ini
   [profile ledgerpay-tf]
   region = ap-south-1
   credential_process = aws configure export-credentials --profile ledgerpay --format process
   ```
3. **Set the budget email**: `cp infra/terraform/terraform.tfvars.example infra/terraform/terraform.tfvars`
   and edit `budget_email`. The file is git-ignored. The budget is 10 USD a month: at 8 USD the
   server and database are stopped automatically. That is not a hard cap (see
   [ADR 012](../../docs/adr/012-budget-stop-instead-of-alarm-only.md)), so still run `make destroy`.
4. **Create the state bucket** (once): `make tf-bootstrap`.
5. **Look at the plan**: `make tf-plan`. Nothing is created yet. Read the resource list.
6. **Apply** (this is the step that costs money): `make tf-apply`, type `yes`.
7. **Switch the deploy on in GitHub**: Settings, Secrets and variables, Actions, tab *Variables*,
   new repository variable `AWS_DEPLOY_ROLE_ARN`. Its value is the output `github_deploy_role_arn`.
   It is not a secret. The workflow looks everything else up in AWS. Delete the variable before
   destroying, or every merge to `main` will try to deploy and fail.
8. **Tear down when not demoing**: `make destroy`. The state bucket and lock table stay.

The first boot installs Docker. The deploy waits for that by itself.

## Offline checks (no AWS account needed)

`make tf-validate` runs `terraform fmt -check` and `terraform validate` on both configurations.
CI runs the same on every pull request that touches this folder.

## Layout

| File | What |
| --- | --- |
| `bootstrap/` | state bucket + DynamoDB lock table, applied once with local state |
| `network.tf` | VPC, subnets, routes, security groups |
| `ec2.tf`, `user_data.sh.tftpl` | the app host, its IAM role, Elastic IP |
| `rds.tf` | PostgreSQL |
| `secrets.tf` | generated secrets stored in SSM |
| `ecr.tf`, `deploy_bucket.tf` | image registry, deploy bundle bucket |
| `github_oidc.tf` | keyless GitHub to AWS login, limited to `main` of this repo |
| `budget.tf`, `logs.tf` | cost emails and automatic stop, log group |
