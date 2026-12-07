// A fixed-opponent referee. Seat zero still receives every one of its public frames.
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { once } from 'node:events';
import { appendFileSync, readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
const root = process.env.KF_PREPARED;
const load = (relative) => import(pathToFileURL(path.resolve(root, relative)));
const { LearningSession } = await load('training/node/session.mjs');
const { FrameDecoder, Request, Response, frameMessage } = await load('training/node/protocol.mjs');
const { loadRuntime } = await load('training/v3/node/runtime.mjs');
const { values } = parseArgs({options: {config: {type: 'string'}}});
const runtime = await loadRuntime(values.config);
const { withReadOnlyPrintedSpecs } = await load(path.join(runtime.config.runtime_root, 'engine/src/core/properties.js'));

const guideFile = new URL('./turn_guide.mjs', import.meta.url);
const guided = Boolean(process.env.KF_TURN_GUIDE_LOG);
const qualifiedOpponent = process.env.KF_OPPONENT_BINDINGS === '1';
const directLabels = guided && process.env.KF_OUTCOME_LABELS === '1';
const rankFile = process.env.KF_RANK_LABEL_FILE;
let capturedRanks;
if (rankFile) {
  assert.ok(directLabels && !qualifiedOpponent);
  globalThis[Symbol.for('kf.training.ranks')] = (rows) => { capturedRanks = rows; };
}
let turnGuide;
if (guided && !directLabels) {
  const { makeTurnGuide } = await import(guideFile);
  const { rankTocV2 } = await load(path.join(runtime.config.runtime_root, 'policy/src/ai/tactical-strength-policy.js'));
  turnGuide = makeTurnGuide(runtime.engine,rankTocV2);
}

class TeacherSession extends LearningSession {
  reset(options) {
    if (rankFile) {
      assert.deepEqual(options.teacher_seats, [0, 1]);
      this.rankRows = [];
      this.rankSeed = options.seed;
    }
    if (qualifiedOpponent) assert.deepEqual(options.teacher_seats, [1]);
    if (guided && !directLabels) {
      assert.ok(options.teacher_seats.includes(0), 'Only guided training games can load the counterfactual teacher');
      turnGuide.reset(options.seed);
      this.guideSeed = options.seed;
    }
    if (process.env.KF_PUBLIC_REGISTRATION) {
      const sheets = options.deck_indices.map(i => this.runtime.pool.decks[i]);
      this.registrationIds = sheets.map(sheet => sheet.id);
      writeFileSync(process.env.KF_PUBLIC_REGISTRATION, JSON.stringify(sheets));
    }
    this.publicExpansions = options.deck_indices.map(i => {
      const deck = this.runtime.pool.decks[i];
      if (deck.legacyPrintings || deck.anomalyPrintings) return null;
      return deck.expansion ?? 341;
    });
    super.reset(options);
  }
  response(id) {
    if (rankFile) capturedRanks = undefined;
    const reply = super.response(id);
    if (rankFile && id) {
      if (reply.terminated || reply.truncated) {
        writeFileSync(rankFile, JSON.stringify({seed: this.rankSeed, fingerprint: reply.fingerprint, rows: this.rankRows}));
      } else if (reply.active_seat === 0 && reply.candidates.length > 1) {
        const legal = this.encoded[0].legalActions;
        const byId = new Map(capturedRanks?.map(row => [row.actionId, row.score]));
        const scores = legal.map(row => byId.get(row.id));
        const complete = scores.every(Number.isFinite) && scores.length === byId.size;
        // A loop guard may override the public ranker. Preserve the actual guarded choice.
        const aligned = complete && scores.every(v => v <= scores[reply.teacher_index] + 1e-7);
        this.rankRows.push([reply.teacher_index, aligned ? scores : null]);
      }
    }
    if (turnGuide && id && (reply.terminated || reply.truncated)) {
      appendFileSync(process.env.KF_TURN_GUIDE_LOG, JSON.stringify({seed:this.guideSeed,groups:turnGuide.counters})+'\n');
    } else if (turnGuide && id && this.state.activePlayer === 0 && reply.candidates.length > 1) {
      reply.teacher_index = turnGuide.guide(this.state, this.observations[0], this.encoded[0].legalActions,
        reply.teacher_index, this.metrics.commands);
    }
    const preview = process.env.KF_PUBLIC_PREVIEW;
    if (preview && id && !reply.terminated && !reply.truncated && this.state.activePlayer === 0) {
      const view = this.observations[0];
      const menu = this.encoded[0].legalActions;
      if (view.phase === 'house' && menu.every(row => row.action.kind === 'house')) {
        assert.ok(!view.players[1].hand && !view.players[1].archives);
        writeFileSync(preview, JSON.stringify({view, command: this.metrics.commands,
          houses: menu.map(row => row.action.house), expansions: this.publicExpansions, registrationIds: this.registrationIds}));
      }
    }
    return reply;
  }
  observeBoth(initial = false) {
    withReadOnlyPrintedSpecs(this.state, () => {
      this.observations = [];
      this.encoded = [];
      // Both views are needed on the opponent's turn. Keep its public deck
      // lists available to the frozen opponent, and encode only seat zero.
      const shared = (!guided || directLabels) && this.state.activePlayer === 1
        && typeof this.runtime.engine.observeEncodingPair === 'function'
        ? this.runtime.engine.observeEncodingPair(this.state, true) : null;
      const learner = shared ? shared[0] : this.runtime.engine.observe(this.state, 0);
      this.observations[0] = learner;
      const encoded = this.runtime.encoder.encode(learner, this.metrics.commands, {
        knowledgeFrom: this.knownRevelations[0], includeDeckLists: initial,
      });
      this.knownRevelations[0] = learner.knowledge?.length ?? 0;
      this.encoded[0] = encoded;
      this.events.push(encoded.event);
      if (this.state.activePlayer === 1 && !this.stopReason()) {
        const opponent = shared ? shared[1] : this.runtime.engine.observe(this.state, 1);
        this.observations[1] = opponent;
        // The teacher selects a physical legal action id. Its private feature
        // tensors and sorted neural action menu never enter the learner.
        this.encoded[1] = { legalActions: opponent.legalActions, candidates: opponent.legalActions };
      }
    });
  }

  drainForced() {
    assert.ok(this.teacherSeats.has(1) && this.fastForward);
    while (!this.stopReason()) {
      const seat = this.state.activePlayer;
      const legal = this.encoded[seat].legalActions;
      assert.ok(legal.length);
      if (seat === 0 && legal.length > 1) break;
      const index = legal.length === 1 ? 0 : this.response(0).teacher_index;
      this.accepted(index);
      this.metrics.skipped_ipc++;
    }
  }
}
const hash = (input) => createHash('sha256').update(input).digest('hex');
const upstream = hash(readFileSync(path.join(root, 'training/v3/batched_node/encoding_worker.mjs')));
const parentSource = hash(JSON.stringify(['kf-v3-shared-observation-source-v1',runtime.metadata.source_id,upstream]));
const parentRuntime = hash(JSON.stringify(['kf-v3-shared-observation-runtime-v1',runtime.metadata.runtime_id,parentSource]));
const workerBytes = readFileSync(new URL(import.meta.url));
const code = hash(guided || qualifiedOpponent
  ? Buffer.concat([workerBytes,readFileSync(guideFile),
      Buffer.from(qualifiedOpponent ? 'opponent-bindings' : rankFile ? 'ranked-labels' : directLabels ? 'direct-labels' : '')])
  : workerBytes);
const bound = (id) => hash(JSON.stringify(['kf-v3-teacher-seat0-v1',id,code]));
const session = new TeacherSession({...runtime,engine:{...runtime.engine,step:runtime.engine.stepOwned},metadata:{
  ...runtime.metadata,source_id:bound(parentSource),runtime_id:bound(parentRuntime),
}});
const decoder = new FrameDecoder(Request);
for await (const bytes of process.stdin) {
  for (const request of decoder.push(bytes)) {
    let reply;
    try {reply=session.handle(request);} catch (error) {reply=session.fail(request.request_id ?? 0,error);}
    if (!process.stdout.write(frameMessage(Response,reply))) await once(process.stdout,'drain');
    if (session.closed) process.exit(0);
  }
}
decoder.finish();
