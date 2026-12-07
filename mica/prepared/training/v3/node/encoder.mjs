import assert from 'node:assert/strict';
import { CARD_DIM as V2_CARD_DIM } from '../../node/encoder.mjs';
import { ACTION_DIM as V2_ACTION_DIM } from '../../v2/node/encoder.mjs';
import { ACTION_CARD_FEATURES, CARD_FEATURES, actionCardFeatures, combatFeatures, currentGroups, publicAttachments } from './combat.mjs';
import { adapterSources, digest } from './identity.mjs';

export { GLOBAL_DIM } from '../../node/encoder.mjs';
export const ENCODER_VERSION = 'kf-public-features-v3';
export const CARD_DIM = V2_CARD_DIM + CARD_FEATURES.length;
export const ACTION_DIM = V2_ACTION_DIM + 2 * ACTION_CARD_FEATURES.length;
const PROMPT_ACTIONS = new Set(['choose', 'select', 'done', 'order']);

function compareValues(a, b) {
  for (let i = 0; i < a.length; i++) {
    if (a[i] !== b[i]) return a[i] - b[i];
  }
  return 0;
}

function orderUnorderedRows(rows, base, you) {
  if (rows.length < 2) return;
  // The wire tokens have no physical IDs. For different definitions, or copies
  // with identical extensions, the definition alone suffices to align extras.
  const firstExtra = new Map();
  const ambiguous = rows.some((row) => {
    const first = firstExtra.get(row.definition);
    if (first) return compareValues(row.extra, first) !== 0;
    firstExtra.set(row.definition, row.extra);
    return false;
  });
  if (ambiguous) {
    // Ask the inherited encoder itself for per-entity prefix keys, using an
    // ordered scratch row of *already visible* cards. Its battleline position
    // and size are synthetic and constant within our original unordered group
    // once the position is zeroed. None of the scratch tokens are emitted.
    const players = [0, 1].map(() => ({ keys: [], battleline: [], artifacts: [] }));
    players[you].battleline = rows.map((row) => row.card);
    const tokens = base.encode({ you, players, legalActions: [] }, 0).event.cards;
    for (const [i, row] of rows.entries()) {
      row.prefix = tokens[i].values;
      row.prefix[9] = 0;
    }
  }
  rows.sort((a, b) => a.definition - b.definition ||
    (ambiguous ? compareValues(a.prefix, b.prefix) : 0) || compareValues(a.extra, b.extra));
}

function extendCards(view, tokens, base) {
  const attachments = publicAttachments(view);
  const visible = new Map();
  const cards = [];
  for (const [group, zone, ordered] of currentGroups(view)) {
    const rows = [];
    for (const card of group ?? []) {
      if (visible.has(card.id)) continue;
      const row = { card, definition: base.definitionIndex(card), extra: combatFeatures(card, attachments) };
      rows.push(row);
      visible.set(card.id, row);
    }
    if (!ordered) orderUnorderedRows(rows, base, view.you);
    for (const row of rows) {
      const token = tokens[cards.length];
      assert.ok(token?.zone === zone && token.card_id === row.definition, 'Current card token alignment changed');
      cards.push({ ...token, values: [...token.values, ...row.extra] });
    }
  }
  for (const token of tokens.slice(cards.length)) {
    assert.ok(token.zone >= 22 && token.zone <= 25, 'Unexpected definition-only card zone');
    cards.push({ ...token, values: [...token.values, ...Array(CARD_FEATURES.length).fill(0)] });
  }
  return { cards, visible };
}

export function createEncoder(base) {
  const encoderHash = digest(JSON.stringify({
    schema: ENCODER_VERSION, base_encoder_hash: base.encoderHash, adapter: adapterSources(),
    card_features: CARD_FEATURES, action_card_features: ACTION_CARD_FEATURES,
  }));

  function encode(view, command, options = {}) {
    const encoded = base.encode(view, command, options);
    const { cards, visible } = extendCards(view, encoded.event.cards, base);
    const menu = encoded.candidates.map((candidate, index) => {
      const legal = encoded.legalActions[index];
      const action = legal.action;
      const sourceKey = action.card ?? action.source ??
        (PROMPT_ACTIONS.has(action.kind) ? view.pending?.source : undefined);
      const source = visible.get(sourceKey);
      let target = visible.get(action.target ?? action.copy ?? action.otherHalf);
      if (!target && action.kind === 'choose') target = visible.get(action.option);
      const values = [...candidate.values, ...actionCardFeatures(source), ...actionCardFeatures(target)];
      return { candidate: { ...candidate, values }, legal };
    });
    menu.sort(({ candidate: a }, { candidate: b }) => a.source_id - b.source_id ||
      a.target_id - b.target_id || compareValues(a.values, b.values));
    return {
      ...encoded, event: { ...encoded.event, cards },
      candidates: menu.map((row) => row.candidate), legalActions: menu.map((row) => row.legal),
    };
  }
  return { ...base, encode, encoderHash };
}
