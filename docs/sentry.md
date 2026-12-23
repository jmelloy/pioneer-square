# Sentry

Pioneer Square uses separate projects in the `jeffrey-melloy` organization:

- `pioneer-square-server`: FastAPI backend and its embedded Foreman.
- `pioneer-square-frontend`: Vue browser application.

Workers, the standalone Foreman proxy, and iOS are not instrumented by this setup.

## Local configuration

Monitoring is disabled unless the corresponding DSN is set. Retrieve DSNs using the personal
CLI login, excluding the unrelated Known platform token in the shell:

```sh
env -u SENTRY_TOKEN sentry dsn list jeffrey-melloy/pioneer-square-server
env -u SENTRY_TOKEN sentry dsn list jeffrey-melloy/pioneer-square-frontend
```

Set `SENTRY_DSN`, `SENTRY_ENVIRONMENT=development`, and optionally `SENTRY_RELEASE` in the
backend process environment. The backend also reads `.env` through python-dotenv. Do not enable
Sentry while running the general test suite: expected test failures must not become real issues.

Copy `frontend/.env.example` to `frontend/.env.local` and set the frontend DSN. Vite reads
`VITE_SENTRY_DSN`, `VITE_SENTRY_ENVIRONMENT`, and `VITE_SENTRY_RELEASE` at startup/build time;
restart Vite after changing them. Frontend DSNs are public ingestion addresses, not auth tokens.
Never put an auth token in a `VITE_` variable.

Tracing samples all development requests and 10% of production requests. Errors are not trace
sampled. Deployment wiring is prepared below; running containers and ECS have not been changed.

## Data handling

The SDK configuration disables automatic user identity, HTTP bodies, headers, cookies, query
values, frame locals, and AI prompt/response collection. Error messages and stack traces still
leave the app; do not embed secrets in exception messages. SDK filtering is not a guarantee
that arbitrary text is free of sensitive data.

Use the Sentry SDK's structured logger for deliberate, non-sensitive operational messages.
Existing Python and browser console logs are not automatically exported: they can contain
chat content, credentials, or OAuth callback URLs. Pinia state and Vue props are not exported.

Browser Replay masks text and inputs, blocks media, and excludes network bodies and custom
console/navigation/network events. It samples 10% of sessions and all sessions with errors.
Replay is omitted when the initial page has a query string or fragment because its initial
URL metadata cannot be scrubbed. Review masking before enabling it for production users.

## Trace grouping

HTTP service spans follow the FastAPI request boundary. Incoming browser trace headers can
join several service spans into the same distributed trace; this is expected.

Each executed Foreman turn now starts an independent `invoke_agent Foreman` trace:

```text
invoke_agent Foreman
├── Foreman model call (round 0)
│   └── automatically instrumented provider call, when supported
├── execute_tool <known tool name> (concurrent tools are siblings)
└── Foreman model call (round 1)
```

Filter agent roots by operation `gen_ai.invoke_agent`. Root span attributes and captured error
tags include `pioneer.guild_id`, and, when available, `pioneer.conversation_id` and
`pioneer.task_id`. The standard `gen_ai.conversation.id` attribute groups agent runs by
conversation. Each queued turn gets a separate trace; concurrent turns do not share their IDs.
Tool spans record only known tool names, IDs identifying the guild/conversation, and success
or failure. Prompts, arguments, outputs, and error-result text are not added to spans.

The turn boundary starts at `ForemanRun.execute`, after runner context assembly. Startup,
maintenance, and pre-turn context-loading spans can still appear separately; this does not
wrap every background job or change worker/proxy instrumentation. A model-call wrapper also
covers proxy-backed calls, but cannot expose the external proxy's internal provider spans.

## Verification

Local verification used the real `pioneer serve` entrypoint with an isolated, migrated database
and the real Vite app with a temporary Vue error button. Both errors, traces, and structured
startup logs arrived; the frontend error also has a received Replay. The temporary triggers,
servers, and verification database were removed afterward.

