import type { CardDefinition } from '../contracts/observation.js';

// Verified public printings from the Fuzhou Crucible Clash card directory.
// The server resolves their effects. Keep physical UUIDs and native menu bindings intact.
const printings: readonly CardDefinition[] = [
  {
    id: 'snarri-warrior-poet', name: 'Snarri, Warrior Poet', number: '013',
    house: 'brobnar', kind: 'creature', power: 3, armor: 0, amber: 0,
    traits: ['human'], keywords: ['elusive'], unmodeled: true,
    summary: 'After a friendly creature is used to fight, draw a card.',
  },
  {
    id: 'worthy-adversaries', name: 'Worthy Adversaries', number: '039',
    house: 'brobnar', kind: 'action', power: 0, armor: 0, amber: 0, unmodeled: true,
    summary: 'Play: Deal 1 damage to 2 different enemy creatures. Exalt each damaged creature.',
  },
];

export function externalPrintedCard(raw: Record<string, unknown>): CardDefinition | undefined {
  const card = printings.find(entry => entry.id === raw.id && entry.name === raw.name);
  if (!card || raw.isToken === true || raw.facedown === true ||
      (raw.type !== undefined && raw.type !== card.kind) ||
      (raw.number !== undefined && raw.number !== card.number)) return undefined;
  return card;
}
