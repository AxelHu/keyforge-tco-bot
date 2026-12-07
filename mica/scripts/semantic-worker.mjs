// Keep the qualified referee entry and its identities intact. Both native workers
// use the same LearningSession and call runtime.encoder with seat-filtered views.
import { pathToFileURL } from 'node:url';
import path from 'node:path';
import { checkpointRuntime } from './checkpoint-encoder.mjs';
const prepared = path.resolve(process.env.KF_PREPARED);
const load = relative => import(pathToFileURL(path.join(prepared, relative)));
const { LearningSession } = await load('training/node/session.mjs');
if (process.env.KF_TURN_STATS) {
  const { installTurnAnomalyStats } = await import('./turn-anomalies.mjs');
  installTurnAnomalyStats(LearningSession, process.env.KF_TURN_STATS);
}
const original = LearningSession.prototype.handle;
const initialized = new WeakSet();
LearningSession.prototype.handle = function(request) {
  if (!initialized.has(this)) {
    this.runtime = checkpointRuntime(this.runtime);
    initialized.add(this);
  }
  return original.call(this, request);
};
// Some qualified entry points distinguish direct execution from importing helpers.
process.argv[1] = path.resolve(process.env.KF_BASE_REFEREE);
await import(pathToFileURL(process.argv[1]));
