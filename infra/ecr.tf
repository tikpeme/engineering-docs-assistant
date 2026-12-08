# One repository per service, created from a list with for_each
resource "aws_ecr_repository" "svc" {
  for_each = toset(["api", "ingest"])

  name                 = "docs-assistant/${each.key}"
  image_tag_mutability = "IMMUTABLE" # a tag can never be overwritten
  force_delete         = true        # dev only: lets destroy remove repos that hold images

  image_scanning_configuration {
    scan_on_push = true # free vulnerability scan of every pushed image
  }
}

# Keep storage tidy: only the 10 newest images per repository
resource "aws_ecr_lifecycle_policy" "svc" {
  for_each   = aws_ecr_repository.svc
  repository = each.value.name

  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the 10 newest images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
      action       = { type = "expire" }
    }]
  })
}

output "ecr_urls" {
  value = { for name, repo in aws_ecr_repository.svc : name => repo.repository_url }
}