// Record suspicious turns without changing legality, inference, rewards, or the episode.
import { appendFileSync, mkdirSync } from 'node:fs';
import path from 'node:path';

export function installTurnAnomalyStats(Session, directory) {
  try { mkdirSync(directory, { recursive: true }); }
  catch (error) {
    console.error('turn statistics disabled:', error.message);
    return;
  }
  const file = path.join(directory, 'turns-' + process.pid + '.jsonl');
  const reset = Session.prototype.reset;
  const accepted = Session.prototype.accepted;
  Session.prototype.reset = function (spec) {
    reset.call(this, spec);
    this.turnStats = { seed: spec.seed, decks: spec.deck_indices, firstPlayer: spec.first_player, turn: null };
  };
  Session.prototype.accepted = function (index) {
    const s = this.state, stats = this.turnStats;
    const n = this.metrics.commands + 1, seat = s.activePlayer, turn = s.turn;
    if (turn !== stats.turn) {
      Object.assign(stats, { turn, start: n, lastId: null, lastSource: null, lastSeat: -1, repeat: 0, longest: 0, detail: null, flagged: false });
    }
    const action = this.encoded[seat].legalActions[index];
    const source = s.pending?.source;
    if (source != null && action.id === stats.lastId && seat === stats.lastSeat && source === stats.lastSource) {
      stats.repeat++;
    } else {
      stats.repeat = source == null ? 0 : 1;
      stats.lastId = action.id;
      stats.lastSource = source;
      stats.lastSeat = seat;
    }
    if (stats.repeat > stats.longest) {
      stats.longest = stats.repeat;
      if (stats.repeat >= 32 && (stats.repeat === 32 || !stats.detail || stats.detail.start !== n - stats.repeat + 1)) {
        stats.detail = { start: n - stats.repeat + 1, seat, source, sourceDefinition: s.cards[source]?.definition,
          kind: action.action.kind, target: action.action.target, targetDefinition: s.cards[action.action.target]?.definition };
      }
    }
    accepted.call(this, index);
    const commands = n - stats.start + 1;
    if (commands < 128 && stats.longest < 32) return;
    const stop = this.stopReason();
    const ended = this.state.turn !== turn || Boolean(stop);
    if (stats.flagged && !ended) return;
    stats.flagged = true;
    const row = { seed: stats.seed, decks: stats.decks, firstPlayer: stats.firstPlayer, turn,
      stage: ended ? 'closed' : 'flagged', firstCommand: stats.start, lastCommand: n, commands,
      longestRepeatedSelection: stats.longest, selection: stats.detail, stop };
    try { appendFileSync(file, JSON.stringify(row) + '\n'); }
    catch (error) { if (!this.turnStatsWriteError) { console.error('turn statistics:', error.message); this.turnStatsWriteError = true; } }
  };
}
