output "api_url" {
  value = "http://${aws_eip.app.public_ip}"
}

output "github_deploy_role_arn" {
  description = "Set as the repository variable AWS_DEPLOY_ROLE_ARN"
  value       = aws_iam_role.github_deploy.arn
}

output "instance_id" {
  description = "Needed by the live load test"
  value       = aws_instance.app.id
}

output "ecr_repository" {
  value = aws_ecr_repository.app.name
}

output "deploy_bucket" {
  value = aws_s3_bucket.deploy.bucket
}

output "region" {
  value = var.region
}
