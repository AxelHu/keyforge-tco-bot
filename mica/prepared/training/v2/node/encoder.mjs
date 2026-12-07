import { ACTION_DIM as BASE_ACTION_DIM } from '../../node/encoder.mjs';
import { adapterSources, digest } from './identity.mjs';
import { OPTION_DIM, OPTION_VOCABULARY, UNKNOWN_OPTION_OFFSET, optionFeatures } from './options.mjs';

export const ENCODER_VERSION = 'kf-public-features-v2';
export const ACTION_DIM = BASE_ACTION_DIM + OPTION_DIM;
export const UNKNOWN_OPTION_INDEX = BASE_ACTION_DIM + UNKNOWN_OPTION_OFFSET;
const PROMPT_ACTIONS = new Set(['choose', 'select', 'done', 'order']);

function currentVisibleCards(observation) {
  const me = observation.players[observation.you];
  const opponent = observation.players[1 - observation.you];
  // Match the base encoder's current-entity visibility boundary. Historical
  // revelations and public deck lists describe definitions, not current objects.
  const groups = [
    me.hand, me.archives, me.battleline, me.artifacts, me.upgrades, me.discard, me.purged,
    opponent.battleline, opponent.artifacts, opponent.upgrades, opponent.discard, opponent.purged,
    observation.resolving, observation.promptCards,
    [me.revealedTop, opponent.revealedTop].filter(Boolean), me.faceupArchives, opponent.faceupArchives,
    ...(observation.underCards ?? []).map((row) => row.cards),
    ...(observation.spanglerCards ?? []).map((row) => row.cards),
    ...(observation.prophecies ?? []).map((row) => row.cards),
  ];
  const cards = new Map();
  for (const group of groups) {
    for (const card of group ?? []) {
      if (!cards.has(card.id)) cards.set(card.id, card);
    }
  }
  return cards;
}

function compareCandidates(left, right) {
  for (const key of ['source_id', 'target_id']) {
    if (left[key] !== right[key]) return left[key] - right[key];
  }
  for (let i = 0; i < ACTION_DIM; i++) {
    if (left.values[i] !== right.values[i]) return left.values[i] - right.values[i];
  }
  return 0;
}

export function createEncoder(base) {
  const encoderHash = digest(JSON.stringify({
    schema: ENCODER_VERSION, base_encoder_hash: base.encoderHash,
    adapter: adapterSources(), option_vocabulary: OPTION_VOCABULARY,
  }));

  function encode(observation, command, options = {}) {
    const encoded = base.encode(observation, command, options);
    const visible = currentVisibleCards(observation);
    const pendingSource = visible.get(observation.pending?.source);
    const diagnostics = { unknown_option_choices: 0, pending_sources_resolved: 0 };
    const rows = encoded.candidates.map((candidate, index) => {
      const legal = encoded.legalActions[index];
      const extra = optionFeatures(legal.action, visible);
      diagnostics.unknown_option_choices += extra[UNKNOWN_OPTION_OFFSET];
      const result = { ...candidate, values: [...candidate.values, ...extra] };
      if (result.source_id === 0 && legal.action.card == null && legal.action.source == null &&
          PROMPT_ACTIONS.has(legal.action.kind) && pendingSource) {
        result.source_id = base.definitionIndex(pendingSource);
        if (result.source_id !== 0) diagnostics.pending_sources_resolved++;
      }
      return { candidate: result, legal };
    });
    // Keep action IDs beside their feature rows while sorting; no action is
    // merged, truncated, or selected by its opaque identifier.
    rows.sort((left, right) => compareCandidates(left.candidate, right.candidate));
    return {
      ...encoded,
      candidates: rows.map((row) => row.candidate),
      legalActions: rows.map((row) => row.legal),
      diagnostics,
    };
  }

  return { ...base, encode, encoderHash };
}
