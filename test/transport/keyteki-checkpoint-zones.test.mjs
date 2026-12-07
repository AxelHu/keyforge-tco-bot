import assert from 'node:assert/strict';
import test from 'node:test';
import { encodeCheckpointMenu } from '../../mica/adapter/keyteki-checkpoint-menu.mjs';

const capture = {encode: view => ({view, candidates:[], legalActions:[]})};
test('trained pile order and readiness preserve physical button bindings and the original player view', () => {
  const card = id => ({id, ready:true});
  const hand=card('hand'), latest=card('latest'), older=card('older'), board=card('board');
  const empty = () => ({battleline:[],artifacts:[],discard:[],purged:[]});
  const key = 'native-click-newest';
  const wire={you:0,players:[{...empty(),hand:[hand],battleline:[board],discard:[latest,older]},empty()],
    resolving:[board],promptCards:[latest],legalActions:[{id:key,action:{kind:'select',target:'latest'}}]};
  const scored=encodeCheckpointMenu(capture,wire).view;
  assert.deepEqual(scored.players[0].discard.map(c=>c.id),['older','latest']);
  assert.equal(scored.players[0].hand[0].ready,false);
  assert.equal(scored.promptCards[0].ready,false);
  assert.equal(scored.players[0].battleline[0].ready,true);
  assert.equal(scored.resolving[0].ready,true);
  assert.equal(scored.legalActions[0].id,key);
  assert.equal(scored.legalActions[0].action.target,'latest');
  assert.equal(scored.players[1].hand,undefined);
  assert.equal(wire.players[0].discard[0],latest);
  assert.equal(wire.players[0].hand[0].ready,true);
});
