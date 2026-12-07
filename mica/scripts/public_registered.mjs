// Registered deck sheets and the acting seat’s observation are the only inputs. A
// proxy gets its own seed and physical identities, including its unseen draws.
import { isDeepStrictEqual } from 'node:util';

export function safeRegistered(view) {
  if (![0, 1].includes(view.you) || view.activePlayer !== view.you || view.phase !== 'house' || view.pending) return false;
  if (view.players[1 - view.you].hand || view.players[1 - view.you].archives) return false;
  if (
    view.publicStateCoverage &&
    (!view.publicStateCoverage.effectsComplete || !view.publicStateCoverage.turnHistoryComplete)
  )
    return false;
  const collections = [
    'lasting',
    'permissions',
    'cardEffects',
    'underCards',
    'spanglerCards',
    'controlLayers',
    'nextReady',
    'leaveEffects',
    'futureHouseRestrictions',
    'houseRestrictions',
    'resolving',
    'promptCards',
    'nextCreatureEntries',
    'creatureUseHistory',
  ];
  if (
    collections.some((k) => view[k]?.length) ||
    Object.keys(view.turnUsage).length ||
    view.publicCounters.creaturesUsed.length ||
    view.nextCreatureUseRestriction
  )
    return false;
  if (view.prophecies?.some((slot) => slot.revealed || slot.count < 0 || slot.count > 36)) return false;
  if (
    view.knowledge?.some((event) =>
      event.cards.some((card) => ['hand', 'deck', 'archives'].includes(card.zone)),
    )
  )
    return false;
  return view.players.every(
    (p) =>
      !p.revealedTop &&
      !p.faceupArchives?.length &&
      ['hand', 'archives', 'battleline', 'artifacts', 'upgrades', 'discard', 'purged'].every((zone) =>
        (p[zone] ?? []).every(
          (c) =>
            !c.gainedTextBoxes?.length &&
            (!c.tokenCreature || /^(?:token-)(0|[1-9][0-9]*)$/.test(c.tokenCreature.publicId)) &&
            !c.physicalParts &&
            !c.animatedArtifact &&
            !c.readiness?.cannotReadyInNextStep &&
            c.usesThisTurn === 0,
        ),
      ),
  );
}

export function restoreCounters(state, view) {
  for (const key of [
    'handOperations',
    'playedThisTurn',
    'creaturesPlayedThisTurn',
    'worldsCollide',
    'interactionCounters',
    'previousChosenHouses',
    'friendlyExaltedThisTurn',
    'playedTypes',
    'turnStep',
  ])
    if (view[key] !== undefined) state[key] = structuredClone(view[key]);
  for (const key of ['creaturesPlayedLastTurn', 'discardedHouses', 'enemyFightDeaths', 'playedByHouse'])
    state[key] = structuredClone(view.publicCounters[key]);
  if (view.tide) state.tide.highFor = view.tide.highFor;
}

export function matchingPrint(c, src) {
  return (
    c.printedHouse === src.printedHouse &&
    c.printing === src.printing &&
    isDeepStrictEqual(c.bonusIcons, src.bonusIcons) &&
    isDeepStrictEqual(c.bonusHouses, src.bonusHouses)
  );
}

export function restoreCard(c, src, zone) {
  for (const k of [
    'temporaryAnimation',
    'mineralized',
    'markers',
    'copiedAnimation',
    'copiedCharacteristics',
    'copiedBonusHouses',
    'copiedBonusIcons',
    'form',
    'retainedUpgradeDefinition',
    'copiedForm',
    'copiedDefinition',
    'copiedHouse',
  ])
    if (src[k] !== undefined) c[k] = structuredClone(src[k]);
  if (zone === 'battleline') c.lastArmor = src.effective.armor;
}

