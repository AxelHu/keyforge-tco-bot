import fs from 'node:fs';
import { digest } from '../../v2/node/identity.mjs';

export { digest };

export function adapterSources() {
  return Object.fromEntries(['combat.mjs', 'encoder.mjs', 'identity.mjs', 'runtime.mjs', 'worker.mjs']
    .map((name) => [name, digest(fs.readFileSync(new URL(name, import.meta.url)))]));
}
