import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { checkpointObservation } from '../../dist/src/adapters/keyteki-checkpoint.js';

// Keyteki sends newest discard first and uses an untapped display for hand
// cards. The training referee stores newest discard last and clears readiness
// when a card leaves play. Only the scorer consumes this converted view.
function checkpointZones(view) {
  const outside = new Map();
  function inactive(card) {
    if (!card || !card.ready) return card;
    if (!outside.has(card.id)) outside.set(card.id, { ...card, ready: false });
    return outside.get(card.id);
  }
  const inPlay = new Set(view.players.flatMap(p =>
    [...p.battleline, ...p.artifacts, ...(p.upgrades ?? [])].map(c => c.id)));
  const resolving = view.resolving?.map(c => inPlay.has(c.id) ? c : inactive(c));
  const players = view.players.map(p => ({
    ...p, ...(p.hand && { hand: p.hand.map(inactive) }),
    ...(p.archives && { archives: p.archives.map(inactive) }),
    ...(p.faceupArchives && { faceupArchives: p.faceupArchives.map(inactive) }),
    ...(p.revealedTop && { revealedTop: inactive(p.revealedTop) }),
    discard: p.discard.toReversed().map(inactive), purged: p.purged.map(inactive),
  }));
  const contents = row => row.cards ? { ...row, cards: row.cards.map(inactive) } : row;
  const underCards = view.underCards?.map(contents);
  const spanglerCards = view.spanglerCards?.map(contents);
  const prophecies = view.prophecies?.map(contents);
  return { ...view, players, resolving, underCards, spanglerCards, prophecies,
    promptCards: view.promptCards?.map(c => outside.get(c.id) ?? c) };
}

/** A named trigger on a menu identifies a definition, not a physical target.
 * Use the frozen model's definition embedding without inventing a zone or owner.
 */
export function encodeCheckpointMenu(encoder, observation, ...args) {
  const view = checkpointZones(checkpointObservation(observation));
  const menu = encoder.encode(view, ...args);
  const named = view.pending?.options?.filter(o => o.abilityDefinition);
  if (!named?.length) return menu;
  const definitions = new Map(named.map(o => [o.id, encoder.definitionIndex({ definition: o.abilityDefinition })]));
  const rows = menu.legalActions.map((legal, i) => {
    const candidate = menu.candidates[i];
    const face = legal.action.kind === 'choose' && definitions.get(legal.action.option);
    return { legal, candidate: face && !candidate.target_id ? { ...candidate, target_id: face } : candidate };
  });
  rows.sort(({ candidate: a }, { candidate: b }) => {
    if (a.source_id !== b.source_id) return a.source_id - b.source_id;
    if (a.target_id !== b.target_id) return a.target_id - b.target_id;
    for (let i = 0; i < a.values.length; i++) if (a.values[i] !== b.values[i]) return a.values[i] - b.values[i];
    return 0;
  });
  return { ...menu, legalActions: rows.map(r => r.legal), candidates: rows.map(r => r.candidate) };
}

/** Use the checkpoint's signed feature modules for both live and offline decisions. */
export async function checkpointEncoding(bundle, base, metadata, semanticSchema, prophecySchema, decisionSchema) {
  const hash = value => createHash('sha256').update(value).digest('hex');
  async function verified(name, schema) {
    const file = path.resolve(bundle, 'scripts', name);
    if (hash(readFileSync(file)) !== schema) throw Error('Checkpoint feature schema mismatch: ' + name);
    return import(pathToFileURL(file));
  }
  let createEncoder = () => base;
  let encoderHash = metadata.encoder_hash;
  let actionDim = metadata.action_dim;
  if (semanticSchema) {
    const { extendEncoder, SEMANTIC_DIM } = await verified('action-semantics.mjs', semanticSchema);
    const combat = path.resolve(bundle, 'prepared/training/v3/node/combat.mjs');
    const { currentGroups } = await import(pathToFileURL(combat));
    createEncoder = () => extendEncoder(base, currentGroups);
    encoderHash = hash(encoderHash + '/' + semanticSchema);
    actionDim += SEMANTIC_DIM;
  }
  if (prophecySchema) {
    const { withProphecyBoard } = await verified('prophecy-board.mjs', prophecySchema);
    const previous = createEncoder;
    createEncoder = () => withProphecyBoard(previous());
    encoderHash = hash(encoderHash + '/' + prophecySchema);
  }
  if (decisionSchema) {
    const { withDecisionContext } = await verified('decision-observation.mjs', decisionSchema);
    const previous = createEncoder;
    createEncoder = () => withDecisionContext(previous());
    encoderHash = hash(encoderHash + '/' + decisionSchema);
  }
  return { createEncoder, encoderHash, actionDim };
}
