import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import {createEncoder as base} from '../prepared/training/node/encoder.mjs';
import {createEncoder as options} from '../prepared/training/v2/node/encoder.mjs';
import {createEncoder as combat, ACTION_DIM} from '../prepared/training/v3/node/encoder.mjs';

const require = createRequire(new URL('../prepared/training/node/package.json', import.meta.url));
const protobuf = require('protobufjs');
const descriptor = readFileSync(new URL('./card-index.proto', import.meta.url), 'utf8');
export const CardIndex = protobuf.parse(descriptor, {keepCase:true}).root.lookupType('mica.CardIndex');

export function loadSeatEncoder() {
  const bytes = readFileSync(new URL('./card-index.pb', import.meta.url));
  const index = CardIndex.toObject(CardIndex.decode(bytes));
  const definitions = Object.fromEntries(index.cards.map(({id,...face}) => [id, face]));
  const encoder = combat(options(base(definitions,index.additional_ids)));
  if (encoder.encoderHash !== index.encoder_sha256) throw Error('Card vocabulary or reference encoder changed');
  return {encoder, metadata:{encoder_hash: encoder.encoderHash, action_dim: ACTION_DIM}};
}
