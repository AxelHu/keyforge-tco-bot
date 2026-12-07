import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { once } from 'node:events';
import { deserialize } from 'node:v8';
import { checkpointObservation } from '../../dist/src/adapters/keyteki-checkpoint.js';
import { createLocalActor } from '../../tools/keyteki-local-actor.mjs';

const sha256 = 'a'.repeat(64);
const frame = revision => ({
  matchId: 'game', observation: { you: 0, players: [{}, {}], revision, legalActions: [{ id: 'a' }, { id: 'b' }] },
});

test('a failed checkpoint reply keeps the recurrent history for retry and a repeated revision adds no event', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'kf-actor-'));
  const socket = path.join(dir, 'actor.sock'), received = [];
  const server = http.createServer(async (req, res) => {
    const parts = [];
    for await (const part of req) parts.push(part);
    const input = deserialize(Buffer.concat(parts));
    received.push(input);
    res.end(JSON.stringify({ key: input.key, sha256, actionId: received.length === 1 ? 'illegal' : 'b' }));
  });
  t.after(async () => {
    await new Promise(resolve => server.close(resolve));
    fs.rmSync(dir, { recursive: true, force: true });
  });
  server.listen(socket);
  await once(server, 'listening');
  const actor = createLocalActor({ socket, sha256 });
  actor.observe(frame(1));
  await assert.rejects(actor.choose(frame(2), 'b'.repeat(64)), /identity or action mismatch/);
  assert.equal((await actor.choose(frame(2), 'b'.repeat(64))).actionId, 'b');
  await actor.choose(frame(2), 'c'.repeat(64));
  assert.deepEqual(received.map(r => [r.prior, r.frames.map(o => o.revision)]),
    [[-1, [1, 2]], [-1, [1, 2]], [2, []]]);
  const privateView = frame(3);
  privateView.observation.players[1].hand = [];
  assert.throws(() => actor.observe(privateView), /Private opponent zone/);
});

test('Infurnace uses the public owner relative to either actor, preserving the original button IDs', () => {
  const legalActions = ['left', 'right'].map(id => ({ id, action: { kind: 'choose', option: id } }));
  const pending = { kind: 'option', intent: { kind: 'infurnace-pile', options: [
    { id: 'right', owner: 0 }, { id: 'left', owner: 1 },
  ] } };
  for (const you of [0, 1]) {
    const view = { you, pending, legalActions };
    const encoded = checkpointObservation(view);
    assert.deepEqual(encoded.legalActions.map(row => row.id), ['left', 'right']);
    assert.deepEqual(encoded.legalActions.map(row => row.action.option), you === 0 ? ['opponent', 'self'] : ['self', 'opponent']);
    assert.deepEqual(view.legalActions.map(row => row.action.option), ['left', 'right']);
  }
  const unbound = { you: 1, legalActions, pending: { kind: 'option', options: [{ id: 'left', label: 'Mine' }] } };
  assert.equal(checkpointObservation(unbound), unbound);
});


test('printed choice keys and labels follow the source text across native menu permutations', () => {
  const rules = [
    ['broken-intent', ['Discard archives', 'Purge action'], ['archives', 'purge']],
    ['sink-or-swim', ['Random discard', 'Exhaust'], ['discard', 'exhaust']],
  ];
  for (const [definition, labels, keys] of rules) {
    const card = { id: 's', definition, spec: { abilities: { play: [
      { kind: 'choose', options: keys.map(key => ({ key })) },
    ] } } };
    for (const order of [[0, 1], [1, 0]]) {
      const options = order.map((index, i) => ({ id: 'button-' + i, label: labels[index], source: 's' }));
      const legalActions = options.map(o => ({ id: 'wire-' + o.id, action: { kind: 'choose', option: o.id } }));
      const pending = { source: 's', kind: 'option', label: 'Select one', actor: 0, options };
      const view = { resolving: [card], you: 0, pending, legalActions };
      const encoded = checkpointObservation(view);
      assert.deepEqual(encoded.legalActions.map(row => row.id), legalActions.map(row => row.id));
      assert.deepEqual(encoded.legalActions.map(row => row.action), order.map(index => ({
        kind: 'choose', option: keys[index],
      })));
      assert.equal(checkpointObservation({ ...view, resolving: [] }).legalActions, legalActions);
      const ambiguous = checkpointObservation({ ...view, pending: { ...pending, options: [
        options[0], { ...options[1], label: options[0].label },
      ] } });
      assert.ok(ambiguous.legalActions.every(r => r.action.index === undefined));
    }
  }
});

test('staged fights contain the attacker only, and player order is correct on either seat', () => {
  const id = 'native';
  for (const you of [0, 1]) {
    const base = { you, players: [{ battleline: [] }, { battleline: [] }] };
    base.players[you].battleline.push({ id: 'source' });
    function view(label, labels) {
      const options = labels.map((label, i) => ({ id: id + i, label, source: 'source' }));
      return { ...base, pending: { actor: you, source: 'source', kind: 'option', label, options },
        legalActions: options.map(o => ({ id: o.id, action: { kind: 'choose', option: o.id } })) };
    }
    const fight = view('Choose an ability:', ['Fight with this creature']);
    assert.deepEqual(checkpointObservation(fight).legalActions[0], {
      id: 'native0', action: { kind: 'fight', card: 'source' },
    });
    assert.equal(checkpointObservation({ ...fight, pending: { ...fight.pending, source: 'other' } }).legalActions,
      fight.legalActions);
    const order = view('Choose which player discards first', ['Opponent', 'Me']);
    assert.deepEqual(checkpointObservation(order).legalActions.map(a => a.action.option), [String(1-you),String(you)]);
  }
});

test('individual reactions and interrupts remain selectable while a sole automatic continuation stays legal', () => {
  const auto = { id: 'a', action: { kind: 'choose', option: 'auto' } };
  const target = { id: 't', action: { kind: 'select', target: 'source' } };
  for (const label of ['Any reactions?', 'Any interrupts?', 'Any reactions to Witch of the Dawn being played?']) {
    const pending = { kind: 'target', label, options: [{ id: 'auto', label: 'Autoresolve' }] };
    assert.deepEqual(checkpointObservation({ pending, legalActions: [auto, target] }).legalActions, [target]);
    assert.deepEqual(checkpointObservation({ pending, legalActions: [auto] }).legalActions, [auto]);
  }
});
