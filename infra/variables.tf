variable "region" {
  type    = string
  default = "us-east-2"
}

variable "environment" {
  type    = string
  default = "dev"
}

variable "vpc_cidr" {
  type    = string
  default = "10.20.0.0/16"
}

variable "bedrock_chat_model" {
  type    = string
  default = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
}

variable "allowed_cidr" {
  description = "Who may reach the ALB until real login exists: your IP as x.x.x.x/32"
  type        = string
}

variable "image_tag" {
  description = "Image tag to deploy: the git commit ID"
  type        = string
}