variable "region" {
  description = "AWS region. ap-south-1 (Mumbai) is closest to the INR use case; check prices before the first apply."
  type        = string
  default     = "ap-south-1"
}

variable "github_repo" {
  description = "owner/name of the repository allowed to deploy through OIDC"
  type        = string
  default     = "mucool-codes/ledgerpay"
}

variable "github_owner_id" {
  description = "Numeric id of the repository owner. GitHub puts it in the deploy token, so a new account that takes over an old name is not trusted."
  type        = number
  default     = 154615479
}

variable "github_repo_id" {
  description = "Numeric id of the repository, from https://api.github.com/repos/<owner>/<name>"
  type        = number
  default     = 1510923887
}

variable "budget_limit_usd" {
  description = "Monthly AWS budget in USD. Mukul chose 10."
  type        = number
  default     = 10
  validation {
    condition     = var.budget_limit_usd > 0
    error_message = "budget_limit_usd must be positive."
  }
}

variable "budget_stop_percent" {
  description = "Percent of the budget at which the EC2 host and RDS are stopped automatically. Below 100 because budget data lags real spending by hours."
  type        = number
  default     = 80
  validation {
    condition     = var.budget_stop_percent > 0 && var.budget_stop_percent <= 100
    error_message = "budget_stop_percent must be between 1 and 100."
  }
}

variable "budget_email" {
  description = "Where budget alarms are sent. No default on purpose."
  type        = string
}

variable "instance_type" {
  description = "App host: 2 vCPU, 4 GiB RAM, x86_64. Free plan eligible, and no CPU credits, which on a t3 are billed on top or throttle the server. See ADR 013 before changing it."
  type        = string
  default     = "c7i-flex.large"
}

variable "db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "db_allocated_storage_gb" {
  type    = number
  default = 20
}

variable "vpc_cidr" {
  type    = string
  default = "10.20.0.0/16"
}

variable "api_ingress_cidrs" {
  description = "Who may reach the API on port 80. Open by default so the smoke test (from GitHub runners) works; narrow it for a longer-lived demo."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}
