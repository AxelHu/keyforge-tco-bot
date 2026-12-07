import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { pathToFileURL } from 'node:url';
import { createEncoder, ENCODER_VERSION, GLOBAL_DIM, CARD_DIM, ACTION_DIM } from './encoder.mjs';
import { schemaHash } from './protocol.mjs';

const digest = (bytes) => createHash('sha256').update(bytes).digest('hex');
const DEFAULT_ALLOW = {
  allowExperimentalSets: true, allowMassMutation: true, allowDarkTidings: true,
  allowWindsOfExchange: true, allowGrimReminders: true, allowAemberSkies: true,
  allowPropheticVisions: true, allowDraconianMeasures: true, allowTokensOfChange: true,
  allowVaultMasters2025: true,
};

function inventory(root) {
  const files = [];
  function visit(directory) {
    for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
      const file = path.join(directory, entry.name);
      assert.ok(!entry.isSymbolicLink(), 'Runtime source may not contain symlinks');
      if (entry.isDirectory()) visit(file);
      else {
        assert.ok(entry.isFile(), 'Runtime source must contain regular files');
        const bytes = fs.readFileSync(file);
        files.push({ path: path.relative(root, file).split(path.sep).join('/'), bytes: bytes.length, sha256: digest(bytes) });
      }
    }
  }
  visit(root);
  files.sort((a, b) => a.path < b.path ? -1 : a.path > b.path ? 1 : 0);
  return files;
}

export async function loadRuntime(configPath) {
  const config = JSON.parse(fs.readFileSync(configPath, 'utf8'));
  assert.equal(typeof config.runtime_root, 'string', 'runtime_root is required');
  assert.equal(typeof config.pool_path, 'string', 'pool_path is required');
  const runtimeRoot = path.resolve(config.runtime_root);
  const engineRoot = path.join(runtimeRoot, 'engine');
  const policyRoot = path.join(runtimeRoot, 'policy');
  const source = { engine: inventory(engineRoot), policy: inventory(policyRoot) };
  let sourceManifest;
  if (config.source_manifest) {
    sourceManifest = JSON.parse(fs.readFileSync(config.source_manifest, 'utf8'));
    const expected = sourceManifest.sourceIdentity?.inventories ?? sourceManifest.inventories;
    assert.ok(expected?.engine && expected?.policy, 'Missing source inventories');
    for (const key of ['engine', 'policy']) {
      const rows = [...expected[key]].sort((a, b) => a.path < b.path ? -1 : a.path > b.path ? 1 : 0);
      assert.deepEqual(source[key], rows, 'Frozen ' + key + ' source changed');
    }
  }
  const poolBytes = fs.readFileSync(config.pool_path);
  const pool = JSON.parse(poolBytes);
  assert.ok(Array.isArray(pool.decks) && pool.decks.length >= 1, 'Missing deck pool');
  for (const deck of pool.decks) assert.equal(deck.cards?.length, 36, 'Pilot requires 36-card decks');
  const allow = config.allow_sets ?? sourceManifest?.sourceIdentity?.allowSets ?? sourceManifest?.allowSets ?? DEFAULT_ALLOW;
  assert.deepEqual(Object.keys(allow).sort(), Object.keys(DEFAULT_ALLOW).sort());
  assert.ok(Object.values(allow).every((value) => typeof value === 'boolean'));
  const teacherPolicy = config.teacher_policy ?? 'tactical-toc-v2';
  const load = (directory, name) => import(pathToFileURL(path.join(directory, 'src', name)).href);
  const [engine, replay, strategies, guards, catalog] = await Promise.all([
    load(engineRoot, 'core/engine.js'), load(engineRoot, 'core/replay.js'),
    load(policyRoot, 'ai/code-strategies.js'), load(policyRoot, 'ai/loop-guard.js'),
    load(policyRoot, 'knowledge/catalog.js'),
  ]);
  assert.ok(strategies.CODE_POLICY_IDS.includes(teacherPolicy), 'Unknown teacher policy');
  // Supplementary IDs are appended in release order, preserving the previous embedding rows.
  const extraRules = config.special_archon === true
    ? (await load(engineRoot, 'core/cards/special-rules.js')).SPECIAL_RULES : [];
  assert.equal(new Set(extraRules.map(r => r.id)).size, extraRules.length);
  const encoder = createEncoder(catalog.ALL_DEFINITIONS, extraRules.map(r => r.id));
  const poolHash = digest(poolBytes);
  const adapter = Object.fromEntries(['encoder.mjs', 'session.mjs', 'runtime.mjs', 'worker.mjs', 'protocol.mjs', 'package-lock.json']
    .map((name) => [name, digest(fs.readFileSync(new URL(name, import.meta.url)))]));
  const sourceId = digest(JSON.stringify({ schema: 'kf-learning-source-v1', source, adapter, allow }));
  const nodeSha256 = digest(fs.readFileSync(process.execPath));
  const runtimeId = digest(JSON.stringify({
    schema: 'kf-learning-execution-v1', sourceId, poolHash, teacherPolicy,
    node: process.version, nodeSha256, platform: process.platform, arch: process.arch,
  }));
  const metadata = {
    encoder_version: ENCODER_VERSION,
    encoder_hash: encoder.encoderHash,
    runtime_id: runtimeId,
    pool_hash: poolHash,
    node_version: process.version,
    platform: process.platform + '/' + process.arch,
    card_definitions: encoder.vocabulary,
    card_vocab_size: encoder.vocabulary.length,
    global_dim: GLOBAL_DIM,
    card_dim: CARD_DIM,
    action_dim: ACTION_DIM,
    teacher_policy: teacherPolicy,
    schema_hash: schemaHash,
    fingerprint_schema: 'kf-learning-game-v2',
    source_id: sourceId,
    node_sha256: nodeSha256,
    teacher_version: sourceManifest?.policyVersion ?? 'unversioned',
  };
  return { config, pool, engine, stateHash: replay.stateHash, allow, encoder, metadata,
    createTeacher: (seat) => strategies.createCodePolicy(teacherPolicy, seat === 0 ? 0x195fa03e : 0x9a753d11),
    getPolicyLoopGuard: guards.getPolicyLoopGuard };
}
