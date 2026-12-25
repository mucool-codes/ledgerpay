# Secrets are generated here and stored in SSM Parameter Store (SecureString, free tier of
# parameters). They also end up in Terraform state, which is why the state bucket is
# encrypted, versioned and private (see bootstrap/).

resource "random_password" "db" {
  length  = 32
  special = false # keeps the value safe inside a connection URL
}

resource "random_password" "admin_api_key" {
  length  = 40
  special = false
}

resource "random_bytes" "fernet" {
  length = 32
}

locals {
  fernet_key = replace(replace(random_bytes.fernet.base64, "+", "-"), "/", "_")
  ssm_prefix = "/ledgerpay"
}

resource "aws_ssm_parameter" "database_url" {
  name  = "${local.ssm_prefix}/LEDGERPAY_DATABASE_URL"
  type  = "SecureString"
  value = "postgresql+asyncpg://ledgerpay:${random_password.db.result}@${aws_db_instance.main.address}:5432/ledgerpay"
}

resource "aws_ssm_parameter" "admin_api_key" {
  name  = "${local.ssm_prefix}/LEDGERPAY_ADMIN_API_KEY"
  type  = "SecureString"
  value = random_password.admin_api_key.result
}

resource "aws_ssm_parameter" "secrets_key" {
  name  = "${local.ssm_prefix}/LEDGERPAY_SECRETS_KEY"
  type  = "SecureString"
  value = local.fernet_key
}
