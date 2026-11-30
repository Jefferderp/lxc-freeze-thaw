#!/usr/bin/env python3
"""Tag-selected Proxmox heater control. Historical filename retained for callers."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


class ControlError(RuntimeError):
    pass


def active_config(text):
    config = {}
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith('['):
            break
        if not line or line.startswith('#'):
            continue
        assignment = re.fullmatch(r'(lxc\.[^\s:=]+)\s*[:=]\s*(.*)', line)
        if assignment:
            key, value = assignment.groups()
        else:
            key, sep, value = line.partition(':')
            if not sep:
                raise ControlError(f'Malformed Proxmox configuration line: {line!r}')
            key = key.strip()
        value = value.strip()
        if key.startswith('lxc.'):
            config.setdefault(key, []).append(value)
        elif key in config:
            raise ControlError(f'Duplicate configuration key: {key}')
        else:
            config[key] = value
    return config


def fingerprint(guest):
    return hashlib.sha256(json.dumps(guest['config'], sort_keys=True).encode()).hexdigest()


def discover(root, tag=None, guest_id=None, kind=None):
    guests = []
    for guest_kind, directory in [('lxc', 'lxc'), ('qemu', 'qemu-server')]:
        base = root / directory
        if not base.is_dir():
            raise ControlError(f'Missing local Proxmox configuration directory: {base}')
        for path in sorted(base.glob('*.conf')):
            if not re.fullmatch(r'[0-9]+', path.stem):
                continue
            config = active_config(path.read_text())
            if config.get('template') == '1':
                continue
            if guest_id is not None:
                if int(path.stem) != guest_id or (kind and guest_kind != kind):
                    continue
            elif tag not in [t.strip() for t in config.get('tags', '').split(';')]:
                continue
            guests.append({'kind': guest_kind, 'id': int(path.stem), 'name':
                           config.get('hostname', config.get('name', path.stem)), 'config': config})
    guests.sort(key=lambda g: (g['id'], g['kind']))
    if not guests:
        raise ControlError(f'No local non-template guests matched {guest_id if guest_id is not None else tag!r}')
    if len({g['id'] for g in guests}) != len(guests):
        raise ControlError('Duplicate guest ID across local LXC/QEMU configuration')
    return guests


class GuestControl:
    def __init__(self, run, node, cgroups=Path('/sys/fs/cgroup/lxc'), timeout=15.0):
        self.run, self.node, self.cgroups, self.timeout = run, node, cgroups, timeout

    def state(self, guest):
        if guest['kind'] == 'lxc':
            base = self.cgroups / str(guest['id'])
            request = (base / 'cgroup.freeze').read_text().strip()
            events = dict(line.split() for line in (base / 'cgroup.events').read_text().splitlines())
            if events.get('populated') != '1':
                raise ControlError(f"LXC {guest['id']}: cgroup not confirmed populated; guest may be stopped")
            completed = events.get('frozen')
            if request not in ('0', '1') or completed not in ('0', '1'):
                raise ControlError(f"LXC {guest['id']}: invalid cgroup state")
            return {'state': ('paused' if completed == '1' else 'running')
                    if request == completed else 'transitioning', 'pid': None}
        from heater_gpu import GPUError, qemu_state
        try:
            return qemu_state(self.run, self.node, guest['id'])
        except GPUError as exc:
            raise ControlError(str(exc)) from exc

    def verify(self, guest, action):
        wanted = 'paused' if action == 'freeze' else 'running'
        deadline = time.monotonic() + self.timeout
        while True:
            actual = self.state(guest)['state']
            if actual == wanted:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ControlError(f"{guest['kind']} {guest['id']}: timed out waiting for {wanted}; got {actual}")
            time.sleep(min(.05, remaining))

    def change(self, guest, action):
        before = self.state(guest)['state']
        wanted = 'paused' if action == 'freeze' else 'running'
        if before != wanted:
            if guest['kind'] == 'lxc':
                (self.cgroups / str(guest['id']) / 'cgroup.freeze').write_text('1' if action == 'freeze' else '0')
            elif action == 'freeze':
                self.run(['qm', 'suspend', str(guest['id']), '--todisk', '0'])
            else:
                self.run(['qm', 'resume', str(guest['id'])])
        self.verify(guest, action)


def atomic_write(path, text):
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb' if isinstance(text, bytes) else 'w') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class Controller:
    def __init__(self, cpu, gpu, settings, directory, rediscover):
        self.cpu, self.gpu, self.settings = cpu, gpu, settings
        self.directory, self.rediscover = directory, rediscover
        self.state_path = directory / 'homeassistant-heater-state.json'
        self.marker_path = directory / 'homeassistant-heater-isrunning'
        self.record = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        self.record.setdefault('receipts', {})

    def save(self):
        atomic_write(self.state_path, json.dumps(self.record, indent=2, sort_keys=True) + '\n')

    def execute(self, guests, action, gpu_only=False, no_gpu=False, marker=False):
        def read_marker():
            try:
                return self.marker_path.read_bytes()
            except FileNotFoundError:
                return None

        self.record.update(status='in_progress', action=action,
                           mode='gpu-only' if gpu_only else ('cpu-only' if no_gpu else 'gpu'),
                           targets=[f"{g['kind']}:{g['id']}" for g in guests], errors=[])
        try:
            previous = read_marker() if marker else None
            self.save()
            self._execute(guests, action, gpu_only, no_gpu)
            # Persist all workload/receipt status before the marker commit. 'ok'
            # certifies the workload checks, not atomic completion of both files.
            self.record['status'] = 'ok'
            self.save()
        except Exception as exc:
            self.record.update(status='error', errors=[str(exc)])
            detail = ''
            try:
                self.save()
            except Exception as save_exc:
                detail = f'; status write also failed: {save_exc}'
            raise ControlError(f'{exc}{detail}; state may be partial; marker not advanced on operation failure') from exc
        if marker:
            try:
                if action == 'thaw':
                    atomic_write(self.marker_path, b'')
                else:
                    self.marker_path.unlink(missing_ok=True)
                if read_marker() != (b'' if action == 'thaw' else None):
                    raise ControlError('Marker read-back mismatch')
            except Exception as exc:
                # Restoration is only for the marker; completed workload changes
                # are never rolled back. Error recording below is best effort.
                try:
                    if previous is None:
                        self.marker_path.unlink(missing_ok=True)
                    else:
                        atomic_write(self.marker_path, previous)
                    if read_marker() != previous:
                        raise ControlError('Restored marker read-back mismatch')
                    detail = 'previous marker restored'
                except Exception as restore_exc:
                    detail = f'marker state unknown; restoration failed: {restore_exc}'
                message = (f'Marker commit failed: {exc}; {detail}; '
                           'workload changes are not rolled back')
                self.record.update(status='error', errors=[message])
                try:
                    self.save()
                except Exception as save_exc:
                    message += f'; status write also failed: {save_exc}'
                raise ControlError(message) from exc

    def receipt_signature(self, guest, state):
        # Boot ID prevents reuse of receipts after a host reboot.
        return {'fingerprint': fingerprint(guest), 'pid': state.get('pid'),
                'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                'memory_clock': self.settings.get('memory_clock', 405),
                'graphics_clock': self.settings.get('graphics_clock', 210)}

    def _execute(self, guests, action, gpu_only, no_gpu):
        plans, initial, cached = {}, {}, set()
        for g in guests:
            key = f"{g['kind']}:{g['id']}"
            if g['config'].get('lock'):
                raise ControlError(f"{key}: Proxmox lock={g['config']['lock']}; refusing operation")
            if not gpu_only or g['kind'] == 'qemu':
                initial[key] = self.cpu.state(g)
            if no_gpu:
                plans[key] = []
            elif not gpu_only and g['kind'] == 'qemu' and initial[key]['state'] == 'paused':
                receipt = self.record['receipts'].get(key, {})
                if action == 'thaw':
                    # QGA cannot run until vCPUs resume. Discover afresh after resume.
                    plans[key] = None
                elif (initial[key].get('pid') is not None and
                      receipt.get('signature') == self.receipt_signature(g, initial[key]) and
                      receipt.get('gpus') and all(p['vmid'] is not None for p in receipt['gpus'])):
                    # Only unreachable QGA GPUs may reuse historical commands.
                    # Host GPUs can have been reset by another invocation/guest.
                    plans[key] = receipt['gpus']
                    cached.add(key)
                else:
                    # GPU-less paused VMs are valid. VFIO/QGA discovery will fail
                    # rather than temporarily resume a VM just to throttle its GPU.
                    plans[key] = self.gpu.plan(g)
                    if any(p['vmid'] is not None for p in plans[key]):
                        raise ControlError(f'{key}: paused without a valid GPU receipt; run thaw first or use --no-gpu')
            else:
                if gpu_only and g['kind'] == 'qemu' and initial[key]['state'] != 'running':
                    raise ControlError(f'{key}: GPU-only requires a running VM; will not resume vCPUs')
                plans[key] = self.gpu.plan(g)
        if gpu_only and not any(plans.values()):
            raise ControlError('GPU-only selection contains no supported NVIDIA GPUs')
        applied, errors, gpu_errors = set(), [], {}
        for g in guests:
            key = f"{g['kind']}:{g['id']}"
            try:
                if key in cached:
                    self.cpu.verify(g, action)
                    continue
                self.record['receipts'].pop(key, None)
                self.save()
                if not gpu_only:
                    if g['kind'] == 'lxc' and action == 'freeze':
                        self.cpu.change(g, action)
                    elif g['kind'] == 'qemu' and action == 'thaw':
                        self.cpu.change(g, action)
                        if plans[key] is None:
                            plans[key] = self.gpu.plan(g)
                for gpu in plans[key]:
                    if gpu['key'] in gpu_errors:
                        raise ControlError(f"Shared GPU {gpu['key']} failed earlier; not retrying: {gpu_errors[gpu['key']]}")
                    if gpu['key'] not in applied:
                        try:
                            self.gpu.apply(gpu, action)
                            self.gpu.verify(gpu)
                            applied.add(gpu['key'])
                        except Exception as exc:
                            gpu_errors[gpu['key']] = str(exc)
                            raise
                if not gpu_only:
                    if g['kind'] == 'lxc' and action == 'thaw':
                        self.cpu.change(g, action)
                    elif g['kind'] == 'qemu' and action == 'freeze':
                        self.cpu.change(g, action)
                        after = self.cpu.state(g)
                        if after.get('pid') != initial[key].get('pid'):
                            raise ControlError('VM process changed before GPU receipt could be saved')
                        if not no_gpu:
                            self.record['receipts'][key] = {
                                'signature': self.receipt_signature(g, after),
                                'gpus': plans[key]}
                            self.save()
            except Exception as exc:
                errors.append(f'{key}: {exc}')
        verified = set()
        for g in guests:
            key = f"{g['kind']}:{g['id']}"
            try:
                if not gpu_only:
                    self.cpu.verify(g, action)
                    if g['kind'] == 'qemu' and self.cpu.state(g).get('pid') != initial[key].get('pid'):
                        raise ControlError('VM process changed during operation')
                elif g['kind'] == 'qemu' and self.cpu.state(g) != initial[key]:
                    raise ControlError('VM CPU state changed externally during GPU-only operation')
                for gpu in plans[key] or []:
                    # A paused QGA is unreachable; the persisted receipt records
                    # successful commands before pause, not a live clock readback.
                    if gpu['key'] in verified or (not gpu_only and action == 'freeze' and gpu['vmid'] is not None):
                        continue
                    self.gpu.verify(gpu)
                    verified.add(gpu['key'])
            except Exception as exc:
                errors.append(f'final {key}: {exc}')
        current = self.rediscover()
        identity = lambda entries: [(g['kind'], g['id'], fingerprint(g)) for g in entries]
        if identity(current) != identity(guests):
            errors.append('Tag selection or guest configuration changed during operation; retry')
        if errors:
            raise ControlError('; '.join(errors))


DEFAULTS = {'tag': 'heater', 'gpu_only': False, 'no_gpu': True, 'memory_clock': 405,
            'graphics_clock': 210, 'timeout': 15.0, 'command_timeout': 45.0,
            'lock_timeout': 300.0, 'vm_gpu_executables': {},
            'pve_root': '/etc/pve', 'cgroup_root': '/sys/fs/cgroup/lxc', 'node': None}


def load_settings(path, required=False):
    supplied = json.loads(path.read_text()) if path.exists() else {}
    if required and not path.is_file():
        raise ControlError(f'Missing configuration file: {path}')
    if not isinstance(supplied, dict) or set(supplied) - set(DEFAULTS):
        raise ControlError('Config must be an object using only documented settings')
    settings = dict(DEFAULTS, **supplied)
    if not isinstance(settings['tag'], str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.+-]*', settings['tag']):
        raise ControlError('tag must be one nonempty Proxmox tag (no semicolons/spaces)')
    for key in ('gpu_only', 'no_gpu'):
        if type(settings[key]) is not bool:
            raise ControlError(f'{key} must be a JSON boolean')
    for key in ('timeout', 'command_timeout', 'lock_timeout'):
        value = settings[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ControlError(f'{key} must be finite and positive')
    for key in ('memory_clock', 'graphics_clock'):
        if type(settings[key]) is not int or settings[key] <= 0:
            raise ControlError(f'{key} must be a positive integer MHz value')
    for key in ('pve_root', 'cgroup_root'):
        if not isinstance(settings[key], str) or not Path(settings[key]).is_absolute():
            raise ControlError(f'{key} must be an absolute path')
    if settings['node'] is not None and (not isinstance(settings['node'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', settings['node'])):
        raise ControlError('Invalid node name')
    executables = settings['vm_gpu_executables']
    if not isinstance(executables, dict) or any(not re.fullmatch(r'[0-9]+', k) or not isinstance(v, str) or not v or '\x00' in v for k, v in executables.items()):
        raise ControlError('vm_gpu_executables must map numeric VMID strings to executable paths')
    return settings


@contextlib.contextmanager
def operation_lock(directory, timeout):
    # Shared with the previous shell controller/installer; never unlink this file.
    with open(directory / 'homeassistant-heater.lock', 'a') as stream:
        os.chmod(stream.name, 0o600)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ControlError('Heater control is busy (lock timeout)')
                time.sleep(.05)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def checked_runner(timeout):
    def run(argv):
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        if result.returncode:
            raise ControlError(f"Command failed ({result.returncode}): {argv!r}: "
                               f"stdout={result.stdout.strip()!r}; stderr={result.stderr.strip()!r}")
        return result.stdout
    return run


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('freeze','f','off','thaw','t','unfreeze','u','on',
                        'list','detect-gpus','check-frozen','check-thawed'))
    parser.add_argument('guest_id', nargs='?', help='Legacy explicit guest ID; omitted = tag selection')
    parser.add_argument('--tag', help='Exact tag; default from config or heater')
    parser.add_argument('--type', choices=('lxc','qemu'), help='Optional explicit guest type')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--gpu-only', action='store_true', help='Only NVIDIA clocks; never pause/resume CPUs')
    mode.add_argument('-ng','--no-gpu', action='store_true', help='Only CPU pause/resume; no NVIDIA calls')
    mode.add_argument('--gpu', action='store_true', help='Pause/resume CPUs and control NVIDIA clocks (explicit GPU opt-in)')
    parser.add_argument('-g','--gpu-indices', help='Legacy host NVIDIA-SMI indices; explicit LXC ID only (or auto)')
    parser.add_argument('--config', type=Path, help='JSON settings file; default beside scripts')
    parser.add_argument('--timeout', type=float, help='Completed CPU transition deadline')
    parser.add_argument('--dry-run', action='store_true', help='Discover targets/GPUs without changing guest/marker state')
    parser.add_argument('--heater', action='store_true', help=argparse.SUPPRESS)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code
    directory = Path(__file__).resolve().parent
    try:
        settings = load_settings(args.config or directory / 'homeassistant-heater-defaults.json', bool(args.config))
        if args.tag is not None:
            settings['tag'] = args.tag
            if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.+-]*', args.tag):
                raise ControlError('--tag must be one exact Proxmox tag')
        if args.timeout is not None:
            if not math.isfinite(args.timeout) or args.timeout <= 0:
                raise ControlError('--timeout must be finite and positive')
            settings['timeout'] = args.timeout
        if args.guest_id is not None and not re.fullmatch(r'[0-9]+', args.guest_id):
            raise ControlError('Guest ID must contain only ASCII digits')
        if args.guest_id and (args.tag or args.heater):
            raise ControlError('Explicit IDs cannot be combined with --tag or heater wrappers')
        if args.type and not args.guest_id:
            raise ControlError('--type requires an explicit ID; tag selection includes both guest types')
        if args.gpu_indices and (args.no_gpu or not args.guest_id):
            raise ControlError('-g requires an explicit LXC ID and cannot combine with --no-gpu')
        gpu_only = args.gpu_only or (settings['gpu_only'] and not (args.gpu or args.no_gpu))
        no_gpu = args.no_gpu or (settings['no_gpu'] and not (gpu_only or args.gpu or args.gpu_indices))
        # Explicit inventory remains read-only and is not disabled by CPU-only defaults.
        if args.action == 'detect-gpus' and not args.no_gpu:
            no_gpu = False
        root = Path(settings['pve_root'])
        node = settings['node'] or (root / 'local').resolve(strict=True).name
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', node):
            raise ControlError('Cannot determine a valid local node name')
        run = checked_runner(settings['command_timeout'])
        cpu = GuestControl(run, node, Path(settings['cgroup_root']), settings['timeout'])
        select = lambda: discover(root, settings['tag'], int(args.guest_id) if args.guest_id else None, args.type)
        action = 'freeze' if args.action in ('freeze','f','off') else 'thaw'
        with operation_lock(directory, settings['lock_timeout']):
            guests = select()
            summary = [{'kind':g['kind'], 'id':g['id'], 'name':g['name']} for g in guests]
            if args.action == 'list':
                print(json.dumps(summary, indent=2))
                return 0
            if args.action in ('check-frozen','check-thawed'):
                for g in guests:
                    cpu.verify(g, 'freeze' if args.action == 'check-frozen' else 'thaw')
                print(json.dumps({'verified':args.action, 'targets':summary}))
                return 0
            gpu = None
            if not no_gpu:
                from heater_gpu import GPUManager
                gpu = GPUManager(run, settings, node)
                if args.gpu_indices and args.gpu_indices != 'auto':
                    if guests[0]['kind'] != 'lxc' or not re.fullmatch(r'[0-9]+(?:,[0-9]+)*', args.gpu_indices):
                        raise ControlError('-g requires an LXC and comma-separated host GPU indices')
                    explicit = gpu.explicit([int(n) for n in args.gpu_indices.split(',')])
                    gpu.plan = lambda guest: explicit
            if args.dry_run or args.action == 'detect-gpus':
                for g, entry in zip(guests, summary):
                    entry['gpus'] = [] if no_gpu else gpu.plan(g)
                print(json.dumps({'mode':'gpu-only' if gpu_only else ('cpu-only' if no_gpu else 'gpu'), 'targets':summary}, indent=2))
                return 0
            Controller(cpu, gpu, settings, directory, select).execute(
                guests, action, gpu_only=gpu_only, no_gpu=no_gpu, marker=args.heater)
            print(json.dumps({'status':'ok', 'action':action,
                              'mode':'gpu-only' if gpu_only else ('cpu-only' if no_gpu else 'gpu'),
                              'targets':summary, 'marker_updated':args.heater}))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f'ERR: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
