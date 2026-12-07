// These are precisely the keywords exposed by the referee's CardView.effective.
export const KEYWORDS = Object.freeze(['elusive', 'skirmish', 'poison', 'taunt', 'versatile', 'entrench']);
export const CARD_FEATURES = Object.freeze([...KEYWORDS, 'assault/10', 'hazardous/10', 'splashAttack/10',
  'hostSide', 'hostSlot/36', 'hasDestructionReplacementUpgrade', 'ignoreTauntElusive', 'noCombatDamage']);
export const ACTION_CARD_FEATURES = Object.freeze([...CARD_FEATURES, 'remainingArmor/10', 'elusiveUsed', 'warded']);

function scaled(value, scale) {
  return Number.isFinite(value) ? value / scale : 0;
}

export function publicAttachments(view) {
  const locations = new Map();
  for (const [seat, player] of view.players.entries()) {
    for (const [slot, card] of player.battleline.entries()) {
      locations.set(card.id, { side: seat === view.you ? 1 : -1, slot: slot + 1 });
    }
  }
  const hosts = new Map();
  const protectedHosts = new Set();
  for (const player of view.players) {
    for (const upgrade of player.upgrades ?? []) {
      const host = locations.get(upgrade.attachedTo);
      if (host) {
        hosts.set(upgrade.id, host);
        if (upgrade.spec?.upgrade?.destructionReplacement) protectedHosts.add(upgrade.attachedTo);
      }
    }
  }
  return { hosts, protectedHosts };
}

export function combatFeatures(card, attachments) {
  const effective = card.effective ?? {};
  const host = attachments.hosts.get(card.id);
  return [
    ...KEYWORDS.map((keyword) => Number(effective.keywords?.includes(keyword) ?? false)),
    scaled(effective.assault, 10), scaled(effective.hazardous, 10), scaled(effective.splashAttack, 10),
    host?.side ?? 0, scaled(host?.slot, 36), Number(attachments.protectedHosts.has(card.id)),
    Number(Boolean(card.spec?.ignoreTauntElusive)), Number(Boolean(card.spec?.noCombatDamage)),
  ];
}

export function actionCardFeatures(row) {
  if (!row) return Array(ACTION_CARD_FEATURES.length).fill(0);
  const { card, extra } = row;
  const armor = (card.effective?.armor ?? 0) - (card.armorUsed ?? 0);
  return [...extra, scaled(Math.max(0, armor), 10), Number(Boolean(card.elusiveUsed)), Number(Boolean(card.warded))];
}

// Preserve the base encoder's current-object visibility and first-zone ownership.
// Historical revelations and deck lists are definition-only tokens in zones 22–25.
export function currentGroups(view) {
  const me = view.players[view.you];
  const foe = view.players[1 - view.you];
  return [
    [me.hand, 1], [me.archives, 2], [me.battleline, 3, true], [me.artifacts, 4],
    [me.upgrades, 5], [me.discard, 6, true], [me.purged, 7],
    [foe.battleline, 8, true], [foe.artifacts, 9], [foe.upgrades, 10],
    [foe.discard, 11, true], [foe.purged, 12], [view.resolving, 13], [view.promptCards, 14],
    [[me.revealedTop].filter(Boolean), 15], [[foe.revealedTop].filter(Boolean), 16],
    [me.faceupArchives, 2], [foe.faceupArchives, 17],
    ...(view.underCards ?? []).map((row) => [row.cards, 18]),
    ...(view.spanglerCards ?? []).map((row) => [row.cards, 19]),
    ...(view.prophecies ?? []).map((row) => [row.cards, row.owner === view.you ? 20 : 21]),
  ];
}
