const WORKER_AVATAR_IDS = new Set([
  'aether-witch',
  'airship-pilot',
  'alchemist',
  'apprentice',
  'armored-worker',
  'aquatic-machinist',
  'cat-mascot',
  'clockwork-surgeon',
  'courier',
  'dwarf-riveter',
  'elf-tinkerer',
  'ember-imp',
  'frog-diver',
  'goblin-scavenger',
  'ogre-stoker',
  'orc-welder',
  'plague-doctor-inspector',
  'punch-card-wizard',
  'skeleton-bookkeeper',
  'time-traveler',
  'vampire-calculator',
])

export function workerAvatarSrc(avatarId?: string | null): string | undefined {
  return avatarId && WORKER_AVATAR_IDS.has(avatarId)
    ? `/avatars/workers/${avatarId}.webp`
    : undefined
}
