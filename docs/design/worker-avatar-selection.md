# Worker avatar selection

## Scope and selection

Visually reviewed all **79 JPEGs across 24 character groups** in `mage-archive/characters`. Kept one source from 21 groups, using hand-positioned square head-and-shoulder crops rather than shrinking whole scenes. Archive originals were not changed or deleted.

The output is **21 native-size square WebP crops** in `frontend/public/avatars/workers/`. The source path and square crop `[left, top, side]`, in actual source-image pixels, are recorded in `backend/worker_avatars.json` and the matching public `manifest.json`. The sources mix 1024px and 2048px images; coordinates account for that difference. There are no new image-generation or image-processing dependencies.

Open the standalone review gallery:

```bash
open frontend/public/avatars/workers/index.html
```

Crops retain their original pixel dimensions (380–1240px per side); CSS performs display scaling. High-quality WebP encoding (quality 0.95) reduces the full set from about 20 MiB of native PNGs to 2.24 MiB without resizing. This is lossy re-encoding, not a pixel-identical copy of the JPEG originals. The gallery shows every selected asset at 128px and as circular 16, 24, 32, and 48px avatars on dark and light backgrounds. Browser verification loaded all 189 image instances with no broken images. The app uses 24px rounded-square portraits, so the gallery's circular crops are a stricter edge-clipping check.

## Visual findings

The strongest small-avatar features are **a face that fills the frame, a recognizable silhouette, and one bright accent**. Large ears, a frog muzzle, a pale skull, orange horns, and a red visor survive reduction. Tool belts, desks, instruments, whole-body poses, and atmospheric backgrounds mostly do not.

An independent visual check agreed that these were the clearest at 24/32px:

1. **Cat mascot:** orange face, large ears, red scarf.
2. **Frog diver:** broad yellow-green muzzle inside a dark round helmet.
3. **Ember imp:** orange horns and eyes against black.
4. **Armored worker:** broad bronze shape and bright red visor.
5. **Skeleton bookkeeper:** pale skull against a dark outfit, green eyepiece.

Following that review, the witch and plague doctor were cropped tighter, the vampire was recentered, and the dark-background alchemist was replaced with the light-background variant. On a second look at the requested aquatic-machinist source, a tighter 600×600 crop kept the face, copper dome rim, and turquoise water readable. It replaced the bard, whose instrument was mostly lost at avatar size. These changes use existing image material only.

### Selected groups

| Character | What remains readable when small | Selection note |
| --- | --- | --- |
| Aether witch | Wide pointed hat, clocks, dark hair | Tighter portrait; avoid the nearly full-body alternatives |
| Airship pilot | Green goggles, leather helmet, white scarf | Strong head-and-scarf contrast |
| Alchemist | Respirator silhouette and one amber eye | Replaced the muddy dark-background source with a light-background variant |
| Apprentice | Round face, green cap and overalls | Kept the larger, expressive face rather than the more distant sprite |
| Armored worker | Red visor and bronze shoulder plates | One of the strongest non-face identities |
| Aquatic machinist | Copper dome rim, turquoise water, red hair and face | Tight 600×600 crop from `6f0b17571c7df85102da8d48935a084d.jpg`; omit the lathe and most of the tank |
| Cat mascot | Orange ears and face, red scarf | Strongest all-round portrait |
| Clockwork surgeon | Copper curls and turquoise ocular lenses | Bright eye accent separates it from other human workers |
| Courier | Navy peaked cap and gold badge | Prefer the clean-background uniform portrait |
| Dwarf riveter | Large orange beard, flipped-up helmet | Beard and helmet survive better than the rivet gun |
| Elf tinkerer | Pointed ears and green hair | Kept the larger character against a quiet background |
| Ember imp | Orange horns, eyes and black silhouette | Especially clear on dark UI backgrounds |
| Frog diver | Wide muzzle and brass diving helmet | Broad face reads well even when the tool disappears |
| Goblin scavenger | Large ears, crooked grin and amber goggles | More distinct than the plain-cap alternative |
| Ogre stoker | Broad gray-green face and tusks | Shape distinguishes it from the sharper goblin face |
| Orc welder | Square hood and narrow visor | Strong block silhouette; not dependent on seeing the welding flame |
| Plague doctor inspector | Long beak and green eye lenses | Tightened toward the mask; the original full-body coat was too dominant |
| Punch-card wizard | Crooked hat, gray beard and gold stars | Bearded silhouette differs from the witch; scroll is secondary |
| Skeleton bookkeeper | Pale skull and round green goggles | Highly recognizable without the desk |
| Time traveler | Wild silver hair and blue sparks | Chosen over the flatter gray-haired alternative |
| Vampire calculator | Silver hair, pink glasses, dark waistcoat | Clear portrait, but reads as a gentleman rather than specifically a vampire |

