resource "aws_cloudwatch_log_group" "app" {
  name              = "/ledgerpay/app"
  retention_in_days = 7 # log storage is billed per GB; a week is enough for a demo
}