- [Backend test issue](https://jeffrey-melloy.sentry.io/issues/7914943873/): readable Python
  source context confirmed.
- [Frontend development test](https://jeffrey-melloy.sentry.io/issues/7914943897/): readable
  function/file names, without source context.
- [Frontend minified-build test](https://jeffrey-melloy.sentry.io/issues/7914959931/): uploaded
  source maps restored `src/App.vue`, `sentrySourceMapVerification`, and the original throwing
  source line. The upload token and `.map` files were absent from the public build output.

Automatic AI spans are configured without prompt/response capture. No paid model call was
made to verify them. Production deployment remains pending.

## Deployed verification: 2026-12-23

Read-only ECS and public-asset checks found:

- Backend task definition `pioneer-square-staging-backend:414` runs image release
  `389d6ba4757f98b4c3be4c7eeb416c01bac39887`, but lacks `SENTRY_DSN` and
  `SENTRY_ENVIRONMENT`. The original integration PR omitted the corresponding Terraform
  changes; this change adds them. Running backend telemetry remains disabled until deployment.
- The public frontend has the correct frontend project, `environment=staging`, and the same
  release SHA. Its deployment build successfully uploaded hidden source maps.
- Server telemetry queried for the preceding 24 hours was from local verification
  (`development`); the staging-only span query returned no data.

The ECS image/process environment was not inspected directly. Image-level release/version
settings are therefore inferred from the build rather than runtime-proven. After deployment,
verify a new backend task has all three Sentry variables and confirm staging backend spans.
These checks did not deploy or change any AWS resources.

## Production configuration

The GitHub Actions deploy workflow now reads these **repository variables**:

| Variable | Value |
| --- | --- |
| `SENTRY_DSN` | DSN for `pioneer-square-server` |
| `VITE_SENTRY_DSN` | DSN for `pioneer-square-frontend` |

Provision a **repository secret** named `SENTRY_AUTH_TOKEN` with source-map upload access to
`jeffrey-melloy`. Use a dedicated organization token, or a personal token with Project Read &
Write and Release Admin permissions. Do not use Known's `SENTRY_TOKEN`, and do not store the
short-lived CLI OAuth token in CI. Both repository DSN variables and the upload secret are
provisioned in `jmelloy/pioneer-square`. The deployed frontend build successfully used the
GitHub-stored upload token.

The backend runtime receives the server DSN through Terraform's optional `sentry_dsn` variable.
Its environment is the deployment name (`staging` for the existing live deployment), and its
release is the image commit SHA. The frontend build receives the same environment and commit
SHA plus its own DSN. The upload token is passed only to the backend image's frontend build
through a BuildKit secret mount, never through an image `ARG` or `ENV`.

With `SENTRY_AUTH_TOKEN`, the Vite plugin uploads hidden source maps to the fixed personal
organization/project and removes them from the output. It does not associate commits or
finalize releases. A failed upload fails the build. Without the token, builds still work,
but no maps are generated/uploaded and production source context will be unavailable.
Local `.env.local` files are excluded from Docker build contexts.

For Docker Compose, set both DSNs and the optional upload token in the root `.env` or shell;
set `PIONEER_VERSION` to the commit SHA before building. Compose forwards the server runtime
variables and frontend build arguments and mounts the upload token as a build secret. For a
manual frontend build, export `SENTRY_AUTH_TOKEN` and `VITE_SENTRY_RELEASE` in the build process.
The plugin does not read `SENTRY_TOKEN` or a token from frontend `.env.local`.

After an explicitly approved deployment, verify fresh errors in both deployed apps, including
frontend source context. No deployment, uptime monitor, or paid AI verification call is created
automatically. Python source frames do not require a JavaScript source-map upload.

References: [FastAPI](https://docs.sentry.io/platforms/python/integrations/fastapi/),
[Vue](https://docs.sentry.io/platforms/javascript/guides/vue/),
[Vite source maps](https://docs.sentry.io/platforms/javascript/guides/vue/sourcemaps/uploading/vite/).
