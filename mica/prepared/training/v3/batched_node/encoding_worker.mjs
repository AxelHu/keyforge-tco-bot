import { once } from 'node:events';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';

import { FrameDecoder, Request, Response, frameMessage } from '../../node/protocol.mjs';
import { LearningSession } from '../../node/session.mjs';
import { digest } from '../node/identity.mjs';
import { loadRuntime } from '../node/runtime.mjs';

const { values } = parseArgs({ options: { config: { type: 'string' }, help: { type: 'boolean' } } });
if (values.help) {
  console.log('Usage: node training/v3/batched_node/encoding_worker.mjs --config ABS_CONFIG_JSON');
  process.exit(0);
}
if (!values.config) throw new Error('--config is required');
const runtime = await loadRuntime(values.config);
const properties = path.resolve(runtime.config.runtime_root, 'engine/src/core/properties.js');
const { withReadOnlyPrintedSpecs } = await import(pathToFileURL(properties).href);
if (typeof withReadOnlyPrintedSpecs !== 'function') throw new Error('Referee lacks shared read-only queries');

if (typeof runtime.engine.observeEncodingPair !== 'function' || typeof runtime.engine.stepOwned !== 'function') {
  throw new Error('This worker requires the qualified training engine');
}

class EncodingSession extends LearningSession {
  observeBoth(initial = false) {
    if (this.teacherSeats.size) {
      // Teacher policies receive complete, independently owned public observations.
      return withReadOnlyPrintedSpecs(this.state, () => super.observeBoth(initial));
    }
    this.observations = null;
    let started = performance.now();
    const pair = this.runtime.engine.observeEncodingPair(this.state, initial);
    this.metrics.observe_ms += performance.now() - started;
    this.encoded = [];
    for (const [seat, observation] of pair.entries()) {
      started = performance.now();
      const encoded = this.runtime.encoder.encode(observation, this.metrics.commands, {
        knowledgeFrom: this.knownRevelations[seat], includeDeckLists: initial,
      });
      this.metrics.encode_ms += performance.now() - started;
      this.knownRevelations[seat] = observation.knowledge?.length ?? 0;
      this.events.push(encoded.event);
      this.encoded.push(encoded);
    }
  }
}

const adapterHash = digest(readFileSync(new URL(import.meta.url)));
const sourceId = digest(JSON.stringify([
  'kf-v3-shared-observation-source-v1', runtime.metadata.source_id, adapterHash,
]));
const runtimeId = digest(JSON.stringify([
  'kf-v3-shared-observation-runtime-v1', runtime.metadata.runtime_id, sourceId,
]));
const session = new EncodingSession({
  ...runtime,
  engine: { ...runtime.engine, step: runtime.engine.stepOwned },
  metadata: { ...runtime.metadata, source_id: sourceId, runtime_id: runtimeId },
});
const decoder = new FrameDecoder(Request);
for await (const chunk of process.stdin) {
  for (const request of decoder.push(chunk)) {
    let response;
    try {
      response = session.handle(request);
    } catch (error) {
      response = session.fail(request.request_id ?? 0, error);
    }
    if (!process.stdout.write(frameMessage(Response, response))) await once(process.stdout, 'drain');
    if (session.closed) process.exit(0);
  }
}
decoder.finish();
