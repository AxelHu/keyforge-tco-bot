import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { performance } from 'node:perf_hooks';
import { VERSION } from './protocol.mjs';

function validInteger(value, low, high) {
  return Number.isSafeInteger(value) && value >= low && value <= high;
}

export class LearningSession {
  constructor(runtime) {
    this.runtime = runtime;
    this.state = null;
    this.closed = false;
  }

  handle(request) {
    assert.equal(request.version, VERSION, 'Unsupported learning protocol version');
    assert.ok(validInteger(request.request_id, 0, 0xffffffff), 'Invalid request ID');
    const operations = ['reset', 'step', 'hello', 'close'].filter((key) => request[key] !== undefined && request[key] !== null && request[key] !== false);
    assert.equal(operations.length, 1, 'Exactly one operation required');
    if (operations[0] === 'hello') return { version: VERSION, request_id: request.request_id,
      winner: -1, teacher_index: -1, metadata: this.runtime.metadata };
    if (operations[0] === 'close') {
      this.closed = true;
      return { version: VERSION, request_id: request.request_id, winner: -1, teacher_index: -1 };
    }
    this.events = [];
    if (operations[0] === 'reset') this.reset(request.reset);
    else this.step(request.step);
    this.drainForced();
    return this.response(request.request_id);
  }

  reset(options) {
    assert.equal(options.deck_indices?.length, 2, 'Two deck indices required');
    for (const index of options.deck_indices) {
      assert.ok(validInteger(index, 0, this.runtime.pool.decks.length - 1), 'Invalid deck index');
    }
    assert.ok(validInteger(options.seed, 0, 0xffffffff), 'Invalid uint32 seed');
    assert.ok(options.first_player === 0 || options.first_player === 1, 'Invalid first player');
    this.maxCommands = options.max_commands || 800;
    this.maxTurns = options.max_turns || 100;
    assert.ok(validInteger(this.maxCommands, 1, 20000), 'Invalid command limit');
    assert.ok(validInteger(this.maxTurns, 1, 1000), 'Invalid turn limit');
    this.fastForward = options.fast_forward === true;
    this.teacherLabels = options.teacher_labels === true;
    this.teacherSeats = new Set(options.teacher_seats ?? []);
    assert.ok([...this.teacherSeats].every((seat) => seat === 0 || seat === 1), 'Invalid teacher seat');
    assert.equal(this.teacherSeats.size, options.teacher_seats?.length ?? 0, 'Duplicate teacher seat');
    assert.ok(!this.teacherLabels || this.teacherSeats.size > 0, 'teacher_labels requires explicit teacher_seats');
    assert.ok(this.teacherLabels || this.teacherSeats.size === 0, 'teacher_seats requires teacher_labels');
    this.metrics = { commands: 0, forced: 0, decisions: 0, skipped_ipc: 0,
      observe_ms: 0, step_ms: 0, encode_ms: 0, teacher_ms: 0, guard_interventions: 0,
      fingerprint_ms: 0, guard_ms: 0, teacher_calls: 0 };
    this.knownRevelations = [0, 0];
    this.teachers = [0, 1].map((seat) => this.teacherSeats.has(seat) ? this.runtime.createTeacher(seat) : null);
    this.preparedTeachers = [null, null];
    this.state = this.runtime.engine.createMatch({
      decks: options.deck_indices.map((index) => structuredClone(this.runtime.pool.decks[index])),
      seed: options.seed,
      firstPlayer: options.first_player,
      ...this.runtime.allow,
    });
    this.hasher = createHash('sha256').update('kf-learning-game-v2\0');
    this.lastCheckpointCommand = -1;
    this.checkpoint();
    this.observeBoth(true);
  }

  checkpoint() {
    if (this.lastCheckpointCommand === this.metrics.commands) return;
    const started = performance.now();
    this.hasher.update('state\0');
    this.hasher.update(this.runtime.stateHash(this.state));
    this.lastCheckpointCommand = this.metrics.commands;
    this.metrics.fingerprint_ms += performance.now() - started;
  }

  drainGuard(guard) {
    for (const event of guard?.drainEvents() ?? []) {
      if (event.status === 'accepted' && event.outcome === 'replaced') this.metrics.guard_interventions++;
      if (event.status === 'halted') throw new Error('Teacher guard halted episode');
    }
  }

  stopReason() {
    if (this.state.winner !== null) return 'victory';
    if (this.metrics.commands >= this.maxCommands) return 'command-limit';
    if (this.state.turn > this.maxTurns) return 'turn-limit';
    return '';
  }

