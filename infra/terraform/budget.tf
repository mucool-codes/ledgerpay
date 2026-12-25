# Two layers: emails, then an automatic stop of the two things that bill by the hour (the EC2
# host and RDS). This is NOT a hard cap: AWS refreshes budget data only up to three times a day,
# and disks and the public IP keep billing while stopped. `make destroy` ends the bill.
# See docs/adr/012-budget-stop-instead-of-alarm-only.md.
resource "aws_budgets_budget" "monthly" {
  name         = "ledgerpay-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.budget_limit_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  # Count usage before credits and refunds. Otherwise free credits would hold the total near
  # zero and no alert or stop would fire until the credits had run out.
  cost_types {
    include_credit = false
    include_refund = false
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 50
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_email]
  }
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.budget_email]
  }
}

locals {
  budget_stops = {
    ec2 = { sub_type = "STOP_EC2_INSTANCES", id = aws_instance.app.id }
    rds = { sub_type = "STOP_RDS_INSTANCES", id = aws_db_instance.main.identifier }
  }
}

# Each action emails when it fires, so there is no separate email at this threshold.
resource "aws_budgets_budget_action" "stop" {
  for_each = local.budget_stops

  budget_name        = aws_budgets_budget.monthly.name
  action_type        = "RUN_SSM_DOCUMENTS"
  approval_model     = "AUTOMATIC"
  notification_type  = "ACTUAL"
  execution_role_arn = aws_iam_role.budget_stop.arn

  action_threshold {
    action_threshold_type  = "PERCENTAGE"
    action_threshold_value = var.budget_stop_percent
  }

  definition {
    ssm_action_definition {
      action_sub_type = each.value.sub_type
      instance_ids    = [each.value.id]
      region          = var.region
    }
  }

  subscriber {
    address           = var.budget_email
    subscription_type = "EMAIL"
  }

  depends_on = [aws_iam_role_policy.budget_stop]
}

resource "aws_iam_role" "budget_stop" {
  name = "ledgerpay-budget-stop"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "budgets.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
      }
    }]
  })
}

# AWS's managed policy for budget actions, minus the start permissions and narrowed to our two
# instances: this role can only ever stop them.
resource "aws_iam_role_policy" "budget_stop" {
  name = "stop-app-and-db"
  role = aws_iam_role.budget_stop.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "Stop"
        Effect    = "Allow"
        Action    = ["ec2:StopInstances", "rds:StopDBInstance"]
        Resource  = [aws_instance.app.arn, aws_db_instance.main.arn]
        Condition = { "ForAnyValue:StringEquals" = { "aws:CalledVia" = ["ssm.amazonaws.com"] } }
      },
      {
        Sid       = "Describe"
        Effect    = "Allow"
        Action    = ["ec2:DescribeInstanceStatus", "rds:DescribeDBInstances"]
        Resource  = "*"
        Condition = { "ForAnyValue:StringEquals" = { "aws:CalledVia" = ["ssm.amazonaws.com"] } }
      },
      {
        Sid    = "RunStopDocuments"
        Effect = "Allow"
        Action = ["ssm:StartAutomationExecution"]
        Resource = [
          "arn:aws:ssm:*:*:document/AWS-StopEC2Instance",
          "arn:aws:ssm:*:*:document/AWS-StopRdsInstance",
          "arn:aws:ssm:*:*:automation-execution/*",
          "arn:aws:ssm:*:*:automation-definition/AWS-StopEC2Instance:*",
          "arn:aws:ssm:*:*:automation-definition/AWS-StopRdsInstance:*",
        ]
      },
    ]
  })
}