export function samePublicPosition(original, proxy, realToProxy) {
  // Revelation history is already in the policy memory. New branch events are encoded as deltas.
  // Compare the *entire current public position*, including both public deck lists, the
  // learner's private zones, every face/bonus/keyword, turn counters and the legal menu.
  const ids = new Map([...realToProxy].map(([real, imagined]) => [imagined, real]));
  function translated(value) {
    if (typeof value === 'string') return ids.get(value) ?? value;
    if (Array.isArray(value)) return value.map(translated);
    if (value && typeof value === 'object')
      return Object.fromEntries(Object.entries(value).map(([k, v]) => [ids.get(k) ?? k, translated(v)]));
    return value;
  }
  const current = ({ knowledge, ...rest }) => JSON.parse(JSON.stringify(rest));
  return isDeepStrictEqual(current(original), translated(current(proxy)));
}

// Reserve every identifiable public card before sampling a face-down backing card.
// Current token handles are independent of both the real deal and proxy physical ids.
export function registeredBindings(state, view, pool, seed, realToProxy) {
  const available = pool.map((group) => [...group]);
  const known = [],
    unknown = [],
    byId = new Map();
  const add = (face, owner, assign) => (face ? known : unknown).push({ face, owner, assign });
  for (const p of view.players) {
    for (const zone of ['battleline', 'artifacts', 'upgrades', 'discard', 'purged', 'hand', 'archives']) {
      for (const src of p[zone] ?? []) {
        add(src.tokenCreature ? src.tokenReverse : src, src.owner, (c) => {
          if (byId.has(src.id)) return false;
          byId.set(src.id, c);
          if (src.tokenCreature) {
            const token = src.tokenCreature;
            if (!state.windsOfExchange || state.windsOfExchange.references[token.madeBy] !== token.reference)
              return false;
            c.tokenCreature = structuredClone(token);
            state.windsOfExchange.publicAliases[c.id] = token.publicId;
          }
          return true;
        });
      }
    }
  }
  if (view.prophecies) {
    if (!state.propheticVisions) return null;
    state.propheticVisions.activatedTurn = view.prophecyActivatedThisTurn.map((b) => (b ? view.turn : null));
    for (const src of view.prophecies) {
      const slot = state.propheticVisions.slots.find((s) => s.id === src.id);
      if (!slot || slot.owner !== src.owner || !isDeepStrictEqual(slot.faces, src.faces)) return null;
      Object.assign(slot, {
        face: src.face,
        active: src.active,
        revealed: src.revealed,
        serial: src.active ? 1 : 0,
      });
      if (src.namedHouse) slot.namedHouse = src.namedHouse;
      if (src.cards && src.cards.length !== src.count) return null;
      for (let i = 0; i < src.count; i++) {
        const visible = src.cards?.[i];
        add(visible, visible?.owner ?? src.owner, (c) => {
          if (visible) realToProxy.set(visible.id, c.id);
          slot.cards[i] = { id: c.id, entry: c.entry, hidden: c.hidden };
          const at = pool[c.owner].indexOf(c);
          if (at < 0) return false;
          pool[c.owner].splice(at, 1);
          return true;
        });
      }
    }
    if (view.players.some((p) => p.lastForgedTurn === view.turn))
      state.pvEvents = {
        forges: view.players.map((p) => Number(p.lastForgedTurn === view.turn)),
        shadowsDiscarded: [0, 0],
        mutantDeaths: 0,
      };
  }
  let x = seed >>> 0;
  for (const { face, owner, assign } of [...known, ...unknown]) {
    const cards = available[owner];
    if (!cards?.length) return null;
    x = (Math.imul(x, 1664525) + 1013904223) >>> 0;
    const i = face
      ? cards.findIndex((c) => c.definition === face.definition && matchingPrint(c, face))
      : Math.floor((x / 4294967296) * cards.length);
    if (i < 0 || !assign(cards.splice(i, 1)[0])) return null;
  }
  if (state.windsOfExchange) {
    const aliases = [...byId.keys(), ...realToProxy.keys()].filter((id) => /^token-\d+$/.test(id));
    state.windsOfExchange.nextTokenId = Math.max(-1, ...aliases.map((id) => Number(id.slice(6)))) + 1;
  }
  return byId;
}
