# Dead-letter queue: messages land here after 3 failed attempts, kept 14 days for inspection
resource "aws_sqs_queue" "ingest_dlq" {
  name                      = "docs-assistant-${var.environment}-ingest-dlq"
  message_retention_seconds = 1209600
}

# Work queue: one message per new file under s-drive/
resource "aws_sqs_queue" "ingest" {
  name                       = "docs-assistant-${var.environment}-ingest"
  visibility_timeout_seconds = 900 # 15 min: worst case is ~4 min, with headroom
  receive_wait_time_seconds  = 20  # long polling: fewer empty receives
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.ingest_dlq.arn
    maxReceiveCount     = 3
  })
}

# EventBridge rule: object created in our bucket, under s-drive/ only
resource "aws_cloudwatch_event_rule" "new_doc" {
  name = "docs-assistant-${var.environment}-new-doc"
  event_pattern = jsonencode({
    source        = ["aws.s3"]
    "detail-type" = ["Object Created"]
    detail = {
      bucket = { name = [aws_s3_bucket.docs.bucket] }
      object = { key = [{ prefix = "s-drive/" }] }
    }
  })
}

resource "aws_cloudwatch_event_target" "new_doc_to_queue" {
  rule = aws_cloudwatch_event_rule.new_doc.name
  arn  = aws_sqs_queue.ingest.arn
}

# Queue policy: only this rule may send messages into the queue
data "aws_iam_policy_document" "ingest_queue" {
  statement {
    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.ingest.arn]
    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_cloudwatch_event_rule.new_doc.arn]
    }
  }
}

resource "aws_sqs_queue_policy" "ingest" {
  queue_url = aws_sqs_queue.ingest.id
  policy    = data.aws_iam_policy_document.ingest_queue.json
}

output "ingest_queue_url" { value = aws_sqs_queue.ingest.id }