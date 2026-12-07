import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import path from 'node:path';
import { extendEncoder, SEMANTIC_DIM } from './action-semantics.mjs';

const prepared = path.resolve(process.env.KF_PREPARED);
const load = relative => import(pathToFileURL(path.join(prepared, relative)));
const { currentGroups } = await load('training/v3/node/combat.mjs');
const schema = createHash('sha256').update(readFileSync(new URL('./action-semantics.mjs', import.meta.url))).digest('hex');
const boardSchema = process.env.KF_PROPHECY_BOARD_SCHEMA;
let withProphecyBoard;
if (boardSchema) {
  const file = new URL('./prophecy-board.mjs', import.meta.url);
  if (createHash('sha256').update(readFileSync(file)).digest('hex') !== boardSchema)
    throw Error('Public prophecy board schema mismatch');
  ({ withProphecyBoard } = await import(file.href));
}
const contextSchema = process.env.KF_DECISION_CONTEXT_SCHEMA;
let withDecisionContext, extraCardDims;
if (contextSchema) {
  const file = new URL('./decision-observation.mjs', import.meta.url);
  if (createHash('sha256').update(readFileSync(file)).digest('hex') !== contextSchema)
    throw Error('Decision observation schema mismatch');
  ({ withDecisionContext, DECISION_CARD_DIM: extraCardDims } = await import(file.href));
}
export function checkpointRuntime(base) {
  const metadata = { ...base.metadata, action_dim: base.metadata.action_dim + SEMANTIC_DIM,
    encoder_version: base.metadata.encoder_version + '/public-action-v1',
    encoder_hash: createHash('sha256').update(base.metadata.encoder_hash + '/' + schema).digest('hex') };
  let encoder = extendEncoder(base.encoder, currentGroups);
  if (withProphecyBoard) {
    encoder = withProphecyBoard(encoder);
    metadata.encoder_version += '/public-prophecy-v1';
    metadata.encoder_hash = createHash('sha256').update(metadata.encoder_hash + '/' + boardSchema).digest('hex');
  }
  if (withDecisionContext) {
    encoder = withDecisionContext(encoder);
    metadata.card_dim += extraCardDims;
    metadata.encoder_version += '/decision-context-v1';
    metadata.encoder_hash = createHash('sha256').update(metadata.encoder_hash + '/' + contextSchema).digest('hex');
  }
  return { ...base, metadata, encoder };
}
