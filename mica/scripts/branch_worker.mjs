// Simulate only the learner's remaining turn from a fresh public reconstruction.
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { once } from 'node:events';
import { parseArgs } from 'node:util';
import { fromPublic } from './public_position.mjs';
if (process.env.KF_PUBLIC_REGISTRATION && process.env.KF_BRANCH_SINGLE_SEAT !== '0') {
  const { enableBranchObservation } = await import('./branch_observation.mjs');
  enableBranchObservation();
}
const load = (p) => import(pathToFileURL(path.resolve(process.env.KF_PREPARED, p)));
const { FrameDecoder, Request, Response, frameMessage, VERSION } = await load('training/node/protocol.mjs');
const { loadRuntime } = await load('training/v3/node/runtime.mjs');
const { values } = parseArgs({ options: { config: { type: 'string' } } });
const rt = await loadRuntime(values.config);
let payload, root, state, menu, command, originalTurn, actions, knowledge;
let registered, loadedPair, previousInput, previousSalt;
const boundary = () =>
  state.winner !== null || state.turn !== originalTurn || state.activePlayer !== payload.view.you || actions >= 24;
function advance(i) {
  if (!Number.isInteger(i) || !menu[i]) throw Error('Action outside branch menu');
  state = rt.engine.stepOwned(state, {
    actor: state.activePlayer,
    revision: state.revision,
    actionId: menu[i].id,
  });
  command++;
  actions++;
}
function reply(request) {
  const msg = {
    version: VERSION,
    request_id: request.request_id,
    winner: -1,
    teacher_index: -1,
    events: [],
    candidates: [],
  };
  if (request.hello) return { ...msg, metadata: rt.metadata };
  if (request.close) return msg;
  if (request.reset) {
    const [idx, salt] = request.reset.deck_indices;
    if (idx === 0 || !payload || salt !== previousSalt) {
      const input = fs.readFileSync(process.env.KF_PUBLIC_PREVIEW, 'utf8');
      // Alternate turn lines can start from exactly the same observed root.
      // Each simulation still clones it and advances its own engine state.
      if (input !== previousInput || salt !== previousSalt) {
        payload = JSON.parse(input);
        if (payload.registrationIds) {
          const pair = JSON.stringify(payload.registrationIds);
          if (pair !== loadedPair) {
            registered = JSON.parse(fs.readFileSync(process.env.KF_PUBLIC_REGISTRATION, 'utf8'));
            if (pair !== JSON.stringify(registered.map(deck => deck.id))) throw Error('Public deck sheet mismatch');
            loadedPair = pair;
          }
        }
        root = fromPublic(
          payload.view,
          rt.engine,
          rt.allow,
          (0x43dc172b + payload.view.turn * 373 + salt * 8713) >>> 0,
          payload.expansions,
          payload.registrationIds ? registered : null,
        );
        previousInput = input;
        previousSalt = salt;
      }
    }
    if (!root) return { ...msg, truncated: true, stop_reason: 'unsupported' };
    state = structuredClone(root);
    originalTurn = state.turn;
    actions = 0;
    command = payload.command;
    const view = rt.engine.observe(state, payload.view.you);
    knowledge = view.knowledge?.length ?? 0;
    menu = view.legalActions;
    const house = payload.houses[idx],
      i = menu.findIndex((x) => x.action.house === house);
    if (i < 0) throw Error('Unmatched public house');
    advance(i);
  } else if (request.step) advance(request.step.action_index);
  else throw Error('Unknown command');
  while (true) {
    // Only the acting player's view enters the encoder. The synchronous borrowed view
    // omits deck lists, which branch events exclude after initialization.
    const view =
      typeof rt.engine.observeEncodingSeat === 'function'
        ? rt.engine.observeEncodingSeat(state, payload.view.you, false)
        : typeof rt.engine.observeEncodingPair === 'function'
        ? rt.engine.observeEncodingPair(state, false)[payload.view.you]
        : rt.engine.observe(state, payload.view.you);
    const encoded = rt.encoder.encode(view, command, { knowledgeFrom: knowledge, includeDeckLists: false });
    knowledge = view.knowledge?.length ?? 0;
    msg.events.push(encoded.event);
    if (state.winner !== null)
      return { ...msg, terminated: true, winner: state.winner, stop_reason: 'victory' };
    if (boundary())
      return { ...msg, terminated: true, stop_reason: state.turn !== originalTurn ? 'turn' : 'partial' };
    menu = encoded.legalActions;
    if (menu.length !== 1) {
      if (!menu.length) throw Error('Empty branch menu');
      return { ...msg, candidates: encoded.candidates, active_seat: payload.view.you };
    }
    advance(0);
  }
}
const decoder = new FrameDecoder(Request);
for await (const bytes of process.stdin)
  for (const r of decoder.push(bytes)) {
    let result;
    try {
      result = reply(r);
    } catch (e) {
      // A sampled hidden deal may exhaust its prediction budget. This cancels
      // only that hypothetical line; the live referee still decides the game.
      const forecastLimit = process.env.KF_PUBLIC_REGISTRATION && String(e.message).includes('Effect budget exceeded');
      result = {
        version: VERSION,
        request_id: r.request_id,
        ...(forecastLimit
          ? { truncated: true, stop_reason: 'branch-effect-budget' }
          : { error: (process.env.KF_PUBLIC_REGISTRATION ? 'Public branch failure: ' : '') + String(e.stack ?? e) }),
        winner: -1,
        teacher_index: -1,
      };
    }
    if (!process.stdout.write(frameMessage(Response, result))) await once(process.stdout, 'drain');
    if (r.close) process.exit(0);
  }
decoder.finish();
