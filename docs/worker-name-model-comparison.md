# Worker naming: Luna vs Haiku, with pre-filled avatars

Tested 2026-12-24 through Bedrock Converse in us-east-1 using the existing jmelloy-gmail profile. No production worker records were changed.

## Result

**Pre-fill the avatar, then ask for a name only. Luna produced usable results with that setup.** Giving it the existing names plus earlier names from the test batch removed repeated first names in this sample.

The Haiku comparison is **blocked, not completed**. AWS rejected every Haiku request with:

> Model use case details have not been submitted for this account. Fill out the Anthropic use case details form before using the model. If you have already filled out the form, try again in 15 minutes.

Replaying the exact earlier successful Haiku probe also failed with this error. This is an access failure, not evidence about Haiku's naming quality or JSON reliability. No account configuration was changed to resolve it.

## Method

Models requested:

- Luna: `us.openai.gpt-6-luna`
- Haiku 4.5: `us.anthropic.claude-haiku-4-5-20251001-v1:0`

Twelve synthetic worker IDs were reused across each condition. The same twelve pre-selected archetypes from `mage-archive/characters` were used in the avatar conditions. Their stored character-specific image-generation descriptions supplied the visual reference; no images were sent, generated, or visually verified.

This is a **name-only** experiment, not an exact replay of the current production identity prompt. The fixed avatar removes the need for the model to generate an `avatar_description`. Every call used a 1024-token limit and strict JSON validation: one `name` key, a trimmed string of 1–60 characters, no Markdown stripping or parser repair.

Conditions:

1. **Generic:** system prompt plus worker ID only.
2. **Fixed avatar:** same prompt plus assigned archetype and its visual description.
3. **Fixed avatar + roster:** same avatar prompt plus ten stored worker names and earlier successful names in this condition. The roster grows after each call. It asks the model to avoid repeated first names and distinctive surname roots.
4. **Haiku temperature 1:** same roster condition with explicit `temperature=1.0`. Blocked by access, so no temperature comparison is available.

Neither model's default sampling settings were overridden in conditions 1–3. The roster content necessarily diverges between models as their generated names diverge; the initial roster and assignment order are identical.

## Measured Luna results

| Condition | Valid strict JSON | Distinct full names | Distinct first tokens | Names containing Copper/Brass/Gear | Median reported API latency |
| --- | ---: | ---: | ---: | ---: | ---: |
| Generic | 12/12 | 10 | 5 | 10/12 | 745 ms |
| Fixed avatar | 12/12 | 12 | 11 | 4/12 | 792 ms |
| Fixed avatar + roster | 12/12 | 12 | 12 | 0/12 | 1,616 ms |

The generic condition produced **Pip seven times**, including two exact duplicate pairs: `Pip Gearwhistle` and `Pip Copperwhistle`. With avatars but no roster, Pip appeared twice. With avatars and a growing roster, there were no repeated first tokens and no first-token collisions with the supplied roster.

All 36 Luna calls completed and passed validation. They used 6,910 input tokens and 2,783 output tokens in total. Latencies are the API's reported values from this small concurrent run, not a controlled performance benchmark. Word counters are simple descriptive measures, not a creativity score or a fuzzy uniqueness guarantee.

## Names produced for each fixed avatar

| Assigned avatar | Luna: avatar only | Luna: avatar + roster |
| --- | --- | --- |
| Apprentice | Penny Wrench | Tilly Sprocket |
| Elf tinkerer | Gizmo Greenwhistle | Wren Cogwhistle |
| Frog diver | Puddle Copperfin | Gus Gurglefin |
| Plague doctor inspector | Pip Brassbeak | Vesper Morrowglass |
| Goblin scavenger | Tinkerbolt | Racket Rustpocket |
| Centaur teamster | Pistonhoof Pete | Hollis Clatterhoof |
| Aether witch | Mira Gearwhisper | Tamsin Moonwhisk |
| Courier | Pip Quickwhistle | Juno Skyparcel |
| Armored worker | Emberclank | Bram Emberplate |
| Ogre stoker | Coalby | Knuckle Sootsmile |
| Orc welder | Sparky Rivetjaw | Gorga Blueflint |
| Foreman | Brasswhistle | Benny Boilerbuckle |

My assessment: the roster names are more distinguishable while still matching the assigned characters. They remain whimsical compound names; this experiment does not establish that either model can provide an unlimited supply of stylistically distinct names. This is an editorial assessment, not a blinded quality rating.

## Exact shared system prompt

> Choose a friendly, memorable name for one worker in a pixel-art steampunk factory. Return only a JSON object with exactly one key, "name", containing a string of 1-60 characters. Do not use Markdown fences, explanations, or the worker ID in the name. The avatar is fixed application data; do not generate an avatar, description, personality, or task instructions.

The user message supplies the worker ID, then the assigned archetype and its stored visual reference where applicable. The roster condition adds:

> Choose a name distinguishable from these existing workers. Do not reuse their first names or distinctive surname roots. Avoid near-duplicate names, not just exact duplicates.

It then supplies the actual names as a JSON list. No random nonce is added.

## Recommendation

1. Select and persist the avatar independently of the model. A shuffled pool gives predictable coverage without relying on an LLM to choose diverse characters.
2. Use the selected avatar's visual metadata to request **only the name**. Do not ask the model to recreate the avatar or overwrite its description.
3. Supply existing names when generating a new one. Preserve existing custom names and assigned identities across reconnects.
4. Keep output validation and a fallback. A prompt alone cannot enforce uniqueness, especially when workers are created concurrently.
5. Do not switch models on this evidence. Luna is adequate for this sample; Haiku still needs a completed comparison once access is restored.

## Artifacts and verification

Private local experiment files, not committed:

- `/tmp/pioneer-worker-identity-test/luna-haiku.py`: standalone runner, including positive and negative validator self-checks.
- `/tmp/pioneer-worker-identity-test/luna-haiku/results.json`: all 84 attempted calls, including 48 Haiku access failures.
- `/tmp/pioneer-worker-identity-test/luna-haiku/summary.json`: condition summaries.
- `/tmp/pioneer-worker-identity-test/luna-haiku/*.request.json` and `*.response.json`: individual API evidence; responses exist only for successful requests.
- `/tmp/pioneer-worker-identity-test/luna-haiku.log`: original run output. The first summary attempt failed on the empty Haiku latency series after saving all call results; the runner was corrected and the summary regenerated without inference calls.

Regenerate summaries and rerun validator self-checks without API calls:

```bash
python3 /tmp/pioneer-worker-identity-test/luna-haiku.py --summarize-only
```

The runner without that flag repeats the full experiment and makes paid API requests. It is a throwaway local harness, not a production integration.

Limits: twelve outputs per successful condition, no successful Haiku outputs in this run, no actual-image comparison, no repeated-same-avatar test, and no concurrent-worker uniqueness test. No production implementation changes or repository test-suite runs were needed for this investigation.
