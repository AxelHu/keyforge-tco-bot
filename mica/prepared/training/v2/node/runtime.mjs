import { loadRuntime as loadBaseRuntime } from '../../node/runtime.mjs';
import { createEncoder, ENCODER_VERSION, ACTION_DIM } from './encoder.mjs';
import { adapterSources, digest } from './identity.mjs';

export function adaptRuntime(base) {
  const encoder = createEncoder(base.encoder);
  const sourceId = digest(JSON.stringify({
    schema: 'kf-learning-source-v2', base_source_id: base.metadata.source_id,
    adapter: adapterSources(), encoder_hash: encoder.encoderHash,
  }));
  const runtimeId = digest(JSON.stringify({
    schema: 'kf-learning-execution-v2', base_runtime_id: base.metadata.runtime_id,
    source_id: sourceId, encoder_hash: encoder.encoderHash,
  }));
  return {
    ...base, encoder,
    metadata: {
      ...base.metadata, encoder_version: ENCODER_VERSION, encoder_hash: encoder.encoderHash,
      action_dim: ACTION_DIM, source_id: sourceId, runtime_id: runtimeId,
    },
  };
}

export async function loadRuntime(configPath) {
  return adaptRuntime(await loadBaseRuntime(configPath));
}
