// Board rows for Mica's 54-wide public card encoder. Zones 26/27 mean own/opposing
// prophecy. A row binds the public conditions to this slot's visible Fate card.
import { createHash } from 'node:crypto';

const faces = [
  ['ask-again-later', 'start'], ['bad-omen', 'end'], ['expect-the-unexpected', 'shuffle'],
  ['fate-laughs-at-your-plans', 'archives'], ['forge-ahead-with-confidence', 'forge'],
  ['go-forth-and-conquer', 'fight'], ['heads-i-win', 'play', 'end'],
  ['it-only-gets-worse', 'steal'], ['look-how-far-you-ve-come', 'play'],
  ['outlook-not-so-good', 'house'], ['overreach', 'reap'], ['signs-point-to-yes', 'end'],
  ['stars-aligned', 'start'], ['tails-you-lose', 'play', 'end'], ['the-cards-will-tell', 'draw'],
  ['the-early-bird', 'end'], ['the-end-is-nigh', 'destroy'], ['the-second-mouse', 'end'],
  ['treat-each-action-as-your-last', 'play'], ['trust-your-feelings', 'house'],
  ['wasteful-regret', 'discard'], ['wounds-into-wisdom', 'damage'],
];
const faceIndex = new Map(faces.map(([face], i) => [face, i]));
const events = ['start', 'end', 'house', 'shuffle', 'archives', 'forge', 'fight', 'reap',
  'play', 'steal', 'draw', 'destroy', 'discard', 'damage'];
const houses = ['brobnar','dis','logos','mars','sanctum','shadows','untamed','saurian','staralliance',
  'unfathomable','ekwidon','geistoid','skyborn','redemption','ouboros','keyraken'];

function bits(values, offset, number) {
  for (let i = 0; i < 5; i++) values[offset + i] = (number >> i) & 1;
}
function rowOrder(a, b) {
  if (a.zone !== b.zone) return a.zone - b.zone;
  if (a.card_id !== b.card_id) return a.card_id - b.card_id;
  for (let i = 0; i < a.values.length; i++)
    if (a.values[i] !== b.values[i]) return a.values[i] - b.values[i];
  return 0;
}

export function withProphecyBoard(base) {
  function encode(view, command, options) {
    if (!view.prophecies?.length) return base.encode(view, command, options);
    // Protect the inherited card/target encoders as well when a transport includes
    // an unrevealed opposing child object. Its public count remains observable.
    if (view.prophecies.some(p => p.owner !== view.you && !p.revealed && p.cards?.length)) {
      view = { ...view, prophecies: view.prophecies.map(p =>
        p.owner !== view.you && !p.revealed ? { ...p, cards: undefined } : p) };
    }
    const encoded = base.encode(view, command, options);
    const rows = [];
    for (const slot of view.prophecies) {
      let front = slot.faces[slot.face], back = slot.faces[1 - slot.face];
      // On an empty inactive pair both faces can be activated. A server may
      // order the pair differently or omit its previous resting orientation.
      if (!slot.active && !slot.count && !slot.revealed && front > back) [front, back] = [back, front];
      const current = faceIndex.get(front), reverse = faceIndex.get(back);
      const named = houses.indexOf(slot.namedHouse);
      const values = Array(54).fill(0);
      if (current !== undefined) {
        values[current] = 1;
        for (const event of faces[current].slice(1)) values[27 + events.indexOf(event)] = 1;
      }
      bits(values, 22, reverse === undefined ? 0 : reverse + 1);
      bits(values, 41, named + 1);
      values[46] = Number(slot.active);
      values[47] = Number(slot.revealed);
      values[48] = slot.count;
      const activated = view.prophecyActivatedThisTurn?.[slot.owner];
      values[49] = typeof activated === 'boolean' ? Number(activated) : -1;
      if (current === undefined || reverse === undefined || (slot.namedHouse && named < 0)) {
        const unknown = createHash('sha256').update(JSON.stringify([front, back, slot.namedHouse])).digest();
        for (let i = 0; i < 4; i++) values[50 + i] = unknown[i] / 255;
      }
      const zone = slot.owner === view.you ? 26 : 27;
      if (slot.cards?.length) {
        for (const card of slot.cards) rows.push({ zone, values, card_id: base.definitionIndex(card) });
      } else rows.push({ zone, values, card_id: 0 });
    }
    return { ...encoded, event: { ...encoded.event, cards: encoded.event.cards.concat(rows.sort(rowOrder)) } };
  }
  return { ...base, encode };
}
