/** Verify the released referee and bind a local starter curriculum. */
import fs from 'node:fs';
import path from 'node:path';
import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {fileURLToPath} from 'node:url';
import {loadRuntime} from './prepared/training/v3/node/runtime.mjs';
const root = path.dirname(fileURLToPath(import.meta.url));
const prepared = path.join(root, 'prepared');
const cache = path.join(root, '.local');
const assets = path.resolve(process.argv[2] ?? path.join(cache, 'assets'));
const manifest = JSON.parse(fs.readFileSync(path.join(root, 'release.json')));
const name = 'referee-v1.4.tar.gz';
const archive = path.join(assets, name);
const hash = data => createHash('sha256').update(data).digest('hex');
const expected = manifest.files[name];
if (hash(fs.readFileSync(archive)) !== expected) throw Error('Frozen referee checksum mismatch');
fs.mkdirSync(cache, {recursive:true});
const data = path.join(cache, expected);
if (!fs.existsSync(data)) {
  const temp = fs.mkdtempSync(path.join(cache, 'referee-'));
  try {
    execFileSync('tar', ['-xzf', archive, '-C', temp]);
    try { fs.renameSync(temp, data); }
    catch (error) { if (!fs.existsSync(data)) throw error; }
  } finally { fs.rmSync(temp, {recursive:true, force:true}); }
}
const write = (file, data) => {
  const temp = file + '.' + process.pid + '.tmp';
  fs.writeFileSync(temp, JSON.stringify(data, null, 2) + '\n');
  fs.renameSync(temp, file);
};
const input = path.join(data, 'inputs');
const base = {...JSON.parse(fs.readFileSync(path.join(data, 'settings.json'))),
  runtime_root: path.join(input, 'runtime'), source_manifest: path.join(input, 'source.json'),
  pool_path: path.join(input, 'pool.json')};
const example = path.join(cache, 'curriculum');
fs.mkdirSync(example, {recursive: true});
fs.mkdirSync(path.join(prepared, 'bin'), {recursive: true});
const node = path.join(prepared, 'bin/node');
if (!fs.existsSync(node)) fs.symlinkSync(process.execPath, node);
if (fs.realpathSync(node) !== fs.realpathSync(process.execPath)) throw Error('Prepared Node executable differs from the current one');
write(path.join(prepared, 'config.json'), base);
const examplePool = path.join(example, 'pool.json');
fs.copyFileSync(path.join(data, 'example/pool.json'), examplePool);
write(path.join(example, 'config.json'), {...base, pool_path: examplePool});
const runtime = await loadRuntime(path.join(example, 'config.json'));
const worker = path.join(prepared, 'training/v3/batched_node/encoding_worker.mjs');
const source = hash(JSON.stringify(['kf-v3-shared-observation-source-v1', runtime.metadata.source_id, hash(fs.readFileSync(worker))]));
const groups = JSON.parse(fs.readFileSync(path.join(data, 'example/groups.json')));
write(path.join(example,'curriculum.json'), {schema:'kf-all-sets-curriculum-v1',
  base_pool_hash:hash(fs.readFileSync(base.pool_path)),pool_hash:runtime.metadata.pool_hash,source_id:source,
  runtime_id:hash(JSON.stringify(['kf-v3-shared-observation-runtime-v1',runtime.metadata.runtime_id,source])),
  splits:Object.fromEntries([['old_train','train'],['validation','validation'],['test','test'],['probe','probe']].map(([key,split])=>[key,Object.values(groups).flatMap(g=>g[split])])),
  set_groups:groups});
console.log('Prepared the reference engine and', Object.values(groups).reduce((n,g)=>n+g.train.length,0), 'training decks.');
