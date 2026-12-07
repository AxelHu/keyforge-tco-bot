import { publicProgressFingerprint } from '../../dist/src/ai/loop-guard.js';

export const repeatLimit = 32;

// This verified Jayne prompt can end by choosing any of the other legal targets.
// Return null for partial projections, ambiguous exits and ordinary repeated effects.
export function repeatedJaynePrompt(view, legal, previous, frames) {
  const { you, pending, players, revision } = view;
  if (pending?.kind !== 'target' || pending.actor !== you || legal.length < 2) return null;
  if (!players[you].battleline.some(c => c.id === pending.source && c.definition === 'jayne-the-bard')) return null;
  const enemy = players[1 - you];
  if (!enemy.artifacts.some(c => c.definition === 'salvatorem')) return null;
  let index = -1;
  for (let i = 0; i < legal.length; i++) {
    const action = legal[i].action;
    if (action.kind !== 'select') return null;
    const target = enemy.battleline.find(card => card.id === action.target);
    if (!target) return null;
    if (target.captured === 0) continue;
    if (!target.ready || !(target.captured > 0) || index >= 0) return null;
    index = i;
  }
  if (index < 0) return null;
  const id = legal[index].id;
  const fingerprint = publicProgressFingerprint(view);
  const same = previous?.id === id && previous.fingerprint === fingerprint;
  let count = 0;
  if (same) {
    if (revision === previous.revision) count = previous.count;
    else if (revision > previous.revision && frames.every(f =>
      f.revision === revision || publicProgressFingerprint(f) === fingerprint)) count = previous.count + 1;
  }
  return { id, index, revision, fingerprint, count, source: pending.source, target: legal[index].action.target };
}
