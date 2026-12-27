# Web Bot Auth on authenticated HTTP endpoints

Issue #1807 adds **optional supplemental** Web Bot Auth (WBA). Existing Bearer
credentials still establish the user/worker principal, guild membership, roles,
and task ownership. A WBA URL, key, or domain never grants application access.
Unsigned requests keep their existing behavior. No credential migration is needed.

## Protocol and receiver policy

The implementation follows
[draft-ietf-webbotauth-httpsig-protocol-01](https://www.ietf.org/archive/id/draft-ietf-webbotauth-httpsig-protocol-01.html),
using RFC 9421 HTTP Message Signatures. This is an Internet-Draft, not a published
WBA RFC. Sections 4.1 and 4.6 explicitly leave application authorization outside
WBA's scope.

Send the normal `Authorization: Bearer ...` header together with:

- `Signature-Input` with tag `web-bot-auth`, integer `created` and `expires`, and
  `keyid` equal to the RFC 7638 SHA-256 JWK thumbprint;
- `Signature` containing the corresponding signature;
- `Signature-Agent`, a Structured Fields dictionary whose member for the signature
  label contains the HTTPS JWKS URL, for example `sig1="https://bot.example/keys"`.

The receiver requires coverage of `@method`, `@target-uri`, `authorization`, and
`"signature-agent";key="sig1"` (substitute the actual label). If `Content-Type` is
present, cover it too. Nonempty bodies require a covered `Content-Digest`, checked
against the exact received bytes. A covered digest of an empty body is also valid.
These are application requirements beyond WBA's minimum authority-only coverage;
they prevent moving signatures between guild URLs, credentials, methods, or bodies.

One WBA signature is accepted per request; other signature tags may coexist.
Supported asymmetric algorithms are Ed25519, ECDSA P-256/SHA-256,
ECDSA P-384/SHA-384, RSA-PSS/SHA-512, and RSA-v1.5/SHA-256 (RSA keys at least
2048–8192 bits, with at most 32-bit exponents). Algorithm metadata, when supplied, must match the key. RSA must identify
the algorithm in Signature-Input or JWK metadata. Shared HMAC is never accepted.
Signatures have a positive lifetime of at most 24 hours, with five seconds of clock
skew. Expiry is checked again after discovery and signature verification. There is
no one-use nonce store: identical signed requests can be replayed
until expiry. Use short lifetimes; WBA does not replace TLS, Bearer security, or
application idempotency.

## Generic key discovery, not DNSid authorization

The signed `Signature-Agent` URL is fetched directly over HTTPS on every request.
There is no DNSid identity lookup, DNSid configuration, allowlist, or key-to-account
mapping. Ordinary HTTPS JWKS paths and ordinary JWK `kid` values work: key selection
uses the computed thumbprint, not `kid`. For the reserved
`/.well-known/http-message-signatures-directory` path, the draft requires
`application/http-message-signatures-directory+json` and thumbprint `kid` values
when `kid` is present. Directory self-signatures are not required for direct HTTPS
resolution. Redirects, userinfo URLs, and encoded directory responses are rejected.
No directory data is cached, so old keys cannot survive removal through a local cache.

Discovery uses the existing optional DNSid SDK's RFC 9421 parser, canonicalization,
thumbprint helper, and public-address-pinned SSRF-safe transport. **It does not use
that SDK's DNSid-restricted WBA verifier.** The tested SDK version is `dnsid==0.39.1`;
install it in the backend environment to enable WBA. As with the existing optional
DNSid A2A integration, it is not added to the base runtime dependencies. Missing SDK
imports fail closed with HTTP 503 for WBA requests; other verification errors,
including incompatible SDK behavior, fail closed with 401. Unsigned requests
do not import or need the SDK. The reused low-level canonicalization APIs are
private SDK APIs, so rerun `tests/test_wba.py` when changing SDK versions.

## Integration and limits

`backend/wba.py` is opt-in HTTP middleware, registered in `backend/main.py`, before
body parsing. Requests with `Signature-Agent` or a WBA-tagged `Signature-Input`
are verified before reaching the existing route dependencies. This covers:

- guild-member routes using `require_member`, including owner-only routes;
- worker/member path routes for environment variables, webhook secrets,
  artifacts, usage, repository setup, and repository catalogs;
- query routes `/auth/github/token`, `/auth/github/publish-token`, and
  `/auth/github/task-identity`;
- `/mcp`, whose tools separately authorize their selected guild.

The middleware does not replace or broaden any of those authorization checks.
It also verifies explicitly WBA-signed requests to public HTTP routes; signing
never makes an otherwise public endpoint private. Existing DNSid A2A signatures
use a different tag and remain on their existing verifier. WebSockets are unchanged.

Each backend process admits at most four WBA requests at once, without queueing.
Admission happens before body buffering and is held through downstream dispatch,
so slow handlers cannot accumulate retained signed bodies after verification.
Excess WBA requests receive HTTP 503 with `Retry-After: 1`, without reading their
bodies. Verification uses a separate four-token AnyIO thread limiter, not the
default thread allowance used by unsigned sync/static-file requests. Admission is
released on errors, disconnects, and cancellation; an active verification thread
finishes before its slot is released.

WBA requests are limited to 8 MiB bodies and 64 KiB header data, with ten seconds
for body receipt. Discovery has a ten-second verification budget, a 1 MiB directory
limit, and at most 32 keys. Bodies are replayed unchanged to downstream JSON and
multipart handlers. Oversized requests return 413/431; verification failures return
401 without exposing credentials or discovery details. Proxy deployments must
preserve the externally signed Host, scheme, path, and query in the ASGI request;
this middleware does not independently trust forwarded headers. Set
`PIONEER_WBA_PUBLIC_URL=https://pioneer.example.com` to the canonical external
origin when TLS terminates upstream. That trusted setting supplies the verification
scheme/authority; raw path bytes and the original query are preserved. Terraform
sets it to the ALB's public origin; Docker Compose passes it through when configured.
No `X-Forwarded-*` value can override this setting.

## Verification

`backend/tests/test_wba.py` signs independent signature bases and checks generic
JWKS verification, all supported algorithm families, tampering, discovery failures,
SSRF rejection, request limits, multipart replay, missing SDK behavior, and real
guild-member/worker path and query authorization. Saturation tests block real
verification discovery while reducing the default thread allowance to one: excess
WBA requests are rejected before reading their bodies and unsigned sync work still
completes. Failure/cancellation tests check that admission slots are returned.
No live remote service is needed.

CI first runs SDK-independent tests without installing the optional package, then
installs `dnsid==0.39.1` and runs all WBA tests. SDK-dependent tests skip individually
when the package is absent; unsigned compatibility, missing-SDK behavior, admission
cleanup, and native cryptography tests still run.
