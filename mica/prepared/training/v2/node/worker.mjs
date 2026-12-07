import { parseArgs } from 'node:util';
import { once } from 'node:events';
import { loadRuntime } from './runtime.mjs';
import { LearningSession } from '../../node/session.mjs';
import { FrameDecoder, Request, Response, frameMessage } from '../../node/protocol.mjs';

const { values } = parseArgs({ options: { config: { type: 'string' }, help: { type: 'boolean' } } });
if (values.help) {
  console.log('Usage: PINNED_NODE training/v2/node/worker.mjs --config ABS_CONFIG_JSON');
  console.log('Standard input/output are length-prefixed Protobuf frames; stderr contains fatal diagnostics.');
  process.exit(0);
}
if (!values.config) throw new Error('--config is required');
const session = new LearningSession(await loadRuntime(values.config));
const decoder = new FrameDecoder(Request);
for await (const chunk of process.stdin) {
  for (const request of decoder.push(chunk)) {
    let response;
    try {
      response = session.handle(request);
    } catch (error) {
      response = session.fail(request.request_id ?? 0, error);
    }
    const bytes = frameMessage(Response, response);
    if (!process.stdout.write(bytes)) await once(process.stdout, 'drain');
    if (session.closed) process.exit(0);
  }
}
decoder.finish();
