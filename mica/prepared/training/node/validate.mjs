import assert from 'node:assert/strict';
import fs from 'node:fs';
import { performance } from 'node:perf_hooks';
import { parseArgs } from 'node:util';
import { loadRuntime } from './runtime.mjs';
import { LearningSession } from './session.mjs';
import { Response, encodeMessage } from './protocol.mjs';

const { values } = parseArgs({ options: { config: { type: 'string' }, out: { type: 'string' } } });
assert.ok(values.config && values.out, '--config and --out required');
assert.equal(fs.existsSync(values.out), false, 'Preserve previous validation output');
const runtime = await loadRuntime(values.config);
const samples = [];
const encode = runtime.encoder.encode;
runtime.encoder.encode = (observation, command, options) => {
  const result = encode(observation, command, options);
  if ([4, 30, 60, 100].includes(command) && observation.activePlayer === observation.you && samples.length < 4) {
    samples.push({ raw: structuredClone(observation), compact: {
      version: 1, request_id: 1, winner: -1, teacher_index: -1,
      events: [result.event], candidates: result.candidates,
    } });
  }
  return result;
};

function run(fastForward) {
  const session = new LearningSession(runtime);
  let finalActingSeat;
  const accepted = session.accepted.bind(session);
  session.accepted = (index) => {
    finalActingSeat = session.state.activePlayer;
    return accepted(index);
  };
  let requestId = 1;
  let response = session.handle({ version: 1, request_id: requestId,
    reset: { deck_indices: [0, 1], seed: 700003, first_player: 0,
      fast_forward: fastForward, teacher_labels: true, teacher_seats: [0, 1], max_commands: 800, max_turns: 100 } });
  const events = [...response.events];
  let responses = 1;
  while (!response.terminated && !response.truncated) {
    assert.ok(response.teacher_index >= 0);
    response = session.handle({ version: 1, request_id: ++requestId, step: { action_index: response.teacher_index } });
    events.push(...response.events);
    responses++;
  }
  return { response, events, responses, finalActingSeat };
}

const started = performance.now();
const without = run(false);
const withFast = run(true);
assert.equal(without.response.fingerprint, withFast.response.fingerprint);
assert.equal(without.response.metrics.commands, withFast.response.metrics.commands);
assert.equal(without.response.winner, withFast.response.winner);
assert.deepEqual(without.events, withFast.events);
assert.equal(without.events.length, 2 * (without.response.metrics.commands + 1));
assert.ok(withFast.response.metrics.skipped_ipc > 0);
assert.equal(without.responses - withFast.responses, withFast.response.metrics.skipped_ipc);
assert.equal(withFast.response.terminated, true, 'Chosen functional witness must end naturally');
assert.deepEqual(withFast.events.slice(-2).map((event) => event.seat), [0, 1]);
assert.equal(withFast.finalActingSeat, 1, 'Witness must terminate on the opponent action for learner seat zero');

const session = new LearningSession(runtime);
session.handle({ version: 1, request_id: 1, reset: { deck_indices: [0, 1], seed: 700003,
  first_player: 0, fast_forward: false, teacher_labels: false, max_commands: 1, max_turns: 100 } });
const cap = session.handle({ version: 1, request_id: 2, step: { action_index: 0 } });
assert.equal(cap.terminated, false);
assert.equal(cap.truncated, true);
assert.equal(cap.winner, -1);
assert.throws(() => session.handle({ version: 1, request_id: 3, step: { action_index: 0 } }), /finished/);

const mixed = new LearningSession(runtime);
const proposal = mixed.handle({ version: 1, request_id: 1, reset: { deck_indices: [0, 1], seed: 700003,
  first_player: 0, fast_forward: false, teacher_labels: true, teacher_seats: [0], max_commands: 4, max_turns: 100 } });
assert.ok(proposal.candidates.length > 1);
const teacherGuard = runtime.getPolicyLoopGuard(mixed.teachers[0]);
assert.equal(teacherGuard.snapshot().acceptedTurnActions, 0);
const unlabelled = mixed.handle({ version: 1, request_id: 2,
  step: { action_index: (proposal.teacher_index + 1) % proposal.candidates.length } });
assert.equal(teacherGuard.snapshot().acceptedTurnActions, 0, 'Unexecuted teacher proposal must not be acknowledged');
assert.equal(teacherGuard.snapshot().observedRevisionAcknowledgements, 0);
assert.equal(teacherGuard.pending, undefined);
assert.equal(unlabelled.active_seat, 1);
assert.equal(unlabelled.teacher_index, -1, 'Unconfigured model seat must not query teacher');
assert.equal(mixed.teachers[1], null);
assert.equal(unlabelled.metrics.teacher_calls, 1);

const state = runtime.engine.createMatch({ decks: runtime.pool.decks.slice(0, 2), seed: 700003,
  firstPlayer: 0, ...runtime.allow });
