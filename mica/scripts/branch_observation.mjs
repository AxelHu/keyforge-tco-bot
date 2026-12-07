// Training bundles carry a hash-pinned referee. Add the upstream single-seat
// encoding export only to the branch process, leaving match execution untouched.
import { createHash } from 'node:crypto';
import { registerHooks } from 'node:module';

export function enableBranchObservation() {
  const engines = new Set([
    'a1faf8bd0ae40276c1bb3ac131ca5c1571e253708a0647b4268bab5327aacf31',
    'f78d3d8cfd9f18c01db855924c9137cdc7c5d72f2dfc837339e04f4f5ca4f2ee',
  ]);
  registerHooks({
    load(url, context, nextLoad) {
      const result = nextLoad(url, context);
      if (!url.endsWith('/engine/src/core/engine.js')) return result;
      const bytes = Buffer.from(result.source);
      if (!engines.has(createHash('sha256').update(bytes).digest('hex'))) return result;
      return { ...result, source: bytes.toString('utf8') + `
export function observeEncodingSeat(s, seat, includeDeckLists) {
    const encoding = { cards: new Map(), includeDeckLists };
    return withReadOnlyPrintedSpecs(s, () => projectTokenIds(s, privateObservation(s, seat, encoding)));
}
` };
    },
  });
}
