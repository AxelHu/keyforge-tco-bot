import assert from 'node:assert/strict';
import test from 'node:test';
import { repeatedJaynePrompt, repeatLimit } from '../../mica/adapter/keyteki-checkpoint-repeat.mjs';

function view(revision) {
  const target = { id: 'governess', ready: true, captured: 2 };
  const exit = { id: 'exit', ready: true, captured: 0 };
  return { you: 0, revision, turn: 17, pending: { actor: 0, kind: 'target', source: 'jayne' },
    players: [{ battleline: [{ id: 'jayne', definition: 'jayne-the-bard' }], artifacts: [] },
      { amber: 4, battleline: [target, exit], artifacts: [{ id: 'artifact', definition: 'salvatorem' }] }],
    resolving: [], promptCards: [], underCards: [], spanglerCards: [],
    publicCounters: { discardedHouses: [[], []], creaturesUsed: [] },
    legalActions: [target, exit].map(c => ({ id: 'select/' + c.id, action: { kind: 'select', target: c.id } })) };
}
const next = (o, previous, frames = [o]) => repeatedJaynePrompt(o, o.legalActions, previous, frames);
test('32 returning revisions qualify; retries and changed positions do not advance the guard', () => {
  let seen = next(view(0));
  assert.equal(seen.count, 0);
  for (let revision = 1; revision <= repeatLimit; revision++) {
    seen = next(view(revision), seen);
    assert.equal(seen.count, revision);
    assert.equal(next(view(revision), seen, []).count, revision);
  }
  const changed = view(33);
  changed.players[1].amber++;
  assert.equal(next(changed, seen).count, 0);
  assert.equal(next(view(34), seen, [changed, view(34)]).count, 0);
  const differentTurn = view(33);
  differentTurn.turn++;
  assert.equal(next(differentTurn, seen).count, 0);
});
test('each alternative must be a legal exit in the demonstrated card interaction', () => {
  const o = view(33);
  assert.equal(next(o).index, 0);
  o.legalActions.reverse();
  assert.equal(next(o).index, 1);
  o.players[1].battleline[1].captured = 1;
  assert.equal(next(o), null);
  o.players[1].battleline[1].captured = 0;
  o.players[1].artifacts.length = 0;
  assert.equal(next(o), null);
});
