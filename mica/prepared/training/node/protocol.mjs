import fs from 'node:fs';
import { fileURLToPath } from 'node:url';
import { createHash } from 'node:crypto';
import protobuf from 'protobufjs';

export const VERSION = 1;
export const MAX_FRAME_BYTES = 32 * 1024 * 1024;
export const PROTO_PATH = fileURLToPath(new URL('../protocol/kf_learning.proto', import.meta.url));
const source = fs.readFileSync(PROTO_PATH, 'utf8');
export const schemaHash = createHash('sha256').update(source).digest('hex');
export const root = protobuf.parse(source, { keepCase: true }).root.resolveAll();
export const Request = root.lookupType('kf.learning.v1.Request');
export const Response = root.lookupType('kf.learning.v1.Response');

export function encodeMessage(type, message) {
  const error = type.verify(message);
  if (error) throw new Error(error);
  return type.encode(message).finish();
}

export function frameMessage(type, message) {
  const payload = encodeMessage(type, message);
  if (payload.length > MAX_FRAME_BYTES) throw new Error('Protocol frame exceeds limit');
  const header = Buffer.allocUnsafe(4);
  header.writeUInt32LE(payload.length);
  return Buffer.concat([header, payload]);
}

export class FrameDecoder {
  constructor(type) {
    this.type = type;
    this.buffer = Buffer.alloc(0);
  }

  push(chunk) {
    this.buffer = Buffer.concat([this.buffer, chunk]);
    const messages = [];
    while (this.buffer.length >= 4) {
      const length = this.buffer.readUInt32LE(0);
      if (!length || length > MAX_FRAME_BYTES) throw new Error('Invalid protocol frame length');
      if (this.buffer.length < length + 4) break;
      const decoded = this.type.decode(this.buffer.subarray(4, length + 4));
      messages.push(this.type.toObject(decoded, { defaults: true, arrays: true, oneofs: true }));
      this.buffer = this.buffer.subarray(length + 4);
    }
    if (this.buffer.length > MAX_FRAME_BYTES + 4) throw new Error('Buffered protocol frame exceeds limit');
    return messages;
  }

  finish() {
    if (this.buffer.length) throw new Error('EOF inside protocol frame');
  }
}
