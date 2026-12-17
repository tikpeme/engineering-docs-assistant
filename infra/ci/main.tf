data "aws_caller_identity" "current" {}

locals {
  account_id   = data.aws_caller_identity.current.account_id
  prefix       = "docs-assistant" # every app resource name starts with this
  state_bucket = "kestrel-rag-tfstate-${local.account_id}"
  oidc_host    = "token.actions.githubusercontent.com"
  # GitHub's sub claim now carries immutable IDs (owner@id/repo@id), so a deleted
  # and re-created repo with the same name can never match. The plain-name form
  # stays as a fallback in case a token uses it.
  sub_prefixes = [
    "repo:${var.github_repo_ids}",
    "repo:${var.github_repo}",
  ]
  oidc_arn = (var.create_github_oidc_provider
    ? aws_iam_openid_connect_provider.github[0].arn
  : data.aws_iam_openid_connect_provider.github[0].arn)
}

# ---------- 1. Trust GitHub's identity tokens (one provider per account) ----------
resource "aws_iam_openid_connect_provider" "github" {
  count          = var.create_github_oidc_provider ? 1 : 0
  url            = "https://${local.oidc_host}"
  client_id_list = ["sts.amazonaws.com"]
}

data "aws_iam_openid_connect_provider" "github" {
  count = var.create_github_oidc_provider ? 0 : 1
  url   = "https://${local.oidc_host}"
}

# A role may be assumed only by a token from THIS repo, in THIS context (sub claim).
data "aws_iam_policy_document" "trust_pull_requests" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [local.oidc_arn]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.oidc_host}:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.oidc_host}:sub"
      values   = [for p in local.sub_prefixes : "${p}:pull_request"]
    }
  }
}

data "aws_iam_policy_document" "trust_production" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [local.oidc_arn]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.oidc_host}:aud"
      values   = ["sts.amazonaws.com"]
    }
    # Jobs that use a GitHub environment get this sub claim. "production" is
    # protected by a required reviewer (you), so this role is used only after approval.
    condition {
      test     = "StringEquals"
      variable = "${local.oidc_host}:sub"
      values   = [for p in local.sub_prefixes : "${p}:environment:production"]
    }
  }
}

