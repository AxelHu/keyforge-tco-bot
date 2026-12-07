"""Launch and stop one time-limited Linux probe; leave a transfer window before the provider deadline."""
import argparse
import ctypes
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[3]


def proc_stat(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text(errors='replace').rsplit(')', 1)[1].split()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    return {'state': fields[0], 'parent': int(fields[1]), 'group': int(fields[2]), 'start_ticks': int(fields[19]),
            'rss_bytes': max(0, int(fields[21])) * os.sysconf('SC_PAGE_SIZE')}


def descendants(root):
    children = {}
    for path in Path('/proc').iterdir():
        if path.name.isdecimal():
            row = proc_stat(path.name)
            if row:
                children.setdefault(row['parent'], []).append((int(path.name), row))
    result = []
    parents = [root]
    while parents:
        for pid, row in children.get(parents.pop(), []):
            parents.append(pid)
            if row['state'] != 'Z':
                result.append((pid, row))
    return result


def signal_groups(groups, sig):
    for group in groups:
        try:
            os.killpg(group, sig)
        except ProcessLookupError:
            pass


def cleanup(child):
    # Let the benchmark write a partial report, then clean its separate actor sessions.
    # The launcher is a Linux subreaper so even detached/reparented actors stay in its tree.
    signal_groups({child.pid}, signal.SIGTERM)
    start = time.monotonic()
    sent_term = set()
    while True:
        rows = descendants(os.getpid())
        elapsed = time.monotonic() - start
        if not rows or elapsed >= 8:
            break
        groups = {row['group'] for _, row in rows}
        if elapsed >= 5:
            signal_groups(groups, signal.SIGKILL)
        elif elapsed >= 2:
            signal_groups(groups - sent_term, signal.SIGTERM)
            sent_term |= groups
        time.sleep(0.1)
    child.wait(timeout=2)
    try:
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        pass
    return len(descendants(os.getpid()))


def report(path, payload):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(payload, indent=2) + '\n')
    temp.replace(path)


def run(args):
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not command or args.seconds <= 0 or args.interval <= 0 or args.reserve_seconds < 0 or args.min_free_mib < 0:
        raise SystemExit('Supply a command and valid probe limits')
    started = time.monotonic()
    available = args.deadline_epoch - time.time() - args.reserve_seconds
    if available <= 0:
        raise SystemExit('The transfer/release window has begun')
    cutoff = started + min(args.seconds, available)
    args.log_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    output = args.log_dir
    required_free = int(args.min_free_mib * 1024**2)
    if shutil.disk_usage(output).free < required_free:
        raise SystemExit('Probe filesystem below the configured free-space floor')
    env = os.environ.copy()
    env['PATH'] = str(ROOT / 'bin') + os.pathsep + env['PATH']
    env['PYTHONPATH'] = os.pathsep.join(filter(None, [str(ROOT / 'deps'), env.get('PYTHONPATH')]))
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    canceled = None

    def stop(signum, _frame):
        nonlocal canceled
        canceled = signal.Signals(signum).name

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    peaks = 0
    lowest_free = shutil.disk_usage(output).free
    ended = 'child_exit'
    # PR_SET_CHILD_SUBREAPER keeps orphaned grandchildren attributable to this probe.
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), 'Could not become a Linux child subreaper')
    with (output / 'command.log').open('xb') as log, (output / 'resources.jsonl').open('x', buffering=1) as samples:
        child = subprocess.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            launch = {'launcher_pid': os.getpid(), 'launcher_start_ticks': proc_stat(os.getpid())['start_ticks'],
                      'process_group': child.pid, 'start_epoch': time.time(), 'seconds_requested': args.seconds,
                      'deadline_epoch': args.deadline_epoch, 'transfer_release_reserve_s': args.reserve_seconds}
            report(output / 'launch.json', launch)
            next_sample = started
            while child.poll() is None:
                now = time.monotonic()
                if canceled or now >= cutoff or time.time() >= args.deadline_epoch - args.reserve_seconds:
                    ended = canceled or 'timeout'
                    break
                if now >= next_sample:
                    group = descendants(os.getpid())
                    rss = sum(row['rss_bytes'] for _, row in group)
                    free = shutil.disk_usage(output).free
                    peaks = max(peaks, rss)
                    lowest_free = min(lowest_free, free)
                    sample = {'elapsed_s': round(now - started, 3), 'processes': len(group),
                              'sum_rss_bytes': rss, 'filesystem_free_bytes': free}
                    samples.write(json.dumps(sample) + '\n')
                    if free < required_free:
                        ended = 'storage_floor'
                        break
                    next_sample = now + args.interval
                time.sleep(min(0.2, max(0, next_sample - time.monotonic()), max(0, cutoff - time.monotonic())))
        finally:
            remaining = cleanup(child)
            final = {'end': ended, 'command_exit': child.returncode, 'live_descendants_after_cleanup': remaining,
                     'wall_s': time.monotonic() - started, 'sampled_peak_tree_sum_rss_bytes': peaks,
                     'lowest_sampled_filesystem_free_bytes': lowest_free, 'sample_interval_s': args.interval}
            report(output / 'result.json', final)
    print(json.dumps(final))
    if remaining:
        return 1
    if ended == 'timeout':
        return 124
    if ended != 'child_exit':
        return 1
    return child.returncode if child.returncode >= 0 else 128 - child.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    launch = commands.add_parser('run')
    launch.add_argument('--log-dir', required=True, type=Path)
    launch.add_argument('--seconds', required=True, type=int)
    launch.add_argument('--deadline-epoch', required=True, type=int, help='Deadline set by the host-side controller')
    launch.add_argument('--reserve-seconds', type=int, default=900)
    launch.add_argument('--interval', type=float, default=5)
    launch.add_argument('--min-free-mib', type=int, default=512)
    launch.add_argument('command', nargs=argparse.REMAINDER)
    halt = commands.add_parser('stop')
    halt.add_argument('--log-dir', required=True, type=Path)
    args = parser.parse_args()
    if args.action == 'run':
        return run(args)
    record = json.loads((args.log_dir / 'launch.json').read_text())
    proc = proc_stat(record['launcher_pid'])
    if proc and proc['start_ticks'] == record['launcher_start_ticks']:
        os.kill(record['launcher_pid'], signal.SIGTERM)
    elif not (args.log_dir / 'result.json').is_file():
        raise SystemExit('Launcher identity changed; check live instance at the provider')
    return 0


if __name__ == '__main__':
    sys.exit(main())
