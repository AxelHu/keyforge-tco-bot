import { loadRuntime as loadV2Runtime } from '../../v2/node/runtime.mjs';
import { createEncoder, ENCODER_VERSION, CARD_DIM, ACTION_DIM } from './encoder.mjs';
import { adapterSources, digest } from './identity.mjs';

export function adaptRuntime(v2) {
  const encoder = createEncoder(v2.encoder);
  const sourceId = digest(JSON.stringify({
    schema: 'kf-learning-source-v3', base_source_id: v2.metadata.source_id,
    adapter: adapterSources(), encoder_hash: encoder.encoderHash,
  }));
  const runtimeId = digest(JSON.stringify({
    schema: 'kf-learning-execution-v3', base_runtime_id: v2.metadata.runtime_id,
    source_id: sourceId, encoder_hash: encoder.encoderHash,
  }));
  return {
    ...v2, encoder,
    metadata: {
      ...v2.metadata, encoder_version: ENCODER_VERSION, encoder_hash: encoder.encoderHash,
      card_dim: CARD_DIM, action_dim: ACTION_DIM, source_id: sourceId, runtime_id: runtimeId,
    },
  };
}

export async function loadRuntime(configPath) {
  return adaptRuntime(await loadV2Runtime(configPath));
}
