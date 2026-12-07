import http from 'node:http';
import { randomUUID } from 'node:crypto';
import { serialize } from 'node:v8';

function request(socketPath, payload) {
  return new Promise((resolve, reject) => {
    const req = http.request({ socketPath, path: '/choose', method: 'POST', timeout: 15000 }, res => {
      let data = '';
      res.setEncoding('utf8');
      res.on('error', reject);
      res.on('data', part => { data += part; });
      res.on('end', () => {
        try {
          const response = JSON.parse(data);
          if (res.statusCode !== 200) throw Error(response.error ?? 'Checkpoint inference failed');
          resolve(response);
        } catch (error) { reject(error); }
      });
    });
    req.on('timeout', () => req.destroy(Error('Checkpoint inference timed out')));
    req.on('error', reject);
    req.end(serialize(payload));
  });
}

export function createLocalActor({ socket, sha256 }) {
  const streams = new Map();
  function streamFor(frame) {
    const key = JSON.stringify([frame.matchId, frame.observation.you]);
    if (!streams.has(key)) streams.set(key, { id: randomUUID(), frames: [], revision: -1, sent: -1, queue: Promise.resolve() });
    return streams.get(key);
  }
  function observe(frame) {
    const o = frame.observation, foe = o.players[1 - o.you];
    if (foe.hand !== undefined || foe.archives !== undefined) throw Error('Private opponent zone in actor observation');
    const state = streamFor(frame);
    if (o.revision > state.revision) {
      state.frames.push(structuredClone(o));
      state.revision = o.revision;
    }
  }
  function choose(frame, key) {
    observe(frame);
    const state = streamFor(frame), observation = frame.observation;
    const run = async () => {
      const frames = state.frames.filter(o => o.revision <= observation.revision);
      const reply = await request(socket, { stream: state.id, key, sha256, prior: state.sent, frames, observation });
      if (reply.sha256 !== sha256 || reply.key !== key || !observation.legalActions.some(a => a.id === reply.actionId))
        throw Error('Checkpoint response identity or action mismatch');
      state.sent = observation.revision;
      state.frames = state.frames.filter(o => o.revision > state.sent);
      return { actionId: reply.actionId, receipt: reply };
    };
    state.queue = state.queue.then(run, run);
    return state.queue;
  }
  return { id: 'ppo/' + sha256, observe, choose };
}
