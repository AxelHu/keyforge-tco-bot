"""Prepare an extracted Linux x86_64 probe and verify its frozen v3 worker without playing a game."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[3]


def extract_locked_modules():
    module_dir = ROOT / 'training/node/node_modules'
    lock = json.loads((ROOT / 'training/node/package-lock.json').read_text())
    with TemporaryDirectory(dir=module_dir.parent) as tmp:
        modules = Path(tmp) / 'node_modules'
        for name, package in lock['packages'].items():
            if not name:
                continue
            file = ROOT / 'vendor' / package['resolved'].split('/')[-1]
            integrity = 'sha512-' + base64.b64encode(hashlib.sha512(file.read_bytes()).digest()).decode()
            if integrity != package['integrity']:
                raise ValueError(f'Npm lock mismatch: {name}')
            with tarfile.open(file) as archive:
                for member in archive:
                    path = Path(member.name)
                    if path.parts[:1] != ('package',) or '..' in path.parts or not member.isfile():
                        raise ValueError(f'Unexpected locked npm member: {member.name}')
                    dest = Path(tmp) / name / Path(*path.parts[1:])
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(archive.extractfile(member).read())
        if module_dir.exists():
            # A host may fix CUDA and retry preflight after the first offline install.
            expected = {p.relative_to(modules): p.read_bytes() for p in modules.rglob('*') if p.is_file()}
            installed = {p.relative_to(module_dir): p.read_bytes() for p in module_dir.rglob('*') if p.is_file()}
            if expected != installed:
                raise ValueError('Installed Node modules differ from locked archives')
        else:
            modules.rename(module_dir)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cpu-only', action='store_true', help='Verify bundle packaging on a CPU host')
    args = parser.parse_args()
    subprocess.run(['sha256sum', '--check', '--status', 'MANIFEST.sha256'], cwd=ROOT, check=True)
    extract_locked_modules()
    wheel, = (ROOT / 'vendor').glob('protobuf-*.whl')
    deps = ROOT / 'deps'
    subprocess.run([sys.executable, '-m', 'pip', '--isolated', '--disable-pip-version-check', 'install',
                    '--no-index', '--no-deps', '--no-compile', '--upgrade', '--target', str(deps), str(wheel)], check=True)
    os.environ['PATH'] = str(ROOT / 'bin') + os.pathsep + os.environ['PATH']
    sys.path[:0] = [str(deps), str(ROOT / 'training/python'), str(ROOT / 'training')]
    import google.protobuf
    import numpy
    from train import file_hash, read_plan
    import torch
    from comparison.matrix import validate_pool
    from kf_learning.protocol import RefereeClient
    from v3.learner.checkpoint import sources_hash

    contract = json.loads((ROOT / 'inputs/contract.json').read_text())
    config = {'runtime_root': str(ROOT / 'inputs/runtime'), 'source_manifest': str(ROOT / 'inputs/source.json'),
              'pool_path': str(ROOT / 'inputs/pool.json'), 'teacher_policy': contract['teacher_policy'],
              'allow_sets': contract['allow_sets']}
    config_path = ROOT / 'config.json'
    config_path.write_text(json.dumps(config, indent=2) + '\n')
    source = sources_hash()
    plan_path = ROOT / 'training/v3/pilot-manifest.json'
    if source != contract['training_sources_sha256'] or file_hash(plan_path) != contract['plan_sha256']:
        raise ValueError('Training source or deck split differs from the benchmark reference')
    plan, _ = read_plan(plan_path)
    validate_pool(plan, json.loads((ROOT / 'inputs/pool.json').read_text()))
    with RefereeClient('node', ROOT / 'training/v3/node/worker.mjs', config_path,
                       ROOT / 'hello.log', timeout=30) as client:
        expected = contract['environment']
        diffs = {name: [expected[name], client.metadata.get(name)]
                 for name in expected if client.metadata.get(name) != expected[name]}
        if diffs:
            raise ValueError(f'Frozen worker identity differs: {diffs}')
        metadata = client.metadata
    # A tiny calculation catches e.g. a CPU-only Torch wheel or a missing CUDA architecture.
    cuda = None
    if not args.cpu_only:
        a = torch.ones((16, 16), device='cuda', requires_grad=True)
        (a @ a).sum().backward()
        torch.cuda.synchronize()
        if a.grad[0, 0].item() != 32:
            raise RuntimeError('CUDA matrix multiply/backward failed')
        cuda = torch.cuda.get_device_name(0)
    report = {'python': platform.python_version(), 'torch': str(torch.__version__),
              'numpy': numpy.__version__, 'protobuf': google.protobuf.__version__, 'cuda_build': torch.version.cuda,
              'cuda_device': cuda, 'training_sources_sha256': source, 'worker': metadata, 'games': 0}
    (ROOT / 'ready.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report))


if __name__ == '__main__':
    main()
