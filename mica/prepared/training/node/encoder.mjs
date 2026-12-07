import { createHash } from 'node:crypto';
import fs from 'node:fs';

export const ENCODER_VERSION = 'kf-public-features-v1';
export const GLOBAL_DIM = 64;
export const CARD_DIM = 40;
export const ACTION_DIM = 64;
export const HOUSES = ['brobnar', 'dis', 'logos', 'mars', 'sanctum', 'shadows', 'untamed',
  'saurian', 'staralliance', 'unfathomable', 'ekwidon', 'geistoid', 'skyborn', 'redemption', 'ouboros'];
const PHASES = ['mulligan', 'forge', 'house', 'archives', 'main', 'choice', 'finished'];
const KINDS = ['activateProphecy', 'returnDiscard', 'raiseTide', 'keep', 'mulligan',
  'endTurn', 'takeArchives', 'takeSomeArchives', 'leaveArchives', 'done', 'forge',
  'payForge', 'house', 'play', 'discard', 'reap', 'use', 'unstun', 'fight', 'select', 'order', 'choose'];
const CARD_KINDS = ['creature', 'action', 'artifact', 'upgrade'];
const PENDING_KINDS = ['damage', 'archive', 'target', 'order', 'option', 'use', 'forge', 'payment', 'play'];
const COLORS = ['red', 'blue', 'yellow'];

const number = (value, scale = 1) => Number.isFinite(value) ? Math.max(-100, Math.min(100, value / scale)) : 0;
const flag = (value) => value ? 1 : 0;
function oneHot(values, offset, vocabulary, value) {
  const index = vocabulary.indexOf(value);
  if (index >= 0) values[offset + index] = 1;
}

// The existing contract has fifteen house slots. Reserve negative values in the
// Brobnar slot for Keyraken; a card belonging to both houses remains distinguishable.
function encodeHouses(values, offset, houses) {
  for (const house of houses) oneHot(values,offset,HOUSES,house);
  if (houses.includes('keyraken')) values[offset] -= 2;
}

