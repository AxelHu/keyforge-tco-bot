import fs from 'node:fs';
import { createHash } from 'node:crypto';

export const digest = (bytes) => createHash('sha256').update(bytes).digest('hex');

export function adapterSources() {
  return Object.fromEntries([
    'encoder.mjs', 'identity.mjs', 'options.mjs', 'runtime.mjs', 'worker.mjs',
  ].map((name) => [name, digest(fs.readFileSync(new URL(name, import.meta.url)))]));
}
