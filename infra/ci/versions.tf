# CI/CD access for GitHub Actions. A SEPARATE stack with its own state:
# only you apply it, from your machine. The pipeline uses these roles but has
# no permission to change them, so it can never widen its own access.
#
#   terraform -chdir=infra/ci init
#   terraform -chdir=infra/ci apply

terraform {
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  backend "s3" {
    bucket       = "kestrel-rag-tfstate-171233144354"
    key          = "ci/terraform.tfstate"
    region       = "us-east-2"
    use_lockfile = true
    encrypt      = true
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project   = "engineering-docs-assistant"
      ManagedBy = "terraform"
      Stack     = "ci"
    }
  }
}

variable "region" {
  type    = string
  default = "us-east-2"
}

variable "github_repo" {
  description = "owner/name of the repository allowed to use these roles"
  type        = string
  default     = "tikpeme/engineering-docs-assistant"
}

variable "github_repo_ids" {
  description = "owner@owner_id/name@repo_id, as GitHub writes it in the OIDC sub claim"
  type        = string
  default     = "tikpeme@51767503/engineering-docs-assistant@1457196564"
}

variable "create_github_oidc_provider" {
  description = "false if this AWS account already has the GitHub OIDC provider (one per account)"
  type        = bool
  default     = false # this account already has it (created by an earlier project)
}
