# Terraform: the AWS environment

Creates (see [ADR 002](../../docs/adr/002-single-ec2-host-and-managed-postgres.md)): a VPC with public and
private subnets, one EC2 host for the services plus Kafka and Redis containers, RDS PostgreSQL in
private subnets, an ECR repository, SSM Parameter Store secrets, a CloudWatch log group, a deploy
bucket, a GitHub OIDC role, and an AWS Budgets alarm. Nothing here has been applied yet.

## What Mukul does (about 20 minutes, once)

Never paste AWS secrets into chat or into GitHub. You only ever type credentials into your own
terminal, through the AWS CLI's login.

1. **Create the AWS account** at aws.amazon.com and choose the **Free plan** if offered (no charges
   until you upgrade). Turn on MFA for the root user, then create an admin IAM Identity Center
   user (or an IAM user) for daily use. Do not use root keys.
2. **Install** the AWS CLI and Terraform (>= 1.6) on your computer, run `aws configure sso` (or
   `aws configure`) and check `aws sts get-caller-identity` works.
3. **Set the budget email**: `cp infra/terraform/terraform.tfvars.example infra/terraform/terraform.tfvars`
   and edit `budget_email`. The file is git-ignored. The budget is 10 USD a month: at 8 USD the
   server and database are stopped automatically. That is not a hard cap (see
   [ADR 008](../../docs/adr/008-budget-stop-instead-of-alarm-only.md)), so still run `make destroy`.
4. **Create the state bucket** (once): `make tf-bootstrap`.
5. **Look at the plan**: `make tf-plan`. Nothing is created yet. Read the resource list.
6. **Apply** (this is the step that costs money): `make tf-apply`, type `yes`.
7. **Wire up GitHub** (Settings, Secrets and variables, Actions, tab *Variables*; these are not
   secrets). Take the values from `terraform -chdir=infra/terraform output`:

   | Variable | Value |
   | --- | --- |
   | `AWS_DEPLOY_ROLE_ARN` | `github_deploy_role_arn` |
   | `AWS_REGION` | `region` |
   | `AWS_INSTANCE_ID` | `instance_id` |
   | `AWS_DEPLOY_BUCKET` | `deploy_bucket` |
   | `AWS_API_URL` | `api_url` |

   Setting `AWS_DEPLOY_ROLE_ARN` is what switches the deploy workflow on. Remove it to switch off.
8. **Tear down when not demoing**: `make destroy`. The state bucket and lock table stay.

The first boot installs Docker; give it a couple of minutes after `apply` before the first deploy.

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
