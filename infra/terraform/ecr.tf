resource "aws_ecr_repository" "app" {
  name                 = "ledgerpay"
  image_tag_mutability = "IMMUTABLE" # a commit SHA tag always means the same image
  force_delete         = true        # so `make destroy` works even with images in it

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "keep the 10 newest images (storage is billed per GB-month)"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
      action       = { type = "expire" }
    }]
  })
}
