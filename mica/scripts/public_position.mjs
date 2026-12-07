import {
  registeredBindings,
  restoreCard,
  restoreCounters,
  safeRegistered,
  samePublicPosition,
} from './public_registered.mjs';
// This function accepts only an Observation from the acting player's public
// interface. No live engine state, original shuffle, dealer seed or opponent hand.
const visibleZones = ['battleline', 'artifacts', 'upgrades', 'discard', 'purged'];
const byName = (a, b) => a.localeCompare(b, 'en');
function deckFromRoster(p, seat, expansion) {
  if (!Array.isArray(p.deckList)) return null;
  const cards = [],
    houseOverrides = {};
  for (const row of [...p.deckList].sort(
    (a, b) => byName(a.definition, b.definition) || byName(a.house, b.house),
  )) {
    for (let i = 0; i < row.count; i++) {
      houseOverrides[cards.length] = row.house;
      cards.push(row.definition);
    }
  }
  if (cards.length !== 36) return null;
  return {
    synthetic: true,
    id: 'public-proxy-' + seat,
    label: 'Public proxy',
    houses: [...p.houses],
    cards,
    houseOverrides,
    expansion,
  };
}
function shuffle(a, seed) {
  let x = seed >>> 0;
  for (let i = a.length - 1; i > 0; i--) {
    x = (Math.imul(x, 1664525) + 1013904223) >>> 0;
    const j = Math.floor((x / 4294967296) * (i + 1));
    [a[i], a[j]] = [a[j], a[i]];
  }
}
function unsafe(view) {
  const complex = [
    'lasting',
    'permissions',
    'cardEffects',
    'underCards',
    'spanglerCards',
    'controlLayers',
    'nextReady',
    'leaveEffects',
    'futureHouseRestrictions',
    'prophecies',
  ];
  return (
    ![0, 1].includes(view.you) || view.activePlayer !== view.you ||
    view.players[1 - view.you].hand || view.players[1 - view.you].archives ||
    view.phase !== 'house' ||
    view.pending ||
    complex.some((k) => view[k]?.length) ||
    view.players.some(
      (p) => p.revealedTop || p.faceupArchives?.length || p.battleline.some((c) => c.gainedTextBoxes?.length),
    )
  );
}
export function fromPublic(view, engine, allow, seed, expansions = [341, 341], registered = null) {
  if (registered ? !safeRegistered(view) : unsafe(view)) return null;
  if (
    !registered &&
    (!Array.isArray(expansions) ||
      expansions.length !== 2 ||
      expansions.some((set) => set !== 341 && set !== 435))
  )
    return null;
  // These public effects cannot be reconstructed from card locations alone.
  if (
    !registered &&
    expansions.includes(435) &&
    (view.houseRestrictions?.length ||
      Object.keys(view.turnUsage ?? {}).length ||
      view.publicCounters?.creaturesUsed?.length)
  )
    return null;
  const decks =
    registered ?? view.players.map((player, seat) => deckFromRoster(player, seat, expansions[seat]));
  if (decks.some((d) => !d)) return null;
  const s = engine.createMatch({ decks, firstPlayer: view.firstPlayer, seed: seed >>> 0, ...allow });
  const pool = [
    Object.values(s.cards).filter((c) => c.owner === 0),
    Object.values(s.cards).filter((c) => c.owner === 1),
  ];
  const realToProxy = new Map(),
    mapped = [];
  const bindings = registered ? registeredBindings(s, view, pool, seed, realToProxy) : null;
  if (registered && !bindings) return null;
  s.phase = 'house';
  s.activeHouse = null;
  s.activePlayer = view.you;
  s.turn = view.turn;
  s.revision = view.revision;
  s.mulligansTaken = 2;
  if (registered) restoreCounters(s, view);
  else if (expansions.includes(435)) {
    for (const key of ['handOperations', 'playedThisTurn', 'creaturesPlayedThisTurn']) s[key] = view[key];
    for (const key of ['creaturesPlayedLastTurn', 'discardedHouses', 'enemyFightDeaths'])
      s[key] = structuredClone(view.publicCounters[key]);
    s.playedByHouse = structuredClone(view.publicCounters.playedByHouse);
    if (view.interactionCounters) s.interactionCounters = structuredClone(view.interactionCounters);
  }
  for (let seat = 0; seat < 2; seat++) {
    const from = view.players[seat],
      p = s.players[seat];
    for (const k of ['amber', 'chains', 'keys', 'skipForgeTurn', 'lastForgedTurn', 'forgedOn'])
      if (from[k] !== undefined) p[k] = structuredClone(from[k]);
    for (const zone of ['deck', 'hand', 'archives', ...visibleZones]) p[zone] = [];
  }
  for (let seat = 0; seat < 2; seat++) {
    const from = view.players[seat],
      p = s.players[seat];
    const zones = seat === view.you ? [...visibleZones, 'hand', 'archives'] : visibleZones;
    for (const zone of zones)
      for (const src of from[zone] ?? []) {
        const group = pool[src.owner];
        // Official lists normally omit the override for a native-house printing.
        // The public printed spec supplies that house. An explicit Maverick wins.
        const printedHouse = src.printedHouse ?? src.spec.house;
        const idx = registered
          ? group.indexOf(bindings.get(src.id))
          : group.findIndex((c) => c.definition === src.definition && c.printedHouse === printedHouse);
        if (idx < 0 || realToProxy.has(src.id)) return null;
        const [c] = group.splice(idx, 1);
        realToProxy.set(src.id, c.id);
        mapped.push([src, c]);
        for (const k of [
          'controller',
          'ready',
          'damage',
          'armorUsed',
          'elusiveUsed',
          'captured',
          'stunned',
          'powerCounters',
          'enteredController',
          'foreignArchiveHolder',
          'warded',
          'enraged',
        ])
          if (src[k] !== undefined) c[k] = structuredClone(src[k]);
        if (registered) restoreCard(c, src, zone);
        p[zone].push(c.id);
      }
  }
  for (const [src, c] of mapped) {
    if (src.attachedTo && !realToProxy.has(src.attachedTo)) return null;
    c.attachedTo = src.attachedTo ? realToProxy.get(src.attachedTo) : null;
  }
  for (let seat = 0; seat < 2; seat++) {
    const from = view.players[seat],
      p = s.players[seat];
    const rest = pool[seat].map((c) => c.id);
    shuffle(rest, (seed + Math.imul(seat + 1, 2654435761)) >>> 0);
    if (seat !== view.you) {
      p.hand = rest.splice(0, from.handCount);
      p.archives = rest.splice(0, from.archiveCount);
    }
    p.deck = rest;
    if (
      p.deck.length !== from.deckCount ||
      p.hand.length !== from.handCount ||
      p.archives.length !== from.archiveCount
    )
      return null;
  }
  const branch = engine.observe(s, view.you);
  if (registered) return samePublicPosition(view, branch, realToProxy) ? s : null;
  for (let seat = 0; seat < 2; seat++) {
    const a = view.players[seat],
      b = branch.players[seat];
    if (
      a.keyCost !== b.keyCost ||
      a.forgeAvailable !== b.forgeAvailable ||
      Boolean(a.forgeBlocked) !== Boolean(b.forgeBlocked)
    )
      return null;
    for (const zone of visibleZones)
      for (let i = 0; i < a[zone].length; i++) {
        const ca = a[zone][i],
          cb = b[zone][i];
        if (
          ca.definition !== cb.definition ||
          ca.effective?.power !== cb.effective?.power ||
          ca.effective?.armor !== cb.effective?.armor
        )
          return null;
      }
  }
  const choices = (o) =>
    o.legalActions
      .map((r) => r.action.house)
      .sort()
      .join('|');
  return choices(view) === choices(branch) ? s : null;
}
