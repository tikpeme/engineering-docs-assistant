resource "aws_ecs_cluster" "main" {
  name = local.name
}

resource "aws_cloudwatch_log_group" "api" {
  name              = "/ecs/${local.name}/api"
  retention_in_days = 14
}

resource "aws_cloudwatch_log_group" "ingest" {
  name              = "/ecs/${local.name}/ingest"
  retention_in_days = 14
}

# ---------- API: a long-running service behind the ALB ----------
resource "aws_ecs_task_definition" "api" {
  family                   = "${local.name}-api"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256 # 0.25 vCPU
  memory                   = 512 # MB
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.api_task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64" # matches images built on the Intel Mac
  }

  container_definitions = jsonencode([{
    name         = "api"
    image        = "${aws_ecr_repository.svc["api"].repository_url}:${var.image_tag}"
    essential    = true
    portMappings = [{ containerPort = local.api_port, protocol = "tcp" }]
    environment = [
      { name = "AWS_REGION", value = var.region },
      { name = "DB_CLUSTER_ARN", value = aws_rds_cluster.main.arn },
      { name = "DB_SECRET_ARN", value = aws_rds_cluster.main.master_user_secret[0].secret_arn },
      { name = "BEDROCK_MODEL_ID", value = var.bedrock_chat_model },
      { name = "AUTH_MODE", value = "dev" }, # header-based groups: ALB locked to your IP
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.api.name
        "awslogs-region"        = var.region
        "awslogs-stream-prefix" = "api"
      }
    }
  }])
}

resource "aws_ecs_service" "api" {
  name                              = "api"
  cluster                           = aws_ecs_cluster.main.id
  task_definition                   = aws_ecs_task_definition.api.arn
  desired_count                     = 1
  launch_type                       = "FARGATE"
  health_check_grace_period_seconds = 60

  network_configuration {
    subnets          = aws_subnet.public[*].id
    security_groups  = [aws_security_group.api.id]
    assign_public_ip = true # to reach ECR, Bedrock and the Data API without a NAT Gateway
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "api"
    container_port   = local.api_port
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true # a new version that never turns healthy is rolled back automatically
  }

  depends_on = [aws_lb_listener.http]
}

# ---------- Ingest worker: a one-off task, run on demand ----------
resource "aws_ecs_task_definition" "ingest" {
  family                   = "${local.name}-ingest"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024 # PDFs and Word parsing need more room than the API
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.ingest_task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([{
    name      = "ingest"
    image     = "${aws_ecr_repository.svc["ingest"].repository_url}:${var.image_tag}"
    essential = true
    environment = [
      { name = "AWS_REGION", value = var.region },
      { name = "DOCS_BUCKET", value = aws_s3_bucket.docs.bucket },
      { name = "DB_CLUSTER_ARN", value = aws_rds_cluster.main.arn },
      { name = "DB_SECRET_ARN", value = aws_rds_cluster.main.master_user_secret[0].secret_arn },
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.ingest.name
        "awslogs-region"        = var.region
        "awslogs-stream-prefix" = "ingest"
      }
    }
  }])
}