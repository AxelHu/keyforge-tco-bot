import fs from 'node:fs';
import descriptor from 'protobufjs/ext/descriptor/index.js';
import { root } from './protocol.mjs';

const target = new URL('../protocol/kf_learning.desc', import.meta.url);
const bytes = descriptor.FileDescriptorSet.encode(root.toDescriptor('proto3')).finish();
fs.writeFileSync(target, bytes);
console.log(`Wrote ${bytes.length} descriptor bytes`);
