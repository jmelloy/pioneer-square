# Pioneer Square — Terraform (AWS)

Migrates the `docker-compose.yml` stack to AWS: VPC/ALB/ECS/ECR/RDS/S3/SSM, with ECS
services and one-off tasks on Fargate or an EC2 Auto Scaling Group capacity provider.
IAM policies grant the runtime roles S3 and Amazon Bedrock access.

## Architecture at a glance

| docker-compose service | ECS equivalent |
| --- | --- |
| `postgres` | RDS Postgres (`rds.tf`) — the DB stays managed and outside ECS capacity |
| `backend` | Fargate ECS service `*-backend`, fronted by the ALB (`ecs.tf`, `alb.tf`) |
| `foreman` | Runs inside the backend; no standalone ECS service or task definition |
| `worker` | On-demand Fargate tasks (Spot with On-Demand fallback) |
| `pgweb` (Metabase, `profiles: [tools]`) | Fargate Metabase ECS service (`metabase.tf`), fronted by the ALB; off by default and shut down nightly |
| `postgres-test` (`profiles: [test]`) | Not migrated; test-only |
| (backend's inline `alembic upgrade head`) | One-off Fargate `*-migrate` task definition, run at deploy time — see "Database migrations" below |

### ECS capacity provider

Backend and Metabase use On-Demand Fargate in public subnets with public IPs.
Their security groups accept inbound application traffic only from the ALB; the
public IPs provide outbound access, not direct public application access. Backend defaults to 256 CPU units / 512 MiB; Metabase uses 1024 CPU
units / 2048 MiB. Custom backend sizing must use a supported Fargate CPU/memory pair.

Deployment migrations use On-Demand Fargate (256 CPU units / 512 MiB, Linux ARM64)
with the same public subnets and task security group as backend. Public IPs support
image pulls and AWS API access without NAT; the task security group permits RDS
access over private VPC addresses. RDS stays in private subnets with no internet
default route and `publicly_accessible = false`.
The existing deploy role allows `ecs:RunTask` and passing both task roles to ECS;
Fargate needs no additional IAM grants.

The unused EC2 Auto Scaling Group capacity provider is retained (`ecs_capacity.tf`):

| Piece | Resource | Notes |
| --- | --- | --- |
| AMI | `data.aws_ssm_parameter.ecs_optimized_ami` | Latest ECS-optimized Amazon Linux 2023 AMI. |
| Capacity | `aws_autoscaling_group.ecs_capacity` + `aws_ecs_capacity_provider.asg` | ECS managed scaling adjusts the ASG between `ecs_capacity_min_size` and `ecs_capacity_max_size` as tasks are placed. |
| Bootstrap | `templates/ecs_capacity_user_data.sh.tpl` | Points the ECS agent at `aws_ecs_cluster.main`; no application container is started directly by user data. |
| Identity | `aws_iam_role.ecs_capacity` | EC2 trust policy with `AmazonEC2ContainerServiceforEC2Role` for ECS agent registration and `AmazonSSMManagedInstanceCore` for Session Manager access. |
| Networking | `aws_security_group.ecs_capacity` | Public-subnet hosts receive public IPs and have no inbound rules. |

The ECS cluster's default capacity provider strategy still points at this ASG, but no
deployed workload uses it. Deployment migrations use `ecs:RunTask --launch-type FARGATE`.
Backend and Metabase explicitly set `launch_type = "FARGATE"`, bypassing that default.
Workers explicitly select Fargate capacity providers (see below).

Sizing is controlled by `ecs_capacity_instance_type`, `ecs_capacity_min_size`,
`ecs_capacity_desired_capacity`, `ecs_capacity_max_size`, `ecs_capacity_target_capacity`,
and `ecs_capacity_root_volume_gib`. Minimum and initial desired capacity default to
zero, so unused EC2 capacity can scale to zero. Deployment migrations do not depend
on EC2 capacity. Existing foreman ECR images and CloudWatch logs are retained, but
CI no longer builds the standalone image. The next full apply removes the old
standalone service and deregisters its managed task definition. If it is running,
stop it before the NAT-removal checks; the embedded foreman handles subsequent turns.

**First Fargate rollout:** changing `launch_type` forces Terraform to replace the existing
backend and Metabase services. ECS cannot switch an ASG capacity provider to Fargate in
place. Review the plan for these replacements and expect a one-time backend interruption
while the same-named service is recreated. Later task-definition updates use normal rolling
deployments. Metabase is recreated with `metabase_desired_count` (off by default); its RDS
metadata is not deleted.

### NAT-free networking rollout

The ALB remains the public HTTPS/WebSocket entry point. Compute uses public IPs for
outbound internet access; RDS remains private. No NAT gateway or NAT Elastic IP is
provisioned. Each running public task/host has a public IPv4 charge.

For an existing deployment, use the two-phase apply in `deploy.yml`: move compute
first, wait for stable services, and let private-subnet one-off tasks finish before
full apply removes NAT. If existing EC2 hosts remain, drain them and replace them in
the public subnets before removal; changing ASG subnets does not move existing hosts.
Do not run a single full apply as the initial migration: NAT deletion could race
workload replacement. Validate backend health, worker dispatch, and a migration task
before deleting the gateway. Keep the old gateway until checks pass; after deletion,
rollback to private compute requires recreating NAT and its default routes first.

### IPv4 + IPv6 dual stack

The VPC receives an Amazon-provided IPv6 CIDR; public ALB/compute subnets get /64s,
automatic IPv6 assignment, and an IPv6 internet gateway route alongside IPv4. The
ALB serves both families; target groups stay IPv4, task ingress stays ALB-only,
and private RDS subnets are unchanged. This adds IPv6 reachability, not IPv4 cost
savings: public IPv4 addresses and their charges remain.

ECS requires the regional account setting `dualStackIPv6` enabled for the task
launching identity; it is already enabled in the live account and is not managed
here. Existing tasks need replacement (for example, a normal rolling deployment)
to receive IPv6 addresses; subnet changes do not retrofit running task ENIs.

External DNS (currently Linode) must CNAME the application hostname to the
`alb_dns_name` output, not pin ALB IP addresses. The CNAME lets DNS resolve both A
and AAAA records; Terraform does not manage this external record. After deployment
and DNS propagation, check the application hostname from a client with IPv6 access:

```bash
dig AAAA <application-hostname>
curl -4 -I https://<application-hostname>/
curl -6 -I -w '\nRemote IP: %{remote_ip}\n' https://<application-hostname>/
```

Confirm the remote IP is native IPv6, not an IPv4-mapped `::ffff:` address; a
mapped address does not prove IPv6 connectivity.

### Metabase manual start and nightly shutdown

Start or stop Metabase on demand (service names are also in `ecs_service_names`):

```bash
aws ecs update-service --cluster <cluster_name> --service <name_prefix>-metabase --desired-count 1
aws ecs update-service --cluster <cluster_name> --service <name_prefix>-metabase --desired-count 0
```

EventBridge Scheduler runs `ecs:UpdateService` with `DesiredCount = 0` every day at
**00:00 America/Los_Angeles** (`cron(0 0 * * ? *)`, no flexible window). The IANA timezone
tracks PST/PDT automatically: midnight is 08:00 UTC in winter and 07:00 UTC in summer.
Scheduler has minute-level precision; ECS then drains/stops the tasks. Setting the desired
count to zero is harmless if already off and prevents ECS from restarting stopped tasks.
The scheduler role can update only this Metabase service. Failed calls get up to three
retries within one hour, not the next daytime session.

Startup stays manual: this is a nightly cutoff, not an overnight lockout. A service started
after the cutoff stays up until the next midnight (or a manual stop). Terraform ignores
`desired_count` changes so subsequent deploys do not undo manual or scheduled toggles.
The ALB, RDS, and EC2 capacity are not stopped by this schedule.

### Infrastructure checks

These checks need no AWS credentials or live state. Mocked tests require Terraform >= 1.7:

```bash
terraform init -backend=false
terraform fmt -check -recursive
terraform validate
terraform test
```

The mocked test checks Fargate compatibility, default task sizes, migration launch/network
settings and role wiring, the DST-aware schedule, the scale-to-zero target, and the
scheduler's service-scoped permissions.

### On-demand worker dispatch (Fargate Spot)

In docker-compose, the `backend` container spawns one `worker` container per spawn request
via the Docker socket. In AWS, the backend dispatches workers with `ecs:RunTask` instead:
`backend/worker_runtime.py` switches to ECS mode when `ECS_CLUSTER_NAME` and
`ECS_WORKER_TASK_DEFINITION` are set. Terraform also injects
`ECS_WORKER_CAPACITY_PROVIDER` (`FARGATE_SPOT`), `ECS_WORKER_FALLBACK_CAPACITY_PROVIDER`
(`FARGATE`), `ECS_WORKER_SUBNETS` (public subnets), `ECS_WORKER_ASSIGN_PUBLIC_IP=true`, and
`ECS_WORKER_SECURITY_GROUPS`. Spawned workers run as
Fargate tasks (2 vCPU / 8 GB by default) on Spot; if RunTask places no task on Spot the
backend retries on On-Demand Fargate.

Spawned worker tasks connect back to the backend through the ALB (`WORKER_BACKEND_URL`) and
carry per-spawn configuration as container env overrides. Credentials are fetched per guild
from the backend after startup rather than baked into the task definition. The backend's
idle reaper (`backend/worker_lifecycle.py`, `PIONEER_WORKER_IDLE_TIMEOUT`, default 30 min)
stops spawned workers after inactivity.

### Database migrations

In docker-compose the backend container runs `alembic upgrade head` inline before
`pioneer serve`. On ECS that would couple schema upgrades to backend startup, forcing the
old task down before the new one could safely come up. Instead, `ecs.tf` registers a
dedicated `*-migrate` task definition (backend image, `alembic upgrade head` only,
`DATABASE_URL` as its single secret) with no service, and the backend container command is
a plain `pioneer serve`.

At deploy time, `deploy.yml`'s `migrate` job registers the migrate task definition at the
new image tag (a `-target`ed apply that leaves the services and EC2 capacity untouched),
runs it via `ecs:RunTask` on Fargate platform 1.4.0 (ARM64 support), streams its CloudWatch output into
the job log, and fails the deploy if the
task exits non-zero — the services only roll after the schema is at `head`. Because the
backend no longer migrates at startup, ECS's default rolling deployment (min healthy 100% /
max 200%) brings the new backend up alongside the old one and tears the old one down only
once the new one passes health checks.