  observeBoth(initial = false) {
    this.observations = [];
    this.encoded = [];
    for (const seat of [0, 1]) {
      let started = performance.now();
      const observation = this.runtime.engine.observe(this.state, seat);
      this.metrics.observe_ms += performance.now() - started;
      started = performance.now();
      const encoded = this.runtime.encoder.encode(observation, this.metrics.commands, {
        knowledgeFrom: this.knownRevelations[seat], includeDeckLists: initial,
      });
      this.knownRevelations[seat] = observation.knowledge?.length ?? 0;
      this.metrics.encode_ms += performance.now() - started;
      this.observations[seat] = observation;
      this.encoded[seat] = encoded;
      this.events.push(encoded.event);
    }
  }

  accepted(index) {
    const seat = this.state.activePlayer;
    const menu = this.encoded[seat].legalActions;
    assert.ok(validInteger(index, 0, menu.length - 1), 'Action index outside current menu');
    const selected = menu[index];
    const revision = this.state.revision;
    const previousTurn = this.state.turn;
    const guard = this.teachers[seat] && this.runtime.getPolicyLoopGuard(this.teachers[seat]);
    let prepared = this.preparedTeachers[seat];
    if (menu.length === 1 && guard) {
      // No strategy choice is required, but forced commands still consume the teacher's guard budget.
      const guardStarted = performance.now();
      guard.select(this.observations[seat], selected.id);
      prepared = { revision, actionId: selected.id };
      this.metrics.guard_ms += performance.now() - guardStarted;
    }
    if (menu.length === 1) this.metrics.forced++;
    else this.metrics.decisions++;
    const started = performance.now();
    const next = this.runtime.engine.step(this.state, {
      actor: seat, revision: this.state.revision, actionId: selected.id,
    });
    this.metrics.step_ms += performance.now() - started;
    this.state = next;
    this.metrics.commands++;
    if (guard && prepared) {
      const guardStarted = performance.now();
      if (prepared.revision === revision && prepared.actionId === selected.id) {
        guard.acknowledge(revision, selected.id, true);
      } else {
        // A label is a proposal, not evidence that its action was executed.
        guard.discardPrepared();
      }
      this.preparedTeachers[seat] = null;
      this.drainGuard(guard);
      this.metrics.guard_ms += performance.now() - guardStarted;
    }
    const hashStarted = performance.now();
    const header = Buffer.allocUnsafe(9);
    header.writeUInt32LE(this.metrics.commands, 0);
    header.writeUInt8(seat, 4);
    header.writeUInt32LE(Buffer.byteLength(selected.id), 5);
    this.hasher.update(header);
    this.hasher.update(selected.id);
    this.metrics.fingerprint_ms += performance.now() - hashStarted;
    if (this.state.turn !== previousTurn || this.stopReason()) this.checkpoint();
    this.observeBoth();
  }

  step(options) {
    assert.ok(this.state, 'Reset before stepping');
    assert.equal(this.stopReason(), '', 'Episode already finished');
    this.accepted(options.action_index);
  }

  drainForced() {
    while (!this.stopReason()) {
      const menu = this.encoded[this.state.activePlayer].legalActions;
      assert.ok(menu.length > 0, 'Nonterminal referee has no legal actions');
      if (!this.fastForward || menu.length !== 1) break;
      this.accepted(0);
      this.metrics.skipped_ipc++;
    }
  }

  response(requestId) {
    const stop = this.stopReason();
    const seat = this.state.activePlayer;
    const candidates = stop ? [] : this.encoded[seat].candidates;
    let teacherIndex = -1;
    if (stop) this.checkpoint();
    if (!stop && this.teacherSeats.has(seat) && candidates.length > 1) {
      const started = performance.now();
      const actionId = this.teachers[seat](this.observations[seat]);
      this.metrics.teacher_ms += performance.now() - started;
      this.metrics.teacher_calls++;
      teacherIndex = this.encoded[seat].legalActions.findIndex((row) => row.id === actionId);
      assert.ok(teacherIndex >= 0, 'Teacher returned an unavailable action');
      this.preparedTeachers[seat] = { revision: this.state.revision, actionId };
      const guard = this.runtime.getPolicyLoopGuard(this.teachers[seat]);
      this.drainGuard(guard);
    } else if (!stop && this.teacherSeats.has(seat) && candidates.length === 1) teacherIndex = 0;
    const hashStarted = performance.now();
    const fingerprint = this.hasher.copy().digest('hex');
    this.metrics.fingerprint_ms += performance.now() - hashStarted;
    return {
      version: VERSION, request_id: requestId, active_seat: seat,
      terminated: stop === 'victory', truncated: Boolean(stop && stop !== 'victory'),
      winner: this.state.winner ?? -1, teacher_index: teacherIndex,
      events: this.events, candidates, metrics: { ...this.metrics },
      fingerprint, turn: this.state.turn,
      stop_reason: stop,
    };
  }

  fail(requestId, error) {
    this.state = null;
    return { version: VERSION, request_id: requestId, winner: -1, teacher_index: -1,
      error: String(error?.message ?? error).slice(0, 1000), stop_reason: 'error',
      events: this.events ?? [], metrics: this.metrics };
  }
}