const original = runtime.engine.observe(state, 0);
const hidden = structuredClone(state);
hidden.players[1].deck.reverse();
[hidden.players[1].hand[0], hidden.players[1].deck[0]] = [hidden.players[1].deck[0], hidden.players[1].hand[0]];
hidden.rng = (hidden.rng ^ 123456) >>> 0;
const encodedOriginal = encode(original, 0, { includeDeckLists: true });
const encodedHidden = encode(runtime.engine.observe(hidden, 0), 0, { includeDeckLists: true });
assert.deepEqual(encodedOriginal.event, encodedHidden.event);
assert.deepEqual(encodedOriginal.candidates, encodedHidden.candidates);

const ids = new Map(Object.keys(state.cards).map((id, index) => [id, 'opaque-renamed-' + (9999 - index)]));
function rename(value) {
  if (typeof value === 'string') return ids.get(value) ?? value;
  if (Array.isArray(value)) return value.map(rename);
  if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([key, item]) => [ids.get(key) ?? key, rename(item)]));
  return value;
}
const renamed = rename(original);
renamed.players[0].hand.reverse();
renamed.legalActions.reverse();
const encodedRenamed = encode(renamed, 0, { includeDeckLists: true });
assert.deepEqual(encodedOriginal.event, encodedRenamed.event);
assert.deepEqual(encodedOriginal.candidates, encodedRenamed.candidates);

const numericIds = new Map(Object.keys(state.cards).map((id, index) => [id, String(10000 - index)]));
const chosenCard = original.players[0].hand[0];
const choice = { ...original, legalActions: [{ id: 'choice-test', action: { kind: 'choose', option: chosenCard.id } }] };
const numericChoice = structuredClone(choice);
for (const [oldId, newId] of numericIds) ids.set(oldId, newId);
const encodedChoice = encode(choice, 0);
const encodedNumericChoice = encode(rename(numericChoice), 0);
assert.deepEqual(encodedChoice.event, encodedNumericChoice.event);
assert.deepEqual(encodedChoice.candidates, encodedNumericChoice.candidates,
  'Numeric opaque entity identifiers must not become numeric option features');

function benchmark(sample) {
  const iterations = 200;
  function time(action) {
    const start = performance.now();
    for (let i = 0; i < iterations; i++) action();
    return (performance.now() - start) / iterations;
  }
  const raw = JSON.stringify(sample.raw);
  const compact = JSON.stringify(sample.compact);
  const protobuf = encodeMessage(Response, sample.compact);
  return {
    command: sample.compact.events[0].command,
    rawObservationJson: { bytes: Buffer.byteLength(raw), encodeMs: time(() => JSON.stringify(sample.raw)), decodeMs: time(() => JSON.parse(raw)) },
    compactFeaturesJson: { bytes: Buffer.byteLength(compact), encodeMs: time(() => JSON.stringify(sample.compact)), decodeMs: time(() => JSON.parse(compact)) },
    compactFeaturesProtobuf: { bytes: protobuf.length, encodeMs: time(() => Response.encode(sample.compact).finish()), decodeMs: time(() => Response.decode(protobuf)) },
  };
}
const report = {
  schema: 'kf-learning-environment-validation-v1', measuredAt: new Date().toISOString(),
  runtime: { ...runtime.metadata, card_definitions: undefined },
  assertions: ['forced fast-forward preserves every visible event, command count, winner and command/state checkpoint fingerprint',
    'both players receive final events after an opponent command', 'command cap is truncated and not a draw',
    'hidden deck/hand/RNG mutation does not affect actor features or candidate order',
    'opaque ID renaming and unordered hand/menu permutation preserve features',
    'numeric opaque entity IDs are never encoded as numeric option values',
    'unused teacher proposal is discarded and model seat never invokes the teacher'],
  games: 2, capProbes: 1, mixedTeacherProbes: 1, functionalValidationMs: performance.now() - started,
  forcedComparison: {
    fingerprint: withFast.response.fingerprint, winner: withFast.response.winner,
    finalActingSeat: withFast.finalActingSeat,
    commands: withFast.response.metrics.commands, forced: withFast.response.metrics.forced,
    decisions: withFast.response.metrics.decisions,
    ipcRequestsWithoutFastForward: without.responses,
    ipcRequestsWithFastForward: withFast.responses,
    eventsPerRun: withFast.events.length,
    metricsWithout: without.response.metrics, metricsWith: withFast.response.metrics,
  },
  serialization: samples.map(benchmark),
  limitations: ['One deck pair; functional equivalence is not a speed/strength population estimate.',
    'Codec microbenchmarks are Node-only; Python tensor conversion and learner inference require separate measurement.',
    'The three codec cases use the same actor view; compact PB and compact JSON contain identical feature information.',
    'The feature encoder is intentionally lossy; complete card-specific semantics and arbitrary option labels are not all represented.'],
};
fs.writeFileSync(values.out, JSON.stringify(report, null, 2) + '\n', { flag: 'wx' });
console.log(JSON.stringify(report));
