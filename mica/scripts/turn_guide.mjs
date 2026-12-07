import { createHash } from 'node:crypto';
import { registerHooks } from 'node:module';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

// Qualify public scoring for all-series demonstrations and training opponents.
// Official evaluation loads the frozen modules directly.
if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  const target = pathToFileURL(resolve(process.env.KF_PREPARED, 'inputs/runtime/policy/src/knowledge/semantic-features.js')).href;
  const ranking = pathToFileURL(resolve(process.env.KF_PREPARED, 'inputs/runtime/policy/src/ai/tactical-strength-policy.js')).href;
  const algorithm = pathToFileURL(resolve(process.env.KF_PREPARED, 'inputs/runtime/policy/src/ai/algorithm-policies.js')).href;
  const hash = (value) => createHash('sha256').update(value).digest('hex');
  registerHooks({
    load(url, context, nextLoad) {
      const result = nextLoad(url, context);
      if (url === ranking && process.env.KF_RANK_LABEL_FILE) {
        const original = Buffer.from(result.source);
        if (hash(original) !== 'd11d6d7142e02c6b7307d9e361ca2bc3bcfe86277dd05aa61decf1526b894262')
          throw Error('Unexpected tactical ranking source');
        const source = original.toString('utf8').replace('return rank(o)[0].actionId;',
          'const rows = rank(o); if (o.you === 0) globalThis[Symbol.for("kf.training.ranks")]?.(rows); return rows[0].actionId;');
        return { ...result, source };
      }
      if (url === algorithm && (process.env.KF_OPPONENT_BINDINGS === '1' || process.env.KF_RANK_LABEL_FILE)) {
        const original = Buffer.from(result.source);
        if (hash(original) !== 'd590c362dd9b1c75b52512bc83b163a2673b7c2235972bf24dfb58f22463cfc4')
          throw Error('Unexpected fixed-opponent action scorer');
        // The same option menu is checked for every candidate. Typed intents other
        // than effect-choice cannot match. For eligible offers, membership is set-valued.
        const improved = original.toString('utf8')
          .replace("const keys = o.pending.options.map((option) => option.id), intent = o.pending.intent;", `const intent = o.pending.intent;
        if (intent && intent.kind !== 'effect-choice')
            return;
        const keys = o.pending.options.map((option) => option.id);
        const keySet = new Set(keys);`)
          .replace('offered.some((key) => !keys.includes(key))', 'offered.some((key) => !keySet.has(key))');
        if (hash(improved) !== '4f5c4c73c1ca736ae7f22778c26c847397a1f1d727b6989dd761b1df195d4287')
          throw Error('Unexpected option-membership optimization');
        return { ...result, source: improved };
      }
      if (url !== target) return result;
      const original = Buffer.from(result.source);
      const sourceHash = hash(original);
      // The qualified all-series release already narrows this block to bindCards.
      if (sourceHash === '7d557511c9ff05be2ce4de3392623eba09f70877512e9426e12456489e8ed2b7') return result;
      if (sourceHash !== 'e900592f584e3e7231750fae46c6133b374adc7fe7f937dc87875742d65b70c5')
        throw Error('Unexpected public-formula teacher source');
      // bindPhysicalCards names a previous physical binding. It has no filter.
      // Keep its identities unknown to the adviser, as for an unresolved choice.
      const corrected = original.toString('utf8').replace("if (e.kind !== 'chooseCards')", "if (e.kind === 'bindCards')");
      if (hash(corrected) !== 'd42b94be31ffb23ef1a9bc62219677544d4f92642f5929d432e58b3d0e917bdb')
        throw Error('Unexpected public-formula teacher revision');
      return { ...result, source: corrected };
    },
  });
  // The worker imports makeTurnGuide from this module. Let its exports finish
  // initializing before starting the binary protocol on stdin.
  setImmediate(() => import('./teacher_worker.mjs').catch((error) => {
    console.error(error);
    process.exitCode = 1;
  }));
}

