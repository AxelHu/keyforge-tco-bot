// Supplemental policy inputs. Use only the acting seat's already-projected observation.
import { createHash } from 'node:crypto';

const ICONS = ['amber', 'capture', 'damage', 'draw', 'discard', 'power'];
const CODE = 12;
export const SEMANTIC_DIM = 4 * CODE + 2 * ICONS.length + 12;
const EMPTY = Array(CODE).fill(0);
const codes = new Map();
function code(key) {
  if (!key) return EMPTY;
  let result = codes.get(key);
  if (!result) {
    // Twelve nibbles retain 48 bits. Known rule vocabularies are collision-tested.
    const bytes = createHash('sha256').update(key).digest();
    result = Array.from({ length: CODE }, (_, i) =>
      (((i % 2 ? bytes[i >> 1] : bytes[i >> 1] >> 4) & 15) - 7.5) / 7.5);
    if (codes.size >= 32768) codes.clear();
    codes.set(key, result);
  }
  return result;
}

function icons(card) {
  return card.resolvedBonusIcons ?? card.copiedBonusIcons ?? card.giganticBonusIcons ??
    card.bonusIcons ?? Array(card.spec?.amber ?? 0).fill('amber');
}

function lookup(view, groups) {
  const rows = new Map();
  for (const [cards, zone, ordered] of groups(view)) {
    for (const [index, card] of (cards ?? []).entries()) {
      if (!rows.has(card.id)) rows.set(card.id, { card, zone, position: ordered ? index + 1 : 0 });
    }
  }
  const seat = view.you;
  // This tuple never uses a hand position, physical ID, entry epoch or permission serial.
  function simple(id) {
    const r = rows.get(id);
    if (!r) return '';
    if (!r.simple) {
      const c = r.card;
      r.icons = icons(c);
      r.simple = JSON.stringify([c.definition, r.zone, r.position, c.owner === seat, c.controller === seat,
        c.effective?.houses ?? c.effective?.house, r.icons, c.bonusHouses, c.ready, c.stunned, c.warded,
        c.enraged, c.damage, c.captured, c.powerCounters, c.armorUsed, c.elusiveUsed, c.usesThisTurn,
        c.effective?.power, c.effective?.armor, c.markers && Object.entries(c.markers).sort(),
        c.form, c.copiedDefinition, c.retainedUpgradeDefinition, c.gainedTextBoxes?.map(x => x.id),
        c.tokenReverse?.definition, c.tokenReverse?.bonusIcons, c.readiness, c.mineralized]);
    }
    return r.simple;
  }
  function describe(id) {
    const r = rows.get(id);
    if (!r) return '';
    if (!r.description) {
      const attached = view.players.flatMap(p => (p.upgrades ?? []).filter(c => c.attachedTo === id).map(c => simple(c.id))).sort();
      const containers = [...(view.underCards ?? []), ...(view.spanglerCards ?? []), ...(view.prophecies ?? [])];
      const held = containers.filter(p => p.source === id).map(p => [p.count, (p.cards ?? []).map(c => simple(c.id))]);
      const inside = containers.filter(p => p.cards?.some(c => c.id === id)).map(p =>
        p.faces ? [p.faces[p.face], p.active] : simple(p.source));
      r.description = JSON.stringify([simple(id), simple(r.card.attachedTo), attached, held, inside]);
    }
    return r.description;
  }
  function publicText(value) {
    if (!value) return '';
    if (rows.has(value)) return describe(value);
    // Qualified identifiers include entity:entry:printed:ability and creature:token-N.
    return String(value).replace(/\b(?:p[01]-\d+|card-\d+|token-\d+)(?::\d+(?=:printed:))?\b/g,
      raw => describe(raw.split(':')[0]) || 'unseen-card')
      .replace(/\bplayer-([01])\b/g, (_, p) => Number(p) === seat ? 'self' : 'opponent');
  }
  return { rows, simple, describe, publicText };
}

function register(view) {
  return [view.you, 1 - view.you].map(s => new Map((view.players[s].deckList ?? []).map(c => [c.name, c.count])));
}

