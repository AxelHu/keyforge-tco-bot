import type { Action, Observation, PendingView } from '../contracts/observation.js';
import { keytekiButtonMatches, keytekiPromptMatches } from './keyteki-native-semantics.js';

// The external referee opens a second menu for a fight target. It has offered
// the fight button at this point but has not yet offered a particular defender.
type CheckpointAction = Action | { kind: 'fight'; card: string; target?: never };

const branchLabels: Record<string, Record<string, string>> = {
  'broken-intent': { 'Discard archives': 'archives', 'Purge action': 'purge' },
  'sink-or-swim': { 'Random discard': 'discard', Exhaust: 'exhaust' },
};

type Option = NonNullable<PendingView['options']>[number];

// Match a complete public menu to one printed Play choice. Only the scorer uses
// its rule keys and labels. The dispatch table keeps the original button IDs.
function printedBranches(view: Observation, actions: Map<string, CheckpointAction>, options: Option[]) {
  const p = view.pending!;
  const source = [...(view.resolving ?? []), ...(view.promptCards ?? []),
    ...(view.players ?? []).flatMap(seat => [...(seat.battleline ?? []), ...(seat.artifacts ?? [])])]
    .find(c => c.id === p.source);
  if (!source || !options.length || !options.every(o => o.source === source.id)) return;
  const play = source.spec.abilities?.play;
  if (play?.length !== 1 || play[0].kind !== 'choose' || play[0].options.length !== options.length) return;
  const effect = play[0];
  const aliases = branchLabels[source.definition];
  const byKey = new Map<string, Option>();
  for (const button of options) {
    const existing = actions.get(button.id);
    const key = existing?.kind === 'choose' ? existing.option : aliases?.[button.label];
    const matches = effect.options.filter(branch => key !== undefined ? branch.key === key :
      button.label === branch.label || button.label.toLowerCase() === branch.key);
    if (matches.length !== 1 || byKey.has(matches[0].key)) return;
    byKey.set(matches[0].key, button);
  }
  const labels = new Map<string,string>();
  for (const branch of effect.options) {
    const button = byKey.get(branch.key)!;
    actions.set(button.id, { kind: 'choose', option: branch.key });
    labels.set(button.id, branch.label ?? branch.key);
  }
  return { label: effect.label, labels, intent: { kind: 'effect-choice', ability: 'play', path: [0] } as const };
}

/** Only the scorer sees these projections. Original IDs still address the
 * actual server buttons, even if canonical sorting reorders their feature rows.
 */
export function checkpointObservation(view: Observation) {
  const pending = view.pending;
  if (!pending) return view;
  // Autoresolve delegates a mandatory trigger window to the host. When actual
  // individual triggers are available, let the model choose their order.
  const triggerWindow = pending.kind === 'target' && /^Any (?:reactions|interrupts)(?: to [^?\r\n]+)?\?$/.test(pending.label ?? '');
  if (triggerWindow || pending.label === 'Which ability would you like to use?') {
    const options = pending.options ?? [];
    const auto = options.find(option => option.label === 'Autoresolve');
    const named = new Set(options.filter(option => option.abilityDefinition).map(option => option.id));
    if (auto && view.legalActions.some(row => row.action.kind === 'select' ||
        (row.action.kind === 'choose' && named.has(row.action.option)))) {
      view = { ...view, legalActions: view.legalActions.filter(row =>
        row.action.kind !== 'choose' || row.action.option !== auto.id) };
    }
  }
  if (pending.kind !== 'option' && !pending.options?.length) return view;

  const actions = new Map<string, CheckpointAction>();
  const choose = (id: string, option: string) => actions.set(id, { kind: 'choose', option });
  const options = pending.options ?? [];
  for (const option of options) {
    if (option.house) choose(option.id, option.house);
  }
  const intent = pending.intent;
  if (intent?.kind === 'house-choice' || intent?.kind === 'house-restriction') {
    for (const option of intent.options) choose(option.id, option.house);
  } else if (intent?.kind === 'infurnace-pile') {
    for (const option of intent.options) choose(option.id, option.owner === view.you ? 'self' : 'opponent');
  } else if (pending.source && pending.actor === view.you && options.length &&
             options.every(option => option.source === pending.source)) {
    if (keytekiPromptMatches(pending.label, 'choose-ability')) {
      const attacker = view.players[view.you].battleline.find(card => card.id === pending.source);
      for (const option of options) {
        if (attacker && keytekiButtonMatches(option.label, 'fight'))
          actions.set(option.id, { kind: 'fight', card: attacker.id });
      }
    } else if (pending.label === 'Choose which player discards first' && options.length === 2 &&
               options.some(o => o.label === 'Me') && options.some(o => o.label === 'Opponent')) {
      // The simulator's orderedPlayers choice uses the absolute player number.
      for (const option of options) choose(option.id, String(option.label === 'Me' ? view.you : 1 - view.you));
    } else if ((pending.label === 'Which side to you want to move this card to?' ||
                pending.label === 'Which side do you want to move this card to?') &&
               options.length === 2 && options.some(o => o.label === 'Left') && options.some(o => o.label === 'Right')) {
      for (const option of options) choose(option.id, option.label.toLowerCase());
    } else if (pending.label === 'Which flank do you want to place this creature on?' &&
               view.players[view.you].hand?.some(card => card.id === pending.source && card.spec.deploy)) {
      for (const option of options) {
        if (option.label === 'Deploy Left') choose(option.id, 'left');
        if (option.label === 'Deploy Right') choose(option.id, 'right');
      }
    }
  }
  const printed = (pending.kind === 'option' && pending.actor === view.you &&
    (pending.label === 'Select one' || intent?.kind === 'infurnace-pile' || intent?.kind === 'effect-choice'))
    ? printedBranches(view, actions, options) : undefined;
  const playerOrder = pending.label === 'Choose which player discards first';
  const modelOptions = options.map(button => {
    let action = actions.get(button.id);
    // Keyteki numbers menu buttons by display order, including named triggers.
    // A public label survives button reordering. Typed rule keys take priority.
    if (!action && /^keyteki-button-\d+$/.test(button.id) && button.label) {
      choose(button.id, button.abilityDefinition ?? button.label);
      action = actions.get(button.id);
    }
    const key = action?.kind === 'choose' ? action.option : button.id;
    const label = printed?.labels.get(button.id) ?? (playerOrder && action?.kind === 'choose'
      ? (key === String(view.you) ? 'Active player first' : 'Other player first') : button.label);
    // In the wire projection, source often means the card asking the question.
    // The training encoder treats an option's source as a physical target.
    const {source, ...rest} = button;
    return { ...rest, id: key, label, ...(source && source !== pending.source ? {source} : {}) };
  });
  if (!actions.size && !modelOptions.some((o,i) => o.source !== options[i].source)) return view;
  return {
    ...view,
    pending: { ...pending, options: modelOptions,
      ...(printed ? { label: printed.label, intent: { ...printed.intent, path: [0] } } :
        playerOrder && actions.size ? { label: 'Choose which eligible player resolves first' } : {}) },
    legalActions: !actions.size ? view.legalActions : view.legalActions.map(row => {
      const replacement = row.action.kind === 'choose' && actions.get(row.action.option);
      return replacement ? { ...row, action: replacement } : row;
    }),
  };
}