Running a migration out-of-band (without deploying) is the same call the workflow makes:

```bash
aws ecs run-task --cluster <cluster_name> \
  --task-definition <name_prefix>-migrate \
  --launch-type FARGATE --platform-version 1.4.0 \
  --network-configuration "awsvpcConfiguration={subnets=[<public_subnet_ids>],securityGroups=[<ecs_tasks_security_group_id>],assignPublicIp=ENABLED}"
```

(all values available as Terraform outputs).

## Prerequisites

- Terraform >= 1.6 (native S3 state locking via `use_lockfile` needs >= 1.10 — see "Backend
  setup" for the fallback on older versions).
- AWS CLI configured with credentials that can create the resources below (or use the
  GitHub Actions OIDC role this module creates — see "CI/CD").
- An AWS account with **Bedrock model access enabled** for whichever model families the
  foreman will call (Anthropic Claude, Amazon Nova, etc.) — this is a per-account,
  per-model-family console setting (Bedrock console → **Model access**) and is **not**
  something Terraform/IAM can enable. The IAM policy in `iam.tf` only grants the API
  permissions; it does not grant model access itself.
- Docker, for building the two deployed images (`backend`, `worker`) — see the
  repo's root `Dockerfile` and its `--target` build args.

## Backend setup

Terraform state is stored in S3 (`main.tf`'s `backend "s3"` block). Backend blocks can't
reference variables, so bootstrap the bucket once, out of band, before the first `init`:

```bash
aws s3api create-bucket --bucket <your-tfstate-bucket> --region <your-region>
aws s3api put-bucket-versioning --bucket <your-tfstate-bucket> \
  --versioning-configuration Status=Enabled
aws s3api put-bucket-encryption --bucket <your-tfstate-bucket> \
  --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
```

Then fill in `terraform/main.tf`'s `backend "s3"` block (`bucket`, `region`) — or pass them
at init time instead of editing the file:

```bash
terraform init \
  -backend-config="bucket=<your-tfstate-bucket>" \
  -backend-config="region=<your-region>"
```

`use_lockfile = true` uses Terraform's native S3 state locking (Terraform >= 1.10, no
DynamoDB table needed). On older Terraform, delete that line, create a DynamoDB table, and
uncomment `dynamodb_table` in the same block:

```bash
aws dynamodb create-table \
  --table-name <your-tfstate-bucket>-locks \
  --attribute-definitions AttributeName=LockID,AttributeType=S \
  --key-schema AttributeName=LockID,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST
```

## First-time apply

1. Copy the variables you need to override into a `terraform.tfvars` (everything has a
   default — see `variables.tf` — but the secret variables default to the placeholder
   `"CHANGE_ME_IN_SSM"` and should be set to real values before the first apply so the
   initial SSM parameter values aren't garbage):

   ```hcl
   aws_region   = "us-east-1"
   environment  = "staging"
   domain_name  = "pioneer-square.example.com"
   frontend_url = "https://pioneer-square.example.com"

   db_password             = "..."
   github_client_id        = "..."
   github_client_secret    = "..."
   github_token            = "..."
   anthropic_api_key       = "..."
   claude_code_oauth_token = "..."
   pioneer_foreman_key     = "..."
   pioneer_ci_key          = "..."
   discord_bot_token       = "..."   # optional, leave "" to disable Discord
   ```

   Never commit `terraform.tfvars` with real secrets in it — see "Secrets" below for the
   longer-term approach.

2. `terraform init` (see "Backend setup"), then `terraform plan -out plan.tfplan` and review
   it, then `terraform apply plan.tfplan`.

3. First apply creates ECR repos but no images exist yet, so the ECS services will fail to
   start (`CannotPullContainerError`) until you build and push at least one image per
   service:

   ```bash
   aws ecr get-login-password --region <region> | \
     docker login --username AWS --password-stdin <account-id>.dkr.ecr.<region>.amazonaws.com

   for target in backend worker; do
     docker build --target "$target" -t "<account-id>.dkr.ecr.<region>.amazonaws.com/pioneer-square-staging/$target:latest" .
     docker push "<account-id>.dkr.ecr.<region>.amazonaws.com/pioneer-square-staging/$target:latest"
   done
   ```

   Then force a new deployment so the services pick up the images:

   ```bash
   aws ecs update-service --cluster pioneer-square-staging-cluster \
     --service pioneer-square-staging-backend --force-new-deployment
   ```

4. Point `var.domain_name`'s DNS record at the `alb_dns_name` output (or set
   `var.route53_zone_id` so Terraform manages the ACM validation + you manage the apex
   record yourself — this module does not create the domain's A/ALIAS record).

## Updating a service image

Manually:

```bash
docker build --target backend -t <ecr_repo_url>:<tag> .
docker push <ecr_repo_url>:<tag>
aws ecs update-service --cluster <cluster_name> --service <service_name> --force-new-deployment
```

Via CI: push to `main` (or a `release/**` branch) and `.github/workflows/deploy.yml` builds,
pushes, and updates the ECS service task definition with the new image digest automatically
— see "CI/CD" below.

The `backend_container_port`, `backend_cpu`/`memory`, etc. variables (see `variables.tf`)
resize tasks; `terraform apply` after changing them.

## Secrets

Every sensitive docker-compose env var is stored as an SSM `SecureString` parameter under
`/pioneer-square/<environment>/...` (`ssm.tf`), and referenced by ECS task definitions via
their `secrets` block — never as plaintext `environment` entries. Each parameter has
`lifecycle { ignore_changes = [value] }`, so:

- Terraform sets the **initial** value from the matching Terraform variable.
- Rotating a secret afterward should go through `aws ssm put-parameter --overwrite` (or the
  console) directly — **not** by changing the Terraform variable and re-applying, since
  Terraform will no longer touch `value` once the parameter exists.

```bash
aws ssm put-parameter --name /pioneer-square/staging/anthropic_api_key \
  --type SecureString --value "sk-ant-..." --overwrite
```

### Apple push notifications

Before enabling `apns_enabled`, create these `SecureString` parameters under
`/<project_name>/<environment>/` in the deployment region. The checked-in `terraform.tfvars`
enables them for the hosted backend. Set `apns_enabled = false` for deployments without keys.

| Parameter | Value |
| --- | --- |
| `apns_key_p8` | Full Apple signing key PEM, preserving newlines |
| `apns_key_id` | Apple key ID |
| `apns_team_id` | Signing team ID |
| `apns_bundle_id` | Installed app's bundle identifier (APNs topic) |

`terraform.tfvars` sets `apns_use_sandbox = false` for TestFlight and App Store builds.
ECS sets `APNS_USE_SANDBOX=0` directly, ignoring the old SSM parameter. For development
builds, set the variable to `true` and use a sandbox-compatible key.

The four credentials are managed outside Terraform. ECS resolves the ARNs at backend startup;
missing parameters prevent the new task from starting. After rotation, redeploy the backend.
The backend supports one APNs environment and topic at a time. Keep the original `.p8` secure
and never paste it into Terraform variables, command arguments, or Git.

## Bedrock

`iam.tf` grants the ECS task role `bedrock:InvokeModel`, `bedrock:InvokeModelWithResponseStream`,
and `bedrock:ListFoundationModels`, scoped to `arn:aws:bedrock:*::foundation-model/*` plus
this account's cross-region inference profiles
(`arn:aws:bedrock:*:<account-id>:inference-profile/*` — the ARN shape `FOREMAN_BEDROCK_MODEL`
expects). **This is necessary but not sufficient**: each model family (Anthropic, Amazon
Nova, etc.) also requires access to be enabled per-account in the Bedrock console under
**Model access** before `InvokeModel` calls to that family succeed.

### Bedrock in another AWS account (assume a role, no API key)

Set `bedrock_role_arn` to an IAM role in the account that owns the Bedrock models. Its trust
policy must allow this deployment's ECS task role (`terraform output ecs_task_role_arn`) to
`sts:AssumeRole`. Terraform then grants the task role `sts:AssumeRole` on it and passes
`BEDROCK_ROLE_ARN` to the backend and worker. Bedrock calls only (S3 and ECS keep
the task role) then sign with the role's temporary credentials, refreshed before they expire,
so there is no key to rotate:

- **Backend's embedded foreman** (`backend/foreman/bedrock_role.py`): assumed in memory, nothing
  written to disk, one session per role and region. Covers the foreman's Converse, Messages
  and Responses paths and the model catalog.
- **Worker CLIs** (`worker/pioneer_worker/bedrock_role.py`): `claude` and `pi` only speak the
  AWS SDK credential chain, so each role gets a private, worker-owned config file
  (`credential_source = EcsContainer`), passed to that tool's subprocess only.

**Per guild.** A guild can set its own `BEDROCK_ROLE_ARN` in its env vars, exactly like
`AWS_BEARER_TOKEN_BEDROCK`. Sessions and clients are keyed on the role ARN, so two guilds on
two roles never share credentials. The task role can only assume what its IAM policy names:
`bedrock_role_arn` here, so add any other guild's role to that policy too.

**Standalone foreman proxy (outside Terraform).** If run separately, it reads
`BEDROCK_ROLE_ARN` from its own process environment and needs base AWS credentials
the SDK can find to assume it from.

Switching from an API key:

1. Set `bedrock_role_arn`, and point `foreman_bedrock_model` at a model or inference profile
   in the role's account.
2. `terraform apply`. The backend task stops receiving `AWS_BEARER_TOKEN_BEDROCK`.
3. Remove any `AWS_BEARER_TOKEN_BEDROCK` or `AWS_PROFILE` from the guild's env vars and
   per-tool env vars: an explicit token, keys or profile still outrank the role.

## CI/CD

### `deploy.yml`

Triggered on push to `main` (or manually via `workflow_dispatch`). Three stages:

1. **build** (one job per deployed image, backend/worker): assumes the
   `github_actions_deploy_role_arn` role via OIDC, logs in to ECR, and builds/pushes
   the image tagged with the commit SHA (also stamped into the image as `PIONEER_VERSION`).
2. **migrate**: registers the `*-migrate` task definition at the new image tag
   (`terraform apply -target=aws_ecs_task_definition.migrate`, services untouched), runs it
   as a one-off Fargate task in public subnets with the task security group and a public IP,
   and fails the deploy if `alembic upgrade head` exits non-zero
   — see "Database migrations" above.
3. **apply**: `terraform init`, targeted compute rollout, wait for stable services and
   check that no private-subnet tasks remain, then full
   `terraform apply -auto-approve -var container_image_tag=<sha>`. This keeps the old
   NAT gateway available during the public-subnet transition.
   Terraform is the single source of truth for the running task definitions — it renders
   env (subnets, security groups, config) **and** the image tag into one revision and rolls
   the services. There is no separate `amazon-ecs-deploy-task-definition` step and the
   services no longer set `ignore_changes = [task_definition]`; config changes in
   `ecs.tf` now reach the running services on the next push.

Single tfstate today, so this deploys `staging` only. To add `prod`, give it its own state
(workspace or backend key) and select it in the `apply` job before wiring a `release/**`
trigger. The `apply` job has no GitHub `environment:` approval gate because that would
change the OIDC subject claim to `environment:<name>`, which `var.github_oidc_allowed_refs`
doesn't permit — to add one, also add `"environment:terraform-apply"` to that list.

### Required GitHub configuration

**Repository secrets/variables** (Settings → Secrets and variables → Actions):

| Name | Purpose |
| --- | --- |
| `AWS_DEPLOY_ROLE_ARN` | The `github_actions_deploy_role_arn` Terraform output — the OIDC role the deploy workflow assumes. |
| `AWS_REGION` | Region to operate in (matches `var.aws_region`). |

(The tfstate bucket/region are hardcoded in `main.tf`'s `backend "s3"` block, so `deploy.yml` runs a bare `terraform init` — no `TF_STATE_BUCKET` secret needed. If you fork to another account, edit that block.)

No `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` are used — the workflow authenticates via
OIDC (`aws-actions/configure-aws-credentials` + `role-to-assume`), which is why `iam.tf`
creates an `aws_iam_openid_connect_provider` for `token.actions.githubusercontent.com` plus
a role trusting it, scoped to `var.github_repository` and `var.github_oidc_allowed_refs`.

If your account already has a `token.actions.githubusercontent.com` OIDC provider from
another stack (only one can exist per account), set `var.github_oidc_provider_arn` to its
ARN instead of letting this module create a duplicate.
