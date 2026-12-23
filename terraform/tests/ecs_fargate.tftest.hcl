# Mocked apply exercises the resource graph without AWS credentials or changes.
mock_provider "aws" {
  mock_resource "aws_vpc" {
    defaults = { ipv6_cidr_block = "2600:1f18:1234:5600::/56" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/test" }
  }
  mock_resource "aws_lb" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/test/123" }
  }
  mock_resource "aws_lb_target_group" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:targetgroup/test/123" }
  }
  mock_resource "aws_lb_listener" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:listener/app/test/123/456" }
  }
  mock_resource "aws_acm_certificate" {
    defaults = { arn = "arn:aws:acm:us-east-1:123456789012:certificate/test" }
  }
  mock_resource "aws_autoscaling_group" {
    defaults = { arn = "arn:aws:autoscaling:us-east-1:123456789012:autoScalingGroup:123:autoScalingGroupName/test" }
  }
  mock_resource "aws_launch_template" {
    defaults = { id = "lt-1234567890abcdef0" }
  }
  mock_resource "aws_ecs_cluster" {
    defaults = { arn = "arn:aws:ecs:us-east-1:123456789012:cluster/test" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
  mock_data "aws_availability_zones" {
    defaults = { names = ["us-east-1a", "us-east-1b"] }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_region" {
    defaults = { name = "us-east-1" }
  }
}
mock_provider "tls" {}
mock_provider "random" {}

variables {
  container_image_tag      = "test"
  domain_name              = "example.com"
  acm_certificate_arn      = "arn:aws:acm:us-east-1:123456789012:certificate/test"
  github_oidc_provider_arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com"
}

run "without_apns" {
  command = plan
  variables {
    apns_enabled = false
  }
  assert {
    condition     = length(local.apns_secrets) == 0
    error_message = "Deployments without APNs must not require Apple credentials."
  }
}

run "fargate_and_midnight_shutdown" {
  command = apply
  variables {
    apns_enabled = true
    sentry_dsn   = "https://public@example.invalid/1"
  }

  assert {
    condition = (
      { for e in jsondecode(aws_ecs_task_definition.backend.container_definitions)[0].environment : e.name => e.value if startswith(e.name, "SENTRY_") } == {
        SENTRY_DSN         = var.sentry_dsn
        SENTRY_ENVIRONMENT = var.environment
        SENTRY_RELEASE     = var.container_image_tag
      } &&
      !strcontains(aws_ecs_task_definition.backend.container_definitions, "SENTRY_AUTH_TOKEN")
    )
    error_message = "The backend must receive its Sentry DSN, deployment environment, and image release, but never the build upload token."
  }

  assert {
    condition = (
      [for e in jsondecode(aws_ecs_task_definition.backend.container_definitions)[0].environment : e.value if e.name == "APNS_USE_SANDBOX"] == ["0"] &&
      !contains(jsondecode(aws_ecs_task_definition.backend.container_definitions)[0].secrets[*].name, "APNS_USE_SANDBOX")
    )
    error_message = "The hosted backend must use production APNs without an SSM override."
  }

  assert {
    condition = alltrue([
      for key in ["APNS_KEY_P8", "APNS_KEY_ID", "APNS_TEAM_ID", "APNS_BUNDLE_ID"] :
      { for s in jsondecode(aws_ecs_task_definition.backend.container_definitions)[0].secrets : s.name => s.valueFrom }[key] == "arn:aws:ssm:us-east-1:123456789012:parameter/pioneer-square/staging/${lower(key)}"
    ]) && !strcontains(aws_ecs_task_definition.worker.container_definitions, "APNS_") && !strcontains(aws_ecs_task_definition.migrate.container_definitions, "APNS_")
    error_message = "Only the backend should receive APNs parameters from SSM."
  }

  assert {
    condition = (
      aws_vpc.main.assign_generated_ipv6_cidr_block &&
      aws_vpc.main.cidr_block == var.vpc_cidr &&
      alltrue([for i, subnet in aws_subnet.public :
        subnet.ipv6_cidr_block == cidrsubnet("2600:1f18:1234:5600::/56", 8, i) &&
        subnet.assign_ipv6_address_on_creation &&
        subnet.cidr_block == cidrsubnet(var.vpc_cidr, 4, i) &&
        subnet.map_public_ip_on_launch
      ]) &&
      length(aws_route_table.public.route) == 2 &&
      anytrue([for route in aws_route_table.public.route :
        route.cidr_block == "0.0.0.0/0" && route.gateway_id == aws_internet_gateway.main.id
      ]) &&
      anytrue([for route in aws_route_table.public.route :
        route.ipv6_cidr_block == "::/0" && route.gateway_id == aws_internet_gateway.main.id
      ])
    )
    error_message = "Public subnets must retain IPv4 and gain distinct /64 IPv6 ranges, automatic IPv6 assignment, and both internet gateway default routes."
  }

  assert {
    condition = (
      aws_lb.main.ip_address_type == "dualstack" &&
      aws_lb_target_group.backend.ip_address_type == "ipv4" &&
      aws_lb_target_group.metabase.ip_address_type == "ipv4" &&
      length(aws_security_group.alb.ingress) == 2 &&
      toset([for rule in aws_security_group.alb.ingress : rule.from_port]) == toset([80, 443]) &&
      alltrue([for rule in aws_security_group.alb.ingress :
        rule.from_port == rule.to_port && rule.protocol == "tcp" &&
        toset(rule.cidr_blocks) == toset(["0.0.0.0/0"]) &&
        toset(rule.ipv6_cidr_blocks) == toset(["::/0"])
      ]) &&
      alltrue([for sg in [aws_security_group.alb, aws_security_group.ecs_tasks] :
        length(sg.egress) == 1 && alltrue([for rule in sg.egress :
          rule.protocol == "-1" && rule.from_port == 0 && rule.to_port == 0 &&
          toset(rule.cidr_blocks) == toset(["0.0.0.0/0"]) &&
          toset(rule.ipv6_cidr_blocks) == toset(["::/0"])
        ])
      ])
    )
    error_message = "The ALB must accept HTTP/HTTPS over IPv4 and IPv6 with IPv4 targets, and ALB/shared task egress must allow both address families."
  }

  assert {
    condition     = contains(aws_ecs_cluster.main.setting, { name = "containerInsights", value = "enhanced" })
    error_message = "The cluster must enable enhanced Container Insights for task-level CPU and memory metrics (#1661)."
  }

  assert {
    condition = (
      aws_autoscaling_group.ecs_capacity.min_size == 0 &&
      aws_autoscaling_group.ecs_capacity.desired_capacity == 0 &&
      aws_autoscaling_group.ecs_capacity.max_size == 4 &&
      !aws_autoscaling_group.ecs_capacity.protect_from_scale_in
    )
    error_message = "Unused EC2 capacity must default to zero without scale-in protection."
  }

  assert {
    condition = (
      aws_ecs_service.backend.network_configuration[0].subnets == toset(aws_subnet.public[*].id) &&
      aws_ecs_service.backend.network_configuration[0].assign_public_ip &&
      aws_ecs_service.metabase.network_configuration[0].subnets == toset(aws_subnet.public[*].id) &&
      aws_ecs_service.metabase.network_configuration[0].assign_public_ip &&
      { for env in jsondecode(aws_ecs_task_definition.backend.container_definitions)[0].environment : env.name => env.value }["ECS_WORKER_SUBNETS"] == join(",", aws_subnet.public[*].id) &&
      { for env in jsondecode(aws_ecs_task_definition.backend.container_definitions)[0].environment : env.name => env.value }["ECS_WORKER_ASSIGN_PUBLIC_IP"] == "true"
    )
    error_message = "Fargate services and dispatched workers must use public subnets and public IPs for NAT-free egress."
  }

  assert {
    condition = (
      toset(aws_autoscaling_group.ecs_capacity.vpc_zone_identifier) == toset(aws_subnet.public[*].id) &&
      alltrue([for subnet in aws_subnet.public : subnet.map_public_ip_on_launch]) &&
      length(aws_security_group.ecs_capacity.ingress) == 0
    )
    error_message = "Retained EC2 capacity must use public subnets with no inbound access."
  }

  assert {
    condition = (
      !strcontains(file("${path.module}/vpc.tf"), "aws_nat_gateway") &&
      !strcontains(file("${path.module}/vpc.tf"), "aws_eip") &&
      alltrue([for rt in aws_route_table.private : length(rt.route) == 0]) &&
      alltrue([for i, subnet in aws_subnet.private :
        subnet.cidr_block == cidrsubnet(var.vpc_cidr, 4, i + var.az_count) &&
        !coalesce(subnet.assign_ipv6_address_on_creation, false) &&
        coalesce(subnet.ipv6_cidr_block, "none") == "none"
      ]) &&
      aws_db_subnet_group.main.subnet_ids == toset(aws_subnet.private[*].id) &&
      !aws_db_instance.postgres.publicly_accessible &&
      length(aws_security_group.ecs_tasks.ingress) == 1 &&
      alltrue([for rule in aws_security_group.ecs_tasks.ingress :
        rule.security_groups == toset([aws_security_group.alb.id]) &&
        length(coalesce(rule.cidr_blocks, [])) == 0 && length(coalesce(rule.ipv6_cidr_blocks, [])) == 0 &&
        rule.from_port == var.backend_container_port && rule.to_port == var.backend_container_port
      ]) &&
      alltrue([for rule in aws_security_group.metabase.ingress :
        rule.security_groups == toset([aws_security_group.alb.id]) &&
        length(coalesce(rule.cidr_blocks, [])) == 0 && length(coalesce(rule.ipv6_cidr_blocks, [])) == 0
      ]) &&
      alltrue([for rule in aws_security_group.rds.ingress :
        contains(rule.security_groups, aws_security_group.ecs_tasks.id) &&
        length(coalesce(rule.cidr_blocks, [])) == 0 && length(coalesce(rule.ipv6_cidr_blocks, [])) == 0
      ])
    )
    error_message = "NAT resources and private internet routes must be absent, RDS must remain private, and public tasks must accept inbound traffic only from the ALB."
  }

  assert {
    condition = (
      aws_ecs_task_definition.backend.requires_compatibilities == toset(["FARGATE"]) &&
      aws_ecs_task_definition.metabase.requires_compatibilities == toset(["FARGATE"]) &&
      aws_ecs_task_definition.migrate.requires_compatibilities == toset(["FARGATE"]) &&
      aws_ecs_service.backend.launch_type == "FARGATE" &&
      aws_ecs_service.metabase.launch_type == "FARGATE" &&
      length(aws_ecs_service.backend.ordered_placement_strategy) == 0 &&
      length(aws_ecs_service.metabase.ordered_placement_strategy) == 0
    )
    error_message = "Backend, Metabase, and migrations must use Fargate without EC2 placement strategies."
  }

  assert {
    condition = (
      aws_ecs_task_definition.backend.cpu == "256" &&
      aws_ecs_task_definition.backend.memory == "512" &&
      aws_ecs_task_definition.metabase.cpu == "1024" &&
      aws_ecs_task_definition.metabase.memory == "2048" &&
      aws_ecs_task_definition.migrate.cpu == "256" &&
      aws_ecs_task_definition.migrate.memory == "512"
    )
    error_message = "Default task sizes must be valid Fargate CPU/memory pairs."
  }

  assert {
    condition = (
      aws_ecs_task_definition.migrate.network_mode == "awsvpc" &&
      aws_ecs_task_definition.migrate.runtime_platform[0].cpu_architecture == "ARM64" &&
      aws_ecs_task_definition.migrate.execution_role_arn == aws_iam_role.ecs_task_execution.arn &&
      aws_ecs_task_definition.migrate.task_role_arn == aws_iam_role.ecs_task.arn &&
      anytrue([for statement in data.aws_iam_policy_document.github_actions_deploy.statement :
        contains(statement.actions, "ecs:RunTask")
      ]) &&
      anytrue([for statement in data.aws_iam_policy_document.github_actions_deploy.statement :
        contains(statement.actions, "iam:PassRole") &&
        contains(statement.resources, aws_ecs_task_definition.migrate.execution_role_arn) &&
        contains(statement.resources, aws_ecs_task_definition.migrate.task_role_arn)
      ])
    )
    error_message = "ARM64 migrations must use awsvpc and task roles the deploy role can pass to RunTask."
  }

  assert {
    condition = (
      strcontains(file("${path.module}/../.github/workflows/deploy.yml"), "--launch-type FARGATE") &&
      strcontains(file("${path.module}/../.github/workflows/deploy.yml"), "--platform-version 1.4.0") &&
      strcontains(file("${path.module}/../.github/workflows/deploy.yml"), "SUBNETS=$(terraform output -json public_subnet_ids") &&
      strcontains(file("${path.module}/../.github/workflows/deploy.yml"), "SG=$(terraform output -raw ecs_tasks_security_group_id)") &&
      strcontains(file("${path.module}/../.github/workflows/deploy.yml"), "awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$SG],assignPublicIp=ENABLED}") &&
      !strcontains(file("${path.module}/../.github/workflows/deploy.yml"), "--capacity-provider-strategy") &&
      !strcontains(file("${path.module}/../.github/workflows/deploy.yml"), "--placement-strategy") &&
      !strcontains(file("${path.module}/../.github/workflows/deploy.yml"), "list-container-instances") &&
      !strcontains(file("${path.module}/../.github/workflows/deploy.yml"), "-target=aws_autoscaling_group.ecs_capacity") &&
      !strcontains(file("${path.module}/../.github/workflows/deploy.yml"), "-target=aws_launch_template.ecs_capacity")
    )
    error_message = "Deployment must launch Fargate migrations with public IPs and the task security group, without EC2 capacity dependencies."
  }

  assert {
    condition = (
      aws_scheduler_schedule.metabase_shutdown.schedule_expression == "cron(0 0 * * ? *)" &&
      aws_scheduler_schedule.metabase_shutdown.schedule_expression_timezone == "America/Los_Angeles" &&
      aws_scheduler_schedule.metabase_shutdown.flexible_time_window[0].mode == "OFF" &&
      aws_scheduler_schedule.metabase_shutdown.target[0].retry_policy[0].maximum_event_age_in_seconds == 3600 &&
      aws_scheduler_schedule.metabase_shutdown.target[0].retry_policy[0].maximum_retry_attempts == 3 &&
      aws_scheduler_schedule.metabase_shutdown.target[0].arn == "arn:aws:scheduler:::aws-sdk:ecs:updateService" &&
      aws_scheduler_schedule.metabase_shutdown.target[0].role_arn == aws_iam_role.metabase_shutdown.arn &&
      jsondecode(aws_scheduler_schedule.metabase_shutdown.target[0].input) == {
        Cluster      = aws_ecs_cluster.main.arn
        Service      = aws_ecs_service.metabase.name
        DesiredCount = 0
      }
    )
    error_message = "Shutdown must set only Metabase's desired count to zero at DST-aware Pacific midnight."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role.metabase_shutdown.assume_role_policy).Statement[0].Principal.Service == "scheduler.amazonaws.com" &&
      jsondecode(aws_iam_role.metabase_shutdown.assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceAccount"] == "123456789012" &&
      jsondecode(aws_iam_role.metabase_shutdown.assume_role_policy).Statement[0].Condition.ArnEquals["aws:SourceArn"] == "arn:aws:scheduler:us-east-1:123456789012:schedule-group/default"
    )
    error_message = "Only Scheduler in this account and schedule group may assume the shutdown role."
  }

  assert {
    condition = jsondecode(aws_iam_role_policy.metabase_shutdown.policy).Statement == [{
      Effect   = "Allow"
      Action   = "ecs:UpdateService"
      Resource = aws_ecs_service.metabase.id
    }]
    error_message = "Scheduler permissions must be scoped to updating the Metabase service only."
  }

  assert {
    condition = (
      aws_ecs_service.metabase.desired_count == 0 &&
      !contains(keys(output.ecs_service_names), "foreman") &&
      !strcontains(file("${path.module}/ecs.tf"), "resource \"aws_ecs_task_definition\" \"foreman\"") &&
      !strcontains(file("${path.module}/ecs.tf"), "resource \"aws_ecs_service\" \"foreman\"")
    )
    error_message = "Metabase must remain off by default; standalone foreman service and task definitions must be absent."
  }
}
