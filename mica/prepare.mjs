/** Bind an independently supplied compatible referee and build its starter curriculum. */
import fs from 'node:fs';
import path from 'node:path';
import {createHash} from 'node:crypto';
import {fileURLToPath} from 'node:url';
import {loadRuntime} from './prepared/training/v3/node/runtime.mjs';
const root = path.dirname(fileURLToPath(import.meta.url));
const prepared = path.join(root, 'prepared');
const cache = path.join(root, '.local');
if (process.argv.length !== 3) throw Error('Usage: node mica/prepare.mjs PATH_TO_REFEREE_BUNDLE');
const data = fs.realpathSync(process.argv[2]);
const hash = data => createHash('sha256').update(data).digest('hex');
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
write(path.join(example, 'config.json'), {...base, pool_path: path.join(data, 'example/pool.json')});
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
