# Bedrock text-generation sampling research

Checked **2026-12-24** against official AWS documentation using curl/Python urllib. No inference calls made by this researcher. Scope: text output, not image/video seeds.

## Answer

**Yes: Bedrock Cohere Command R and Command R+ explicitly document an integer `seed` for native InvokeModel text generation.** AWS says: “the backend will make a best effort to sample tokens deterministically” and “determinism cannot be totally guaranteed.” Seed controls reproducibility, not a model's creativity.

Several families document temperature/top-p sampling. Increasing temperature broadens sampling; there is no documentation-backed ranking here of which model is inherently more creative or better at names.

## API boundary

- [Converse InferenceConfiguration](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_InferenceConfiguration.html) defines common `maxTokens`, `stopSequences`, `temperature`, `topP`; **no common seed field**. Exact temperature evidence: “a higher value makes the model more likely to choose lower-probability options.”
- [Converse](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_Converse.html): `additionalModelRequestFields` means “Additional inference parameters that the model supports, beyond the base set of inference parameters”. It is not a way to make arbitrary unsupported fields work. Common API fields likewise do not guarantee every model accepts them.
- Native InvokeModel field names below differ by provider. Documented native seed support does not alone establish that Converse forwards it successfully.

## Verified documentation by family

| Text model family | Native InvokeModel sampling fields | Explicit seed evidence | Primary source and short exact evidence |
|---|---|---|---|
| Amazon Nova (schema linked by Bedrock Nova docs) | `inferenceConfig.temperature`, `inferenceConfig.topP`; temperature 0.00001–1 | No seed documented in reviewed schema | [Nova complete request schema](https://docs.aws.amazon.com/nova/latest/userguide/complete-request-schema.html): “The amount of randomness injected into the response.” “You should alter either temperature or topP, but not both.” [Bedrock entry](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-nova.html). Do not extrapolate this schema to every future Nova variant. |
| Anthropic Claude Messages | `temperature`, `top_p` (temperature 0–1 in reviewed reference) | No seed documented | [Claude request/response](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-anthropic-claude-messages-request-response.html): “Claude Sonnet 4.5 and Claude Haiku 4.5 support specifying either the temperature or top_p parameter, but not both.” Generic guidance: “Do not modify both at the same time.” Model/version and thinking-mode restrictions must still be checked. |
| Meta Llama 3 / 3.1 / 3.2 / 4 Instruct | `temperature`, `top_p`; temperature 0–1 | No seed documented | [Meta parameters](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-meta.html) explicitly lists these versions and native fields; temperature: “Use a lower value to decrease randomness in the response.” |
| Mistral 7B, Mixtral 8x7B, Mistral Large/Small covered by legacy text/chat references | `temperature`, `top_p`; temperature 0–1 | No `seed` or `random_seed` documented in reviewed AWS references | [Text completion](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-mistral-text-completion.html): “Controls the randomness of predictions made by the model.” [Chat completion](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-mistral-chat-completion.html) also lists both. [Large 24.07](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-mistral-large-2407.html) and [Pixtral Large](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-mistral-pixtral-large.html) examples do not establish seed support. Mistral's own platform parameters are not proof of Bedrock support. |
| Cohere Command / Command Light | `temperature`, `p` (not `top_p`) | No seed documented in this older model reference | [Command](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-cohere-command.html): native request lists `"temperature": float`, `"p": float`. |
| **Cohere Command R / R+** | `temperature`, `p`, `k`, **`seed`: int**; temperature 0–1 | **Explicitly documented**; best-effort determinism only | [Command R/R+](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-cohere-command-r-plus.html): request includes `"seed" : int`; “repeated requests with the same seed and parameters should return the same result. However, determinism cannot be totally guaranteed.” Temperature discussion: “Randomness can be further maximized by increasing the value of the p parameter.” |
| OpenAI **gpt-oss-20b / gpt-oss-120b** | `temperature`, `top_p`; Converse `temperature`, `topP` | No explicit seed documented in reviewed AWS page | [OpenAI models](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-openai.html) states request guidance describes these two open-weight models. Native example: `"temperature": 0.7`, `"top_p": 0.9`; Converse example uses `"temperature": 0.7`, `"topP": 0.9`. IDs: `openai.gpt-oss-20b-1:0`, `openai.gpt-oss-120b-1:0`. This is not evidence for GPT-6-Luna sampling controls. |

“Not documented” means no positive support evidence in these reviewed AWS pages, **not** a universal proof that the backend rejects the field. No explicit Bedrock text seed evidence found here for Nova, Claude, Llama, Mistral, or GPT OSS; Cohere R/R+ is the positive result.

## Practical naming candidates and live observations

Parent-reported existing probes accepted **Converse `temperature=1.0`** and returned names for:

- `amazon.nova-micro-v1:0`
- `mistral.mistral-large-2402-v1:0`
- `us.anthropic.claude-haiku-4-5-20251001-v1:0`

These are practical temperature-capable candidates, **not a quality ranking or drop-in validated replacements**. Parent reports Nova/Mistral descriptions exceeded 300 characters and Haiku returned fenced JSON. Output-shape validation remains necessary. Raw parent probe files exist under `/tmp/pioneer-worker-identity-test/probe-*.request.json` and `probe-*.response.json`; this researcher verified file presence, not their full payloads.

GPT OSS 20B/120B are additional documentation-backed sampling candidates, not live-tested here. If an explicit seed is required, investigate **Cohere Command R/R+ via native InvokeModel** first; verify regional availability/lifecycle and output format before selecting it.

The task reports `us.openai.gpt-6-luna` rejects `temperature`, `topP`, and `additionalModelRequestFields.seed`. Do not retry those fields on that model based on generic Converse or GPT OSS documentation. Omitting unsupported fields or choosing an explicitly sampling-capable model is the appropriate boundary.

## Limits

No new inference calls, regional availability checks, pricing comparisons, naming-quality benchmarks, or exhaustive modern-Mistral endpoint/schema audit. This is a bounded official-docs result; undocumented seed forwarding and exact model-version support remain unverified.
