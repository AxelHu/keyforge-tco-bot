/** Exercise a running actor on a small, public mid-game house choice. */
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {createLocalActor} from '../tools/keyteki-local-actor.mjs';
const [socket, model = 'main-50789'] = process.argv.slice(2);
if (!socket) throw Error('Usage: node mica/demo.mjs SOCKET [MODEL]');
const release = JSON.parse(readFileSync(new URL('./release.json', import.meta.url)));
const sha256 = release.files[release.models[model].actor];
function board(houses) {
  return {houses, amber: 3, keys: [], keyCost: 6, chains: 0, deckList: [], deckCount: 20,
    handCount: 0, archiveCount: 0, battleline: [], discard: [], artifacts: [], upgrades: [], purged: []};
}
const own = {...board(['brobnar','dis','logos']), hand: [], archives: []};
const opponent = board(['dis','shadows','untamed']);
const observation = {
  schemaVersion: 2, revision: 0, turn: 5, you: 0, firstPlayer: 0, activePlayer: 0, phase: 'house',
  activeHouse: null, turnUsage: {}, handOperations: 0, playedThisTurn: 0, creaturesPlayedThisTurn: 0,
  players: [own, opponent], resolving: [], promptCards: [], underCards: [], spanglerCards: [],
  controlLayers: [], nextReady: [], leaveEffects: [], pending: null, lasting: [], permissions: [],
  cardEffects: [], knowledge: [], houseRestrictions: [], futureHouseRestrictions: [], winner: null,
  publicCounters: {playedByHouse: {}, discardedHouses: [[],[]], creaturesPlayedLastTurn: [0,0],
    enemyFightDeaths: 0, creaturesUsed: []},
  legalActions: own.houses.map(house => {
    const action = {kind: 'house', house};
    return {id: JSON.stringify(action), action};
  }),
};
const actor = createLocalActor({socket, sha256});
const key = createHash('sha256').update(JSON.stringify(observation)).digest('hex');
const result = await actor.choose({matchId: 'public-demo', observation}, key);
assert.ok(observation.legalActions.some(a => a.id === result.actionId));
console.log(model, result.receipt.kind, result.actionId);