export function createEncoder(definitions, extraIds = []) {
  const vocabulary = ['', ...Object.keys(definitions).sort(), ...extraIds.filter(id => !Object.hasOwn(definitions, id))];
  const indexes = new Map(vocabulary.map((definition, index) => [definition, index]));
  const encoderHash = createHash('sha256')
    .update(fs.readFileSync(new URL('./encoder.mjs', import.meta.url)))
    .update(vocabulary.join('\n'))
    .digest('hex');
  const definitionIndex = (card) => indexes.get(card?.definition) ?? 0;

  function cardToken(card, zone, position, size, you) {
    const values = Array(CARD_DIM).fill(0);
    const effective = card.effective ?? {};
    values[0] = flag(card.ready);
    values[1] = number(card.damage, 20);
    values[2] = number(effective.power, 20);
    values[3] = number(effective.armor, 10);
    values[4] = number(card.captured, 10);
    values[5] = flag(card.stunned);
    values[6] = flag(card.warded);
    values[7] = flag(card.enraged);
    values[8] = number(card.usesThisTurn, 6);
    values[9] = number(position, 36);
    values[10] = number(size, 36);
    values[11] = flag(card.owner === you);
    values[12] = flag(card.controller === you);
    oneHot(values, 13, CARD_KINDS, card.spec?.kind);
    encodeHouses(values,17,effective.houses ?? [effective.house]);
    const icons = card.resolvedBonusIcons ?? card.bonusIcons ?? Array(card.spec?.amber ?? 0).fill('amber');
    values[32] = number(icons.filter((icon) => icon === 'amber').length, 5);
    values[33] = number(icons.filter((icon) => icon === 'draw').length, 4);
    values[34] = number(icons.filter((icon) => icon === 'capture').length, 4);
    values[35] = number(icons.filter((icon) => icon === 'damage').length, 4);
    values[36] = number(card.powerCounters, 10);
    values[37] = flag(card.elusiveUsed);
    values[38] = number(card.armorUsed, 10);
    values[39] = flag(card.spec?.unmodeled);
    return { card_id: definitionIndex(card), zone, values };
  }

  function compareTokens(a, b) {
    if (a.card_id !== b.card_id) return a.card_id - b.card_id;
    for (let i = 0; i < CARD_DIM; i++) {
      if (a.values[i] !== b.values[i]) return a.values[i] - b.values[i];
    }
    return 0;
  }

  function visibleCards(observation, { knowledgeFrom = 0, includeDeckLists = false } = {}) {
    const you = observation.you;
    const me = observation.players[you];
    const opponent = observation.players[1 - you];
    const tokens = [];
    const lookup = new Map();

    function add(cards, zone, ordered = false) {
      const rows = (cards ?? []).map((card, position) => ({
        card,
        token: cardToken(card, zone, ordered ? position : 0, cards.length, you),
      }));
      if (!ordered) rows.sort((a, b) => compareTokens(a.token, b.token));
      for (let i = 0; i < rows.length; i++) {
        const { card, token } = rows[i];
        if (lookup.has(card.id)) continue;
        lookup.set(card.id, { card, token, position: ordered ? i : 0 });
        tokens.push(token);
      }
    }

    add(me.hand, 1);
    add(me.archives, 2);
    add(me.battleline, 3, true);
    add(me.artifacts, 4);
    add(me.upgrades, 5);
    add(me.discard, 6, true);
    add(me.purged, 7);
    add(opponent.battleline, 8, true);
    add(opponent.artifacts, 9);
    add(opponent.upgrades, 10);
    add(opponent.discard, 11, true);
    add(opponent.purged, 12);
    add(observation.resolving, 13);
    add(observation.promptCards, 14);
    add([me.revealedTop].filter(Boolean), 15);
    add([opponent.revealedTop].filter(Boolean), 16);
    // Only fields already present in this player's Observation are used here.
    add(me.faceupArchives, 2);
    add(opponent.faceupArchives, 17);
    for (const row of observation.underCards ?? []) add(row.cards, 18);
    for (const row of observation.spanglerCards ?? []) add(row.cards, 19);
    for (const row of observation.prophecies ?? []) add(row.cards, row.owner === you ? 20 : 21);
    function printedToken(definition, owner, zone, position, count) {
      const spec = definitions[definition];
      if (!spec) return;
      const card = { definition, owner, controller: owner, spec,
        effective: { house: spec.house, power: spec.power, armor: spec.armor } };
      tokens.push(cardToken(card, zone, position, count, you));
    }
    for (const revelation of (observation.knowledge ?? []).slice(knowledgeFrom)) {
      for (const card of revelation.cards) {
        printedToken(card.definition, card.owner, card.owner === you ? 22 : 23,
          revelation.turn, revelation.cards.length);
      }
    }
    if (includeDeckLists) {
      for (const [player, owner, zone] of [[me, you, 24], [opponent, 1 - you, 25]]) {
        const roster = [...(player.deckList ?? [])].sort((a, b) => a.definition < b.definition ? -1 : a.definition > b.definition ? 1 : 0);
        for (const row of roster) printedToken(row.definition, owner, zone, 0, row.count);
      }
    }
    return { tokens, lookup };
  }

  function globalFeatures(observation) {
    const values = Array(GLOBAL_DIM).fill(0);
    const you = observation.you;
    const me = observation.players[you];
    const opponent = observation.players[1 - you];
    oneHot(values, 0, PHASES, observation.phase);
    values[7] = number(observation.turn, 60);
    values[8] = flag(observation.activePlayer === you);
    values[9] = flag(observation.firstPlayer === you);
    encodeHouses(values,10,[observation.activeHouse]);
    for (const [player, offset] of [[me, 25], [opponent, 35]]) {
      values[offset] = number(player.amber, 20);
      values[offset + 1] = number(player.keys.length, 3);
      values[offset + 2] = number(player.keyCost, 10);
      values[offset + 3] = number(player.chains, 12);
      values[offset + 4] = number(player.deckCount, 36);
      values[offset + 5] = number(player.handCount, 12);
      values[offset + 6] = number(player.archiveCount, 12);
      values[offset + 7] = number(player.battleline.length, 20);
      values[offset + 8] = number(player.artifacts.length, 20);
      values[offset + 9] = number(player.forgeAvailable, 10);
    }
    values[45] = number(observation.handOperations, 12);
    values[46] = number(observation.playedThisTurn, 12);
    values[47] = number(observation.creaturesPlayedThisTurn, 12);
    values[48] = observation.tide?.highFor === you ? 1 : observation.tide?.highFor === 1 - you ? -1 : 0;
    values[49] = flag(observation.pending);
    values[50] = number(observation.pending?.amount, 20);
    values[51] = number(observation.pending?.reward, 20);
    values[52] = number(observation.lasting?.length, 20);
    values[53] = number(observation.permissions?.length, 20);
    values[54] = number(observation.cardEffects?.length, 20);
    values[55] = number(observation.knowledge?.length, 20);
    values[56] = flag(observation.handOperations > 0);
    values[57] = number(PENDING_KINDS.indexOf(observation.pending?.kind) + 1, 10);
    values[58] = flag(me.forgeBlocked);
    values[59] = flag(opponent.forgeBlocked);
    values[60] = number(observation.prophecies?.filter((row) => row.owner === you && row.active).length, 2);
    values[61] = number(observation.prophecies?.filter((row) => row.owner !== you && row.active).length, 2);
    values[62] = flag(Array.isArray(me.hand));
    values[63] = number(observation.turnStep?.step, 6);
    return values;
  }

  function candidate(action, lookup, you) {
    const source = lookup.get(action.card ?? action.source);
    let target = lookup.get(action.target ?? action.copy ?? action.otherHalf);
    if (!target && action.kind === 'choose') target = lookup.get(action.option);
    const values = Array(ACTION_DIM).fill(0);
    oneHot(values, 0, KINDS, action.kind);
    encodeHouses(values,22,[action.house ?? action.option]);
    oneHot(values, 37, COLORS, action.color ?? action.option);
    values[40] = flag(action.flank === 'left' || action.option === 'left');
    values[41] = flag(action.flank === 'right' || action.option === 'right');
    values[42] = number(action.position ?? action.index, 36);
    // Numeric *public option values* are allowed; opaque IDs such as card-87 are not.
    const numericOption = !lookup.has(action.option) && typeof action.option === 'string' && /^-?\d+(?:\.\d+)?$/.test(action.option)
      ? Number(action.option) : undefined;
    values[43] = number(numericOption, 36);
    values[44] = number(action.ability, 10);
    values[45] = flag(action.permission !== undefined);
    values[46] = flag(action.asUpgrade);
    values[47] = flag(action.entryOverride);
    values[48] = number(source?.token.zone, 21);
    values[49] = number(source?.position, 36);
    values[50] = number(target?.token.zone, 21);
    values[51] = number(target?.position, 36);
    for (const [row, offset] of [[source, 52], [target, 56]]) {
      if (row) {
        values[offset] = flag(row.card.ready);
        values[offset + 1] = number(row.card.effective?.power, 20);
        values[offset + 2] = number(row.card.damage, 20);
        values[offset + 3] = number(row.card.captured, 10);
      }
    }
    values[60] = flag(target && target.card.controller !== you);
    values[61] = flag(source && source.card.controller === you);
    values[62] = flag(action.option === 'yes' || action.option === 'all' || action.option === 'take');
    values[63] = flag(action.option === 'no' || action.option === 'none' || action.option === 'leave');
    return { source_id: source?.token.card_id ?? 0, target_id: target?.token.card_id ?? 0, values };
  }

  function compareCandidates(a, b) {
    for (const key of ['source_id', 'target_id']) {
      if (a[key] !== b[key]) return a[key] - b[key];
    }
    for (let i = 0; i < ACTION_DIM; i++) {
      if (a.values[i] !== b.values[i]) return a.values[i] - b.values[i];
    }
    return 0;
  }

  function encode(observation, command, options = {}) {
    const { tokens, lookup } = visibleCards(observation, options);
    const menu = observation.legalActions.map((row) => ({
      original: row,
      encoded: candidate(row.action, lookup, observation.you),
    }));
    menu.sort((a, b) => compareCandidates(a.encoded, b.encoded));
    return {
      event: { command, seat: observation.you, global: globalFeatures(observation), cards: tokens },
      candidates: menu.map((row) => row.encoded),
      legalActions: menu.map((row) => row.original),
    };
  }

  return { encode, vocabulary, encoderHash, definitionIndex };
}
