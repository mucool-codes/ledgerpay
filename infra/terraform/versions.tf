terraform {
  required_version = ">= 1.6"

  required_providers {
    aws    = { source = "hashicorp/aws", version = "~> 5.0" }
    random = { source = "hashicorp/random", version = "~> 3.6" }
  }

  # State lives in the S3 bucket and DynamoDB lock table that ./bootstrap creates.
  # The names are passed at init time so no account id is committed:
  #   terraform init -backend-config=backend.hcl   (see ../README.md)
  backend "s3" {}
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "ledgerpay", ManagedBy = "terraform" }
  }
}
