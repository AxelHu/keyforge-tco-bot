import { HOUSES } from '../../node/encoder.mjs';

// Public rule meanings, never physical entity IDs or hashes of arbitrary strings.
export const OPTION_VOCABULARY = Object.freeze([
  'archive', 'destroy', 'gain', 'heal', 'opponent', 'ready', 'self', 'stun',
]);
export const UNKNOWN_OPTION_OFFSET = OPTION_VOCABULARY.length;
export const OPTION_DIM = OPTION_VOCABULARY.length + 1;
const BASE_OPTIONS = new Set([
  ...HOUSES, 'red', 'blue', 'yellow', 'left', 'right',
  'yes', 'all', 'take', 'no', 'none', 'leave',
]);

export function optionFeatures(action, visibleCards) {
  const values = Array(OPTION_DIM).fill(0);
  if (action.kind !== 'choose' || typeof action.option !== 'string') return values;
  const option = action.option;
  // An entity reference already has the base encoder's public target features.
  if (visibleCards.has(option)) return values;
  const index = OPTION_VOCABULARY.indexOf(option);
  if (index >= 0) values[index] = 1;
  else if (!BASE_OPTIONS.has(option) && !/^-?\d+(?:\.\d+)?$/.test(option)) {
    values[UNKNOWN_OPTION_OFFSET] = 1;
  }
  return values;
}
