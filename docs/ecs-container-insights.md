# ECS task CPU and memory metrics

Use **Container Insights with enhanced observability** for task-level metrics on
`eco`. The cluster's AWS account and Region must be confirmed before changing it.
This is an operations runbook, not confirmation that the live setting is enabled.
See [issue #1661](https://github.com/jmelloy/pioneer-square/issues/1661).

## Enable only the target cluster

Authenticate to the account that owns `eco` and set its confirmed Region. For an
AWS login profile, refresh an expired session with `aws login --profile <profile>`.

```bash
export AWS_PROFILE=<profile>
export AWS_REGION=<region>
aws sts get-caller-identity
aws ecs describe-clusters --clusters eco --include SETTINGS
```

Stop if the account is wrong, `clusters` is empty, or `failures` is nonempty. Record
the previous `containerInsights` value for rollback, then run:

```bash
aws ecs update-cluster-settings --cluster eco \
  --settings name=containerInsights,value=enhanced
aws ecs describe-clusters --clusters eco --include SETTINGS
```

Require `containerInsights=enhanced` in the response. `enabled` selects standard
Container Insights, not enhanced observability. Do not use `put-account-setting`
for this change: account defaults do not upgrade existing clusters and affect a
broader scope. Enhanced telemetry adds CloudWatch charges.

## Check task and agent support

```bash
aws ecs list-tasks --cluster eco --desired-status RUNNING
aws ecs describe-tasks --cluster eco --tasks <task-arn>
aws ecs describe-task-definition --task-definition <task-definition-arn>
aws ecs list-container-instances --cluster eco
# EC2 tasks only; use the IDs returned above:
aws ecs describe-container-instances --cluster eco \
  --container-instances <container-instance-arn>
```

Check running tasks' launch types, task CPU/memory reservations, and container
CPU/memory limits. On EC2, check agent connectivity and `versionInfo.agentVersion`;
AWS documents agent 1.29 or later for Container Insights. Prefer a current
ECS-optimized AMI. Inspect `/etc/ecs/ecs.config` on each host and ensure
`ECS_DISABLE_METRICS` is not `true`. Check the instance role's telemetry and
CloudWatch Logs permissions if collection fails. On Fargate the agent is managed
by AWS; do not add an EC2 agent or a telemetry sidecar to application tasks.

## Verify delivery, not just the setting

Keep at least one task running and allow time for telemetry to arrive:

```bash
aws logs describe-log-groups \
  --log-group-name-prefix /aws/ecs/containerinsights/eco/performance
aws logs tail /aws/ecs/containerinsights/eco/performance --since 15m
aws cloudwatch list-metrics --namespace ECS/ContainerInsights \
  --metric-name CpuUtilized --dimensions Name=ClusterName,Value=eco
aws cloudwatch list-metrics --namespace ECS/ContainerInsights \
  --metric-name MemoryUtilized --dimensions Name=ClusterName,Value=eco
```

Require metric dimension sets containing `TaskId`. For both CPU and memory, use
`get-metric-statistics` with **all** dimensions from one returned metric, a recent
UTC start/end window, `--period 60`, and `--statistics Average`. Require recent
nonempty datapoints; metric names or log group existence alone do not prove flow.
In CloudWatch → Insights → Container Insights, select ECS and `eco` in the same
Region, then confirm CPU and memory data for those tasks in a recent time range.
If the log group uses a customer-managed KMS key, check its CloudWatch Logs key
policy as well.

## Persist and roll back

In the IaC that actually owns `eco`, set the cluster's `containerInsights` setting
to `enhanced` (Terraform: `setting { name = "containerInsights", value = "enhanced" }`).
Review a plan against that cluster's state before applying. This repository's
`terraform/ecs.tf` instead names its cluster `${local.name_prefix}-cluster`; do not
assume it owns `eco`, rename it, or apply unrelated infrastructure to fix telemetry.

To roll back, run `update-cluster-settings` with the recorded previous value
(`disabled`, `enabled`, or `enhanced`) and restore that value in the owning IaC.

## AWS references

- [ECS Container Insights overview](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/cloudwatch-container-insights.html)
- [Cluster-level enhanced setting](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/ecs-account-settings.html#container-insights-setting-enhanced)
- [Setup and agent prerequisites](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/deploy-container-insights-ECS-cluster.html)
- [Enhanced metric names and dimensions](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Container-Insights-enhanced-observability-metrics-ECS.html)
