locals {
  api_port = 8000 # one source of truth for every link in the chain
}

resource "aws_lb" "api" {
  name               = "${local.name}-alb"
  load_balancer_type = "application"
  internal           = false
  security_groups    = [aws_security_group.alb.id]
  subnets            = aws_subnet.public[*].id
  idle_timeout       = 120 # room for an Aurora wake-up plus a Claude answer
}

resource "aws_lb_target_group" "api" {
  name                 = "${local.name}-api"
  port                 = local.api_port
  protocol             = "HTTP"
  target_type          = "ip" # Fargate tasks are reached by their own IP
  vpc_id               = aws_vpc.main.id
  deregistration_delay = 30 # finish in-flight requests 30 s before removing a task

  health_check {
    path                = "/health"
    matcher             = "200"
    interval            = 15
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.api.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }
}

output "alb_url" { value = "http://${aws_lb.api.dns_name}" }
output "alb_security_group_id" { value = aws_security_group.alb.id } # CI opens it to its runner during the eval
