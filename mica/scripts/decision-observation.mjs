// Extend only information already present in this seat's observation.
import { createHash } from 'node:crypto';
const zones = ['hand','deck','archives','discard','battleline','artifacts','upgrades','purged','resolving','under','prophecy'];
const operations = ['capture','damage','returnHand','exhaust','discard','ward','archive','purge','power','shuffleDeck',
  'ready','reap','fight','destroy','play','use','steal','gain','heal','move','forge','draw'];
export const DECISION_CARD_DIM = 72;
function fingerprint(values, offset, data) {
  if (data == null || data === '') return;
  const bytes = createHash('sha256').update(JSON.stringify(data)).digest();
  for (let i = 0; i < 8; i++) values[offset+i] = (bytes[i] - 127.5) / 127.5;
}

export function withDecisionContext(base) {
  return { ...base, encode(view, command, options = {}) {
    const result = base.encode(view, command, options);
    const common = Array(DECISION_CARD_DIM).fill(0);
    const prompt = view.pending;
    if (prompt) {
      common[36] = 1;
      common[37] = Number(prompt.actor === view.you);
      const intent = prompt.intent;
      if (intent) {
        common[38 + operations.indexOf(intent.operation) + 1] = 1;
        fingerprint(common, 62, [intent.kind, intent.operation, intent.rule, intent.mode, intent.duration,
          intent.target == null ? null : intent.target === view.you, intent.ability, intent.path, intent.slot]);
      }
    }
    const history = [];
    for (const event of (view.knowledge ?? []).slice(options.knowledgeFrom ?? 0))
      for (const [index, card] of event.cards.entries()) history.push({ event, card, index });
    let cursor = 0;
    const cards = result.event.cards.map(row => {
      const extra = common.slice();
      if (row.zone === 22 || row.zone === 23) {
        // The legacy printer can omit an unknown definition. Match only records it emitted.
        let entry;
        while (cursor < history.length) {
          const item = history[cursor++];
          if (base.definitionIndex(item.card) === row.card_id && (item.card.owner === view.you ? 22 : 23) === row.zone) {
            entry = item;
            break;
          }
        }
        if (!entry) throw Error('Unmatched historical revelation token');
        const {card, event, index} = entry;
        const zone = zones.indexOf(card.zone);
        extra[zone+1] = 1;
        extra[12] = Number(event.audience === 'all');
        extra[13] = Number(event.historicalOnly === true);
        extra[14] = (index+1) / 36;
        extra[15] = Math.log1p(Math.max(0, event.revision ?? 0)) / 10;
        extra[16] = Math.log1p(Math.max(0, (view.turn ?? 0) - event.turn)) / 6;
        fingerprint(extra, 18, event.label);
        if (zone < 0) fingerprint(extra, 26, card.zone);
      }
      return { ...row, values: row.values.concat(extra) };
    });
    return { ...result, event: { ...result.event, cards } };
  }};
}
