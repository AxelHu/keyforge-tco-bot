// Attach only the acting player's observation at house selection. The ordinary
// two-seat referee continues to own game transitions and private event streams.
import assert from 'node:assert/strict';
import { writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
const prepared = (file) => pathToFileURL(resolve(process.env.KF_PREPARED, file)).href;
const { LearningSession } = await import(prepared('training/node/session.mjs'));
const reset = LearningSession.prototype.reset;
const response = LearningSession.prototype.response;
LearningSession.prototype.reset = function (options) {
  assert.equal(options.teacher_labels, false);
  assert.deepEqual(options.teacher_seats, []);
  const sheets = options.deck_indices.map(i => this.runtime.pool.decks[i]);
  this.publicExpansions = sheets.map(deck => deck.legacyPrintings || deck.anomalyPrintings ? null : (deck.expansion ?? 341));
  if (process.env.KF_PUBLIC_REGISTRATION) {
    this.registrationIds = sheets.map(sheet => sheet.id);
    writeFileSync(process.env.KF_PUBLIC_REGISTRATION, JSON.stringify(sheets));
  }
  return reset.call(this, options);
};
LearningSession.prototype.response = function (id) {
  const reply = response.call(this, id);
  if (reply.terminated || reply.truncated || this.state.phase !== 'house' || reply.candidates.length < 2) return reply;
  const seat = this.state.activePlayer;
  const menu = this.encoded[seat].legalActions;
  if (menu.every(row => row.action.kind === 'house')) {
    const view = this.runtime.engine.observe(this.state, seat);
    assert.equal(view.you, seat);
    assert.ok(!view.players[1 - seat].hand && !view.players[1 - seat].archives);
    writeFileSync(process.env.KF_PUBLIC_PREVIEW, JSON.stringify({
      view, command: this.metrics.commands, expansions: this.publicExpansions,
      registrationIds: this.registrationIds, houses: menu.map(row => row.action.house),
    }));
  }
  return reply;
};
await import(prepared('training/v3/batched_node/encoding_worker.mjs'));
