/** Single-seat CPU inference service. Only projected, player-visible observations enter this socket. */
import { loadSeatEncoder } from './encoder.mjs';
import { repeatedJaynePrompt, repeatLimit } from './keyteki-checkpoint-repeat.mjs';
import fs from 'node:fs';
import { checkpointEncoding, encodeCheckpointMenu } from './keyteki-checkpoint-menu.mjs';
import http from 'node:http';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createInterface } from 'node:readline';
import { deserialize } from 'node:v8';
import { fileURLToPath, pathToFileURL } from 'node:url';

const [bundle, parent, checkpoint, digest, socket] = process.argv.slice(2);
const prepared = path.resolve(bundle, 'prepared');
const library = name => import(pathToFileURL(path.join(prepared, 'training', name)));
const { Response, frameMessage } = await library('node/protocol.mjs');
const { encoder, metadata } = loadSeatEncoder();
const py = spawn(process.env.MICA_PYTHON || 'python3', ['-u', fileURLToPath(new URL('./keyteki-checkpoint-worker.py', import.meta.url)),
  bundle, parent, checkpoint, digest, metadata.encoder_hash], { stdio: ['pipe','pipe','inherit'],
  env: { ...process.env, KF_PREPARED: prepared, CUDA_VISIBLE_DEVICES: '' } });
py.on('exit', code => process.exit(code || 1));
process.on('exit', () => py.kill());
const lines = createInterface({ input: py.stdout });
const [ready] = await once(lines, 'line');
const identity = JSON.parse(ready);
if (identity.sha256 !== digest) throw Error('Actor startup identity mismatch');
const { createEncoder, encoderHash: wireHash, actionDim } = await checkpointEncoding(
  bundle, encoder, metadata, identity.semanticSchema, identity.prophecySchema, identity.decisionSchema);
if (wireHash !== identity.encoderHash || actionDim !== identity.actionDim)
  throw Error('Checkpoint and live action features differ');
const sessions = new Map();
let queue = Promise.resolve();
async function choose({ stream, key, sha256, prior, frames, observation: o }) {
  if (sha256 !== digest || typeof stream !== 'string' || !/^[a-f0-9]{64}$/.test(key)) throw Error('Actor identity mismatch');
  let state = sessions.get(stream);
  if (state?.last?.key === key) return state.last;
  if ((state?.revision ?? -1) !== prior || o.revision < prior) throw Error('Recurrent stream out of order');
  // The supplemental encoder caches the two public deck sheets for one game.
  const seatEncoder = state?.encoder ?? createEncoder();
  const events = [];
  let known = state?.known ?? 0, revision = prior, last;
  for (const view of frames) {
    if (view.revision <= revision || view.revision > o.revision || view.you !== o.you) throw Error('Invalid frame order');
    last = encodeCheckpointMenu(seatEncoder, view, view.revision, { knowledgeFrom: known, includeDeckLists: revision < 0 });
    events.push(last.event);
    revision = view.revision;
    known = view.knowledge?.length ?? 0;
  }
  if (revision !== o.revision) throw Error('Missing decision frame');
  // Navigation can narrow a legal menu at the same visible revision.
  const menu = encodeCheckpointMenu(seatEncoder, o, revision, { knowledgeFrom: known });
  const response = once(lines, 'line');
  const repeat = repeatedJaynePrompt(o, menu.legalActions, state?.repeat, frames);
  const blocked = repeat && repeat.count >= repeatLimit;
  const packet = frameMessage(Response, { fingerprint: stream, metadata: { encoder_hash: wireHash, action_dim: actionDim },
    events: [...events, menu.event], candidates: menu.candidates });
  if (blocked) {
    // Mark only this private worker message. The model still sees every legal candidate.
    const header = Buffer.alloc(8);
    header.writeUInt32LE(0x80000000 + packet.readUInt32LE(0));
    header.writeUInt32LE(repeat.index, 4);
    py.stdin.write(Buffer.concat([header, packet.subarray(4)]));
  } else py.stdin.write(packet);
  const [line] = await response;
  const result = JSON.parse(line);
  if (result.error) throw Error(result.error);
  const actionId = menu.legalActions[result.index]?.id;
  if (!actionId) throw Error('Checkpoint selected outside legal menu');
  const lastReply = { key, sha256, actionId, encoderHash: wireHash, actionDim, inferenceMs: result.inferenceMs, events: events.length,
    choices: menu.legalActions.length, revision, kind: menu.legalActions[result.index].action.kind };
  if (blocked) {
    lastReply.loopGuard = { limit: repeatLimit, count: repeat.count, source: repeat.source, target: repeat.target, resampled: result.resampled };
    console.log(JSON.stringify({ event: 'repeat-exit', revision, turn: o.turn, ...lastReply.loopGuard }));
  }
  sessions.set(stream, { revision, known, encoder: seatEncoder, last: lastReply, repeat: repeat?.id === actionId ? repeat : null });
  if (sessions.size > 8) sessions.delete(sessions.keys().next().value);
  console.log(JSON.stringify({ event: 'decision', kind: lastReply.kind, revision, inferenceMs: result.inferenceMs, choices: lastReply.choices }));
  return lastReply;
}
const server = http.createServer(async (req, res) => {
  try {
    if (req.method !== 'POST' || req.url !== '/choose') throw Error('Unknown operation');
    const chunks = []; let size = 0;
    for await (const chunk of req) {
      size += chunk.length;
      if (size > 32 * 1024 * 1024) throw Error('Observation request too large');
      chunks.push(chunk);
    }
    const input = deserialize(Buffer.concat(chunks));
    const result = queue.then(() => choose(input));
    queue = result.catch(() => {});
    res.end(JSON.stringify(await result));
  } catch (error) {
    console.error('Checkpoint request failed:', error.message);
    res.writeHead(422); res.end(JSON.stringify({ error: error.message }));
  }
});
if (fs.existsSync(socket)) throw Error('Checkpoint socket already exists');
server.listen(socket, () => { fs.chmodSync(socket, 0o600); console.log('ready', digest, actionDim, wireHash); });
