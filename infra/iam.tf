locals {
  account_id      = data.aws_caller_identity.current.account_id
  embed_model_arn = "arn:aws:bedrock:${var.region}::foundation-model/amazon.titan-embed-text-v2:0"
  # "us.anthropic.claude-..." is an inference profile; the model behind it is "anthropic.claude-..."
  chat_model_id = trimprefix(var.bedrock_chat_model, "us.")
  db_user_arn   = "arn:aws:rds-db:${var.region}:${local.account_id}:dbuser:${aws_rds_cluster.main.cluster_resource_id}"
  # Ceiling for every role in this stack, created by infra/ci. The CI pipeline may
  # only create or change roles that carry it.
  boundary_arn = "arn:aws:iam::${local.account_id}:policy/docs-assistant-boundary"
}

# Who may wear these roles: only ECS tasks
data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# ---------- Execution role: ECS pulls images and writes logs ----------
resource "aws_iam_role" "execution" {
  name                 = "${local.name}-ecs-execution"
  assume_role_policy   = data.aws_iam_policy_document.ecs_tasks_assume.json
  permissions_boundary = local.boundary_arn
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

# ---------- API task role: embed, answer, read the database ----------
resource "aws_iam_role" "api_task" {
  name                 = "${local.name}-api-task"
  assume_role_policy   = data.aws_iam_policy_document.ecs_tasks_assume.json
  permissions_boundary = local.boundary_arn
}

data "aws_iam_policy_document" "api" {
  statement {
    sid       = "EmbedQuestions"
    actions   = ["bedrock:InvokeModel"]
    resources = [local.embed_model_arn]
  }
  statement {
    sid     = "AnswerWithClaude"
    actions = ["bedrock:InvokeModel"] # Converse uses this permission too
    resources = [
      "arn:aws:bedrock:${var.region}:${local.account_id}:inference-profile/${var.bedrock_chat_model}",
      "arn:aws:bedrock:*::foundation-model/${local.chat_model_id}", # the us. profile may route to any U.S. region
    ]
  }
  statement {
    sid       = "ConnectAsApiSvc"
    actions   = ["rds-db:connect"]
    resources = ["${local.db_user_arn}/api_svc"]
  }
}

resource "aws_iam_role_policy" "api" {
  name   = "api-permissions"
  role   = aws_iam_role.api_task.id
  policy = data.aws_iam_policy_document.api.json
}

# ---------- Worker task role: read documents, OCR, embed, write ----------
resource "aws_iam_role" "ingest_task" {
  name                 = "${local.name}-ingest-task"
  assume_role_policy   = data.aws_iam_policy_document.ecs_tasks_assume.json
  permissions_boundary = local.boundary_arn
}

data "aws_iam_policy_document" "ingest" {
  statement {
    sid       = "ReadDocuments"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.docs.arn}/s-drive/*"]
  }
  statement {
    sid       = "ListDocuments"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.docs.arn]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["s-drive/*"]
    }
  }
  statement {
    sid       = "OcrScans"
    actions   = ["textract:DetectDocumentText"]
    resources = ["*"] # Textract has no resource-level permissions
  }
  statement {
    sid       = "EmbedChunks"
    actions   = ["bedrock:InvokeModel"]
    resources = [local.embed_model_arn]
  }
  statement {
    sid = "ConsumeIngestQueue"
    actions = [
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:ChangeMessageVisibility",
      "sqs:GetQueueAttributes",
    ]
    resources = [aws_sqs_queue.ingest.arn]
  }
  statement {
    sid       = "ConnectAsIngestSvc"
    actions   = ["rds-db:connect"]
    resources = ["${local.db_user_arn}/ingest_svc"]
  }
}

resource "aws_iam_role_policy" "ingest" {
  name   = "ingest-permissions"
  role   = aws_iam_role.ingest_task.id
  policy = data.aws_iam_policy_document.ingest.json
}

output "api_task_role_arn" { value = aws_iam_role.api_task.arn }
output "ingest_task_role_arn" { value = aws_iam_role.ingest_task.arn }