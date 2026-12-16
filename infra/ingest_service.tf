# ---------- Ingest worker as a queue consumer that scales 0 <-> 1 on queue depth ----------
#
# The service sits at 0 tasks while the queue is empty (no cost). When a message
# arrives, an alarm sets it to 1; after 10 minutes with nothing waiting or in
# progress, another alarm sets it back to 0.

resource "aws_ecs_service" "ingest" {
  name            = "ingest"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.ingest.arn
  desired_count   = 0 # auto scaling owns this after creation
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = aws_subnet.public[*].id
    security_groups  = [aws_security_group.ingest.id]
    assign_public_ip = true # reaches SQS, Textract and Bedrock without a NAT Gateway
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  lifecycle {
    ignore_changes = [desired_count]
  }
}

resource "aws_appautoscaling_target" "ingest" {
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.main.name}/${aws_ecs_service.ingest.name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = 0
  max_capacity       = 1 # one file at a time is enough for the pilot; raise to process uploads in parallel
}

# "Set the worker count to 1"
resource "aws_appautoscaling_policy" "ingest_up" {
  name               = "${local.name}-ingest-up"
  policy_type        = "StepScaling"
  service_namespace  = aws_appautoscaling_target.ingest.service_namespace
  resource_id        = aws_appautoscaling_target.ingest.resource_id
  scalable_dimension = aws_appautoscaling_target.ingest.scalable_dimension

  step_scaling_policy_configuration {
    adjustment_type         = "ExactCapacity"
    cooldown                = 60
    metric_aggregation_type = "Maximum"
    step_adjustment {
      metric_interval_lower_bound = 0
      scaling_adjustment          = 1
    }
  }
}

# "Set the worker count to 0"
resource "aws_appautoscaling_policy" "ingest_down" {
  name               = "${local.name}-ingest-down"
  policy_type        = "StepScaling"
  service_namespace  = aws_appautoscaling_target.ingest.service_namespace
  resource_id        = aws_appautoscaling_target.ingest.resource_id
  scalable_dimension = aws_appautoscaling_target.ingest.scalable_dimension

  step_scaling_policy_configuration {
    adjustment_type         = "ExactCapacity"
    cooldown                = 60
    metric_aggregation_type = "Maximum"
    step_adjustment {
      metric_interval_upper_bound = 0
      scaling_adjustment          = 0
    }
  }
}

# Backlog = messages waiting (visible) + messages being processed (not visible).
# Counting in-flight messages matters: a worker busy on the last file leaves 0
# visible, and scaling on "visible" alone would stop it mid-file.
locals {
  ingest_backlog_queries = {
    visible  = "ApproximateNumberOfMessagesVisible"
    inflight = "ApproximateNumberOfMessagesNotVisible"
  }
}

resource "aws_cloudwatch_metric_alarm" "ingest_has_work" {
  alarm_name          = "${local.name}-ingest-has-work"
  alarm_description   = "Messages waiting or in progress: run the worker"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_appautoscaling_policy.ingest_up.arn]

  metric_query {
    id          = "backlog"
    expression  = "visible + inflight"
    label       = "Messages waiting or in progress"
    return_data = true
  }

  dynamic "metric_query" {
    for_each = local.ingest_backlog_queries
    content {
      id = metric_query.key
      metric {
        namespace   = "AWS/SQS"
        metric_name = metric_query.value
        dimensions  = { QueueName = aws_sqs_queue.ingest.name }
        period      = 60
        stat        = "Maximum"
      }
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "ingest_idle" {
  alarm_name          = "${local.name}-ingest-idle"
  alarm_description   = "Nothing waiting or in progress for 10 minutes: stop the worker"
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = 10
  treat_missing_data  = "breaching" # no data from an idle queue counts as empty
  alarm_actions       = [aws_appautoscaling_policy.ingest_down.arn]

  metric_query {
    id          = "backlog"
    expression  = "visible + inflight"
    label       = "Messages waiting or in progress"
    return_data = true
  }

  dynamic "metric_query" {
    for_each = local.ingest_backlog_queries
    content {
      id = metric_query.key
      metric {
        namespace   = "AWS/SQS"
        metric_name = metric_query.value
        dimensions  = { QueueName = aws_sqs_queue.ingest.name }
        period      = 60
        stat        = "Maximum"
      }
    }
  }
}