// Counterfactual labels for the finite guidance stage. Only sibling simulator
// states see future draws. Neither branch states nor branch scores are model inputs.
export function makeTurnGuide(engine, rank) {
  const counters = {};
  let houseDecisions = 0;
  let terminalHouse = 0;
  function score(state, seat) {
    if (state.winner !== null) return state.winner === seat ? 1000 : -1000;
    const view = engine.observe(state, seat);
    function value(p) {
      const keys = p.keys.length;
      const check = !p.forgeBlocked && p.forgeAvailable >= p.keyCost;
      const bodies = p.battleline.reduce(
        (sum, card) =>
          sum +
          0.9 +
          0.09 * Math.min(9, Math.max(0, (card.effective?.power ?? 0) - (card.damage ?? 0))) +
          0.12 * Number(Boolean(card.warded)) -
          0.22 * Number(Boolean(card.stunned)),
        0,
      );
      return (
        9 * keys +
        p.amber +
        (check ? (keys === 2 ? 7 : 1.6) : 0) +
        bodies +
        0.88 * p.artifacts.length +
        0.15 * p.archiveCount -
        0.18 * p.chains
      );
    }
    return value(view.players[seat]) - value(view.players[1 - seat]);
  }
  function advance(state, id, first) {
    const cmd = { actor: state.activePlayer, revision: state.revision, actionId: id };
    return first ? engine.step(state, cmd) : engine.stepOwned(state, cmd);
  }
  function branch(root, id, seat, deep) {
    let state = advance(root, id, true);
    let turnScore;
    for (let i = 0; i < (deep ? 220 : 20); i++) {
      if (state.winner !== null) break;
      if (turnScore === undefined && state.turn !== root.turn) {
        turnScore = score(state, seat);
        if (!deep) break;
      }
      const o = engine.observe(state, state.activePlayer);
      const legal = o.legalActions;
      if (!legal.length) return { score: score(state, seat), winner: null };
      const next = legal.length === 1 ? legal[0].id : rank(o)[0].actionId;
      state = advance(state, next, false);
    }
    return { score: turnScore ?? score(state, seat), winner: state.winner };
  }
  function guide(state, view, menu, original, count) {
    const base = menu[original];
    const k = base.action.kind;
    const allHouse = menu.every((r) => r.action.kind === 'house');
    const archive =
      menu.some((r) => r.action.kind === 'takeArchives') &&
      menu.some((r) => r.action.kind === 'leaveArchives');
    const selection = ['select', 'choose'].includes(k);
    const threat = view.players[1].forgeAvailable >= view.players[1].keyCost;
    const combat = menu.some((r) => r.action.kind === 'reap') && menu.some((r) => r.action.kind === 'fight');
    // Spread other probes through the game; always inspect the strategic house and archive windows.
    if (!allHouse && !archive && !(selection && (threat || count % 5 === 0)) && !(combat && count % 6 === 0))
      return original;
    if (allHouse) houseDecisions++;
    const deep = allHouse && houseDecisions === terminalHouse;
    const byId = new Map(menu.map((r, i) => [r.id, i]));
    const rows = allHouse || archive ? menu.map((r) => r.id) : rank(view).map((r) => r.actionId);
    const choices = [original];
    const used = new Set([base.action.kind + ':' + (base.action.target ?? base.action.card ?? '')]);
    for (const id of rows) {
      const i = byId.get(id);
      if (i === undefined || i === original) continue;
      const a = menu[i].action;
      const key = a.kind + ':' + (a.target ?? a.card ?? '');
      if (!allHouse && !archive && used.has(key)) continue;
      used.add(key);
      choices.push(i);
      if (choices.length >= (allHouse || archive ? 5 : 3)) break;
    }
    if (choices.length === 1) return original;
    const outcomes = choices.map((i) => branch(state, menu[i].id, 0, deep));
    const value = (r) => r.score + (deep && r.winner !== null ? (r.winner === 0 ? 100 : -100) : 0);
    let best = 0;
    for (let i = 1; i < choices.length; i++) if (value(outcomes[i]) > value(outcomes[best])) best = i;
    if (value(outcomes[best]) - value(outcomes[0]) < 0.35) best = 0;
    const group = allHouse
      ? deep
        ? 'house_terminal'
        : 'house_turn'
      : archive
        ? 'archives'
        : selection
          ? 'target'
          : 'combat';
    const c = (counters[group] ??= { probes: 0, changed: 0, terminal_branches: 0, branches: 0 });
    c.probes++;
    c.changed += Number(best !== 0);
    c.branches += choices.length;
    c.terminal_branches += outcomes.filter((r) => r.winner !== null).length;
    return choices[best];
  }
  return {
    guide,
    reset(seed) {
      for (const key of Object.keys(counters)) delete counters[key];
      houseDecisions = 0;
      terminalHouse = 2 + (seed % 5);
    },
    counters,
  };
}