# ---------- 2. Permissions boundary: the ceiling for every role the pipeline creates ----------
# Even if the pipeline is compromised, an app role it creates can never do more
# than the app itself needs.
data "aws_iam_policy_document" "boundary" {
  statement {
    sid = "WhatTheAppUses"
    actions = [
      "bedrock:InvokeModel",
      "s3:GetObject",
      "s3:ListBucket",
      "textract:DetectDocumentText",
      "rds-db:connect",
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:ChangeMessageVisibility",
      "sqs:GetQueueAttributes",
      "ecr:GetAuthorizationToken",
      "ecr:BatchCheckLayerAvailability",
      "ecr:GetDownloadUrlForLayer",
      "ecr:BatchGetImage",
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_policy" "boundary" {
  name        = "${local.prefix}-boundary"
  description = "Maximum permissions for any role the CI pipeline creates"
  policy      = data.aws_iam_policy_document.boundary.json
}

# ---------- 3. Plan role: pull requests may LOOK, not change ----------
resource "aws_iam_role" "plan" {
  name               = "github-${local.prefix}-plan"
  assume_role_policy = data.aws_iam_policy_document.trust_pull_requests.json
}

resource "aws_iam_role_policy_attachment" "plan_readonly" {
  role       = aws_iam_role.plan.name
  policy_arn = "arn:aws:iam::aws:policy/ReadOnlyAccess"
}

# ReadOnlyAccess is broad: it can read every S3 object and receive queue messages.
# A plan needs neither, so cut both out explicitly.
data "aws_iam_policy_document" "plan_limits" {
  statement {
    sid           = "NoDocumentContents"
    effect        = "Deny"
    actions       = ["s3:GetObject*"]
    not_resources = ["arn:aws:s3:::${local.state_bucket}/*"]
  }
  statement {
    sid       = "NoQueueConsumption"
    effect    = "Deny"
    actions   = ["sqs:ReceiveMessage"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "plan_limits" {
  name   = "plan-limits"
  role   = aws_iam_role.plan.id
  policy = data.aws_iam_policy_document.plan_limits.json
}

# ---------- 4. Deploy role: main branch, after your approval ----------
resource "aws_iam_role" "deploy" {
  name                 = "github-${local.prefix}-deploy"
  assume_role_policy   = data.aws_iam_policy_document.trust_production.json
  max_session_duration = 3600
}

data "aws_iam_policy_document" "deploy" {
  # The services this stack is built from. Resource-level scoping for EC2 and
  # the other services is the next hardening step (tag-based conditions).
  statement {
    sid = "StackServices"
    actions = [
      "ec2:*",
      "elasticloadbalancing:*",
      "rds:*",
      "ecs:*",
      "sqs:*",
      "events:*",
      "cloudwatch:*",
      "application-autoscaling:*",
      "logs:*",
    ]
    resources = ["*"]
  }
  statement {
    sid       = "EcrLogin"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid       = "EcrRepos"
    actions   = ["ecr:*"]
    resources = ["arn:aws:ecr:${var.region}:${local.account_id}:repository/${local.prefix}/*"]
  }
  statement {
    sid     = "AppBucket"
    actions = ["s3:*"]
    resources = [
      "arn:aws:s3:::${local.prefix}-*",
      "arn:aws:s3:::${local.prefix}-*/*",
    ]
  }
  statement {
    sid       = "TerraformState"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket"]
    resources = ["arn:aws:s3:::${local.state_bucket}", "arn:aws:s3:::${local.state_bucket}/*"]
  }
  statement {
    sid       = "AuroraManagedSecret"
    actions   = ["secretsmanager:DescribeSecret", "secretsmanager:GetResourcePolicy"]
    resources = ["arn:aws:secretsmanager:${var.region}:${local.account_id}:secret:rds!*"]
  }

  # IAM: the back door, so it gets the tightest rules.
  statement {
    sid = "AppRolesOnlyWithBoundary"
    actions = [
      "iam:CreateRole",
      "iam:PutRolePolicy",
      "iam:DeleteRolePolicy",
      "iam:AttachRolePolicy",
      "iam:DetachRolePolicy",
      "iam:PutRolePermissionsBoundary",
    ]
    resources = ["arn:aws:iam::${local.account_id}:role/${local.prefix}-*"]
    condition {
      test     = "StringEquals"
      variable = "iam:PermissionsBoundary"
      values   = [aws_iam_policy.boundary.arn]
    }
  }
  statement {
    sid = "AppRolesMetadata"
    actions = [
      "iam:GetRole",
      "iam:DeleteRole",
      "iam:ListRoleTags",
      "iam:GetRolePolicy",
      "iam:ListRolePolicies",
      "iam:ListAttachedRolePolicies",
      "iam:ListInstanceProfilesForRole",
      "iam:TagRole",
      "iam:UntagRole",
      "iam:UpdateAssumeRolePolicy",
      "iam:UpdateRoleDescription",
    ]
    resources = ["arn:aws:iam::${local.account_id}:role/${local.prefix}-*"]
  }
  statement {
    sid       = "PassAppRolesToEcs"
    actions   = ["iam:PassRole"]
    resources = ["arn:aws:iam::${local.account_id}:role/${local.prefix}-*"]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ecs-tasks.amazonaws.com"]
    }
  }
  statement {
    sid       = "ReadManagedPolicies"
    actions   = ["iam:GetPolicy", "iam:GetPolicyVersion"]
    resources = ["*"]
  }
  statement {
    sid       = "ServiceLinkedRoles"
    actions   = ["iam:CreateServiceLinkedRole"]
    resources = ["*"]
    condition {
      test     = "StringLike"
      variable = "iam:AWSServiceName"
      values = [
        "ecs.amazonaws.com",
        "ecs.application-autoscaling.amazonaws.com",
        "elasticloadbalancing.amazonaws.com",
        "rds.amazonaws.com",
      ]
    }
  }

  # Hard stops, whatever any Allow above says.
  statement {
    sid    = "NeverRemoveOrChangeTheCeiling"
    effect = "Deny"
    actions = [
      "iam:DeleteRolePermissionsBoundary",
      "iam:CreatePolicyVersion",
      "iam:DeletePolicy",
      "iam:DeletePolicyVersion",
      "iam:SetDefaultPolicyVersion",
    ]
    resources = ["*"]
  }
  statement {
    sid       = "NeverTouchTheCiRoles"
    effect    = "Deny"
    actions   = ["iam:*"]
    resources = ["arn:aws:iam::${local.account_id}:role/github-*"]
  }
  statement {
    sid       = "NoUsersOrKeys"
    effect    = "Deny"
    actions   = ["iam:CreateUser", "iam:CreateAccessKey", "iam:CreateLoginProfile"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "deploy" {
  name   = "deploy-permissions"
  role   = aws_iam_role.deploy.id
  policy = data.aws_iam_policy_document.deploy.json
}

output "plan_role_arn" { value = aws_iam_role.plan.arn }
output "deploy_role_arn" { value = aws_iam_role.deploy.arn }
output "boundary_arn" { value = aws_iam_policy.boundary.arn }
