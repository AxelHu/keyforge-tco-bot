import { once } from 'node:events';
import { parseArgs } from 'node:util';
import { FrameDecoder, Request, Response, frameMessage } from '../../node/protocol.mjs';
import { LearningSession } from '../../node/session.mjs';
import { loadRuntime } from './runtime.mjs';

const { values } = parseArgs({ options: { config: { type: 'string' }, help: { type: 'boolean' } } });
if (values.help) {
  console.log('Usage: PINNED_NODE training/v3/node/worker.mjs --config ABS_CONFIG_JSON');
  console.log('Standard input/output are length-prefixed Protobuf frames.');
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
    if (!process.stdout.write(frameMessage(Response, response))) await once(process.stdout, 'drain');
    if (session.closed) process.exit(0);
  }
}
decoder.finish();