### Not selected

| Character group | Decision |
| --- | --- |
| Bard | Hold back. The accordion disappears when small, leaving a hat-and-mustache portrait that adds less variety than the aquatic machinist. |
| Centaur teamster | Hold back. All three images depict a human riding a horse/cart rather than the intended centaur; head crops also lose the defining body concept. |
| Foreman | Reserve for the foreman role, not worker assignment. This avoids giving an ordinary worker the visual identity of the coordinator. |

The unused variants within selected groups remain in the archive. They were omitted from the curated pool, not discarded from disk.

## Avatar and naming behavior

Avatar selection is application data, **not an LLM decision**:

1. Select a curated avatar, preferring ones not yet used in the guild.
2. Persist its ID and fixed visual description before any model request.
3. Ask the guild's configured naming model for **only a name**, using that description and names already in use.
4. Keep the assigned avatar across reconnects and model failures.

Previously initialized workers receive a curated avatar when they next register, without regenerating their names. Existing custom names remain intact. No production records were changed during development.

The naming prompt does **not need “pixel-art.”** Pixel art is a rendering instruction for image generation, not a naming constraint. Once the picture exists, the useful naming input is the depicted character—such as a frog in a brass diving helmet—not the image medium. A concrete example name is also avoided so the prompt does not anchor every result to that example.

The frontend uses selected portraits in the worker list and worker/agent tab headers. Missing, unknown, or broken images fall back to the existing initial badge. The animated factory floor and conversation avatars are unchanged: a portrait is not an animation atlas.

![Worker list and tab portraits after a live identity update in the isolated browser test](worker-avatars/live-desktop.png)

## Follow-up art

No additional images were generated. The existing pool supplies 21 distinct portraits. If more are needed, prioritize a genuinely centaur-based portrait rather than producing more generic goggled humans. Generate head-and-shoulder compositions with one focal feature and a quiet background, then judge the result at 24/32px before adding it to the pool.

## Verification

- Backend identity tests cover persistence, concurrency, legacy/custom name preservation, failures and cancellation, guild-scoped names, fixed descriptions, and name-only generation.
- Catalog checks compare IDs, WebP crop dimensions, public manifest, and backend metadata.
- Frontend tests cover the allowlisted image resolver, fallback behavior, REST hydration, WebSocket updates, shared worker identity across agent slots, and worker-list/tab rendering.
- `frontend/tests/e2e/worker-avatars.spec.ts` exercises the real UI in Chromium with isolated REST/WebSocket fixtures: initial portrait, loaded asset, live identity change, both slot/tab portraits, preserved agent state, and explicit avatar clearing.

Final pre-PR checks: 247 backend regression tests passed with the known environment-dependent lifecycle timeout explicitly deselected. The full frontend suite passed 697 tests with 16 skipped, including the Chromium avatar flow. Frontend build/type-check, full ESLint, focused Prettier, root Ruff, and whitespace checks passed. Repository-wide Prettier checking still flags `TaskHeader.vue` and the generated WS snapshot; both formatting failures were reproduced on their unchanged `HEAD` versions, so unrelated formatting was left alone. Frontend V8 coverage for the selected files was 61.58% statements and 65.35% lines overall; `WorkerAvatar.vue` and `workerAvatars.ts` each had 100% coverage, while existing unrelated agent-store methods were not all exercised. Python coverage tooling is not installed, so no backend coverage percentage is claimed.

Independent code review found no implementation issues. Full regression validation is not completely green: `test_worker_lifecycle.py::test_worker_level_pull_log_does_not_block_reap` times out after 30 seconds with the local environment. The same test also times out on an unchanged `HEAD` worktree when supplied the same environment; it passes there without the ignored root `.env` values. This establishes a pre-existing environment-dependent failure, not its root cause. No timing fixture or test exclusion was committed to hide it.

Deployment requires the new worker-avatar database migration. Art selection remains an editorial choice, not a measured guarantee that every portrait is equally recognizable at 16px.