export function extendEncoder(base, groups) {
  const decks = [];
  function encode(view, command, options = {}) {
    const result = base.encode(view, command, options);
    if (options.includeDeckLists || !decks[view.you]) decks[view.you] = register(view);
    if (!result.candidates.length) return result;
    const { rows, simple, describe, publicText } = lookup(view, groups);
    const pending = view.pending;
    const optionsById = new Map((pending?.options ?? []).map(o => [o.id, o]));
    const selected = (pending?.selected ?? []).map(describe);
    const intent = pending?.intent;
    const aimedSlot = intent?.slot && view.prophecies?.find(slot => slot.id === intent.slot);
    const intention = intent && [intent.kind, intent.operation, intent.rule, intent.mode, intent.duration,
      intent.target != null ? intent.target === view.you : null, intent.ability, intent.path,
      aimedSlot && [aimedSlot.faces[aimedSlot.face], aimedSlot.faces[1 - aimedSlot.face]]];
    const owed = pending?.actionPayment?.action;
    const paymentAction = owed && [owed.kind, describe(owed.card), describe(owed.target), owed.ability];
    const prompt = pending ? JSON.stringify([pending.kind, publicText(pending.label), describe(pending.source),
      selected, pending.amount, pending.reward, pending.min, pending.max, pending.orientation,
      pending.redistribution?.resource, pending.forgeColor, intention, paymentAction]) : '';
    const permissions = new Map((view.permissions ?? []).map(p => [p.id,p]));
    const countNames = result.legalActions.some(r => r.action.kind === 'choose');
    const matches = new Map();
    if (countNames) {
      for (const {card,zone} of rows.values()) {
        const group = zone === 1 ? 0 : zone === 3 || zone === 4 ? 1 : zone === 8 || zone === 9 ? 2 : -1;
        if (group < 0) continue;
        for (const word of new Set([card.spec?.name, ...(card.spec?.traits ?? [])])) {
          if (!word) continue;
          if (!matches.has(word)) matches.set(word, [0,0,0]);
          matches.get(word)[group]++;
        }
      }
    }
    const zeroIcons = Array(ICONS.length).fill(0);
    function bonus(id) {
      const r = rows.get(id);
      if (!r) return zeroIcons;
      if (!r.counts) r.counts = ICONS.map(icon => r.icons.filter(v => v === icon).length / 4);
      return r.counts;
    }
    const candidates = result.candidates.map((c, i) => {
      const legal = result.legalActions[i], a = legal.action;
      const opt = optionsById.get(a.kind === 'order' ? 'order-' + a.index : a.option);
      const pay = a.kind === 'payForge' ? a.source : undefined;
      const src = a.card ?? (pay ? pay.split(':').at(-1) : a.source) ?? pending?.source;
      const dst = a.target ?? a.copy ?? a.otherHalf ?? opt?.source ?? (rows.has(a.option) ? a.option : undefined);
      const p = permissions.get(a.permission);
      let branch = '';
      if (a.kind === 'choose') {
        branch = publicText(a.option);
        // A qualified entity option may carry a different public label for the same source.
        if (opt?.label && opt.label !== a.option) {
          branch += ' ' + publicText(opt.label);
        }
      } else if (a.kind === 'order') branch = publicText(opt?.label);
      else if (pay) branch = pay.split(':')[0];
      else if (legal.useDescription) branch = publicText(legal.useDescription.label);
      let meaning = '';
      if (a.slot) {
        const slot = view.prophecies?.find(s => s.id === a.slot);
        if (!slot) throw Error('Missing public prophecy faces');
        meaning = JSON.stringify([slot.faces[a.face], slot.faces[1-a.face], slot.faces[slot.face],
          slot.active, slot.count, slot.namedHouse]);
      } else if (p) meaning = JSON.stringify([describe(p.source), p.mode, p.remaining, p.uniqueRemaining,
        p.filter, p.bound?.map(simple).sort(), p.used?.map(simple).sort()]);
      else if (a.permission != null) throw Error('Missing public permission');
      if (a.otherHalf || a.copy) meaning = JSON.stringify([meaning, describe(a.otherHalf), describe(a.copy)]);
      const role = id => code(describe(id));
      const position = /^position-(\d+)$/.exec(a.option);
      const found = matches.get(a.option) ?? [0,0,0];
      const assignments = pending?.redistribution?.assigned ?? pending?.damagePreview?.assigned;
      const extras = [...code(branch && meaning ? JSON.stringify([branch, meaning]) : branch || meaning), ...role(src), ...role(dst),
        ...code(prompt || (branch ? meaning : '')), ...bonus(src), ...bonus(dst),
        ...decks[view.you].map(deck => (deck.get(a.option) ?? 0)/4), ...found.map(n => n/4),
        position ? (+position[1]+1)/36 : 0, selected.length/8,
        (assignments?.[dst] ?? 0)/8, (pending?.payment?.[pay] ?? 0)/8,
        (pending?.paymentSources?.[pay] ?? view.players[view.you].forgeSources?.[pay] ?? 0)/8,
        (p?.remaining ?? 0)/6, (p?.uniqueRemaining ?? 0)/6];
      return { ...c, values: c.values.concat(extras) };
    });
    return { ...result, candidates };
  }
  return { ...base, encode };
}
