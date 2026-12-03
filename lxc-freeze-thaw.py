#!/usr/bin/env python3
"""Pause/resume tag-selected Proxmox guests, with optional NVIDIA clock control."""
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
import csv
import itertools
import shlex
import xml.etree.ElementTree as ET


# GPU discovery and clock control are bundled for single-file deployment.
SYS_PCI = Path('/sys/bus/pci/devices')
DEV_ROOT = Path('/dev')


class GPUError(RuntimeError):
    """Discovery or identity cannot safely establish the requested GPU."""


def qemu_state(runner, node, vmid):
    """Read process identity plus authoritative monitor state (no NVIDIA calls).

    Proxmox status/current can fall back to the process's 'running' status when
    QMP fails. The monitor API returns a JSON string, including ERROR strings
    with exit zero; only the two exact successful info-status replies qualify.
    """
    try:
        process = json.loads(runner(['pvesh', 'get',
            f'/nodes/{node}/qemu/{vmid}/status/current', '--output-format', 'json']))
        if isinstance(process, dict) and process.get('status') == 'stopped':
            if process.get('pid') not in (None, 0) or process.get('qmpstatus') not in (None, 'stopped'):
                raise GPUError(f'VM {vmid}: contradictory stopped process status: {process!r}')
            return {'state': 'stopped', 'pid': None}
        if not isinstance(process, dict) or process.get('status') != 'running':
            raise GPUError(f'VM {vmid}: process not confirmed running; never auto-starting')
        reply = json.loads(runner(['pvesh', 'create', f'/nodes/{node}/qemu/{vmid}/monitor',
                                   '--command', 'info status', '--output-format', 'json']))
        states = {'VM status: running': 'running', 'VM status: paused': 'paused'}
        if not isinstance(reply, str) or reply.strip() not in states:
            raise GPUError(f'VM {vmid}: invalid/failed monitor status: {reply!r}; never resuming error states')
        return {'state': states[reply.strip()], 'pid': process.get('pid')}
    except (ValueError, TypeError) as exc:
        raise GPUError(f'VM {vmid}: invalid status/monitor JSON: {exc}') from exc


class GPUManager:
    def __init__(self, runner, settings, node):
        self.runner = runner
        self.settings = settings
        self.node = node

    def _parse_xml(self, text, vmid=None):
        try:
            root = ET.fromstring(text)
            if root.tag != 'nvidia_smi_log':
                raise ValueError('not NVIDIA inventory')
            result, uuids, minors = [], set(), set()
            for g in root.findall('gpu'):
                uuid = (g.findtext('uuid') or '').strip()
                if not uuid.startswith('GPU-') or uuid in uuids:
                    raise ValueError('missing or duplicate GPU UUID')
                minor = int(g.findtext('minor_number')) if vmid is None else None
                if vmid is None and (minor < 0 or minor in minors):
                    raise ValueError('missing or duplicate GPU minor')
                uuids.add(uuid)
                minors.add(minor)
                prefix = 'host:' if vmid is None else f'qemu:{vmid}:'
                result.append(dict(key=prefix + uuid, uuid=uuid, vmid=vmid,
                                   minor=minor, pci=g.findtext('pci/pci_bus_id')))
            return result
        except (ET.ParseError, ValueError, TypeError) as exc:
            raise GPUError(f'Invalid NVIDIA XML inventory: {exc}') from exc

    def _guest_command(self, vmid, executable, args):
        try:
            if qemu_state(self.runner, self.node, vmid)['state'] != 'running':
                raise GPUError(f'QEMU {vmid} is not confirmed running; refusing QGA (never resumes)')
            result = json.loads(self.runner([
                'qm', 'guest', 'exec', str(vmid), '--synchronous', '1', '--timeout', '30',
                '--', executable] + args))
            if not isinstance(result, dict) or result.get('exited') not in (1, True):
                raise GPUError(f'QGA {vmid} did not complete; outcome unknown, do not retry mutation')
            if type(result.get('exitcode')) is not int or result['exitcode'] != 0:
                raise GPUError(f"QGA {vmid} failed: stdout={result.get('out-data', '')!r}; "
                               f"stderr={result.get('err-data', '')!r}; exitcode={result.get('exitcode')!r}")
            stdout = result.get('out-data', '')
            if not isinstance(stdout, str) or not isinstance(result.get('err-data', ''), str):
                raise GPUError('Malformed QGA output fields')
            return stdout
        except (ValueError, TypeError, AttributeError) as exc:
            raise GPUError(f'Invalid QGA/status JSON for {vmid}: {exc}') from exc

    def _inventory(self, vmid=None, executable=None):
        if vmid is None:
            return self._parse_xml(self.runner(['nvidia-smi', '-q', '-x']))
        result = self._parse_xml(self._guest_command(vmid, executable, ['-q', '-x']), vmid)
        for gpu in result:
            gpu['executable'] = executable
        return result

    @staticmethod
    def _bdf(value, allow_slot=False):
        match = re.fullmatch(r'(?:(?P<domain>[0-9a-fA-F]{4}|[0-9a-fA-F]{8}):)?'
                             r'(?P<bus>[0-9a-fA-F]{2}):(?P<slot>[0-9a-fA-F]{2})'
                             r'(?:\.(?P<function>[0-7]))?', value or '')
        if not match or (match['function'] is None and not allow_slot):
            raise GPUError(f'Invalid PCI identity: {value!r}')
        domain = int(match['domain'] or '0', 16)
        if domain > 0xffff or int(match['slot'], 16) > 31:
            raise GPUError(f'Invalid PCI identity: {value!r}')
        slot = f"{domain:04x}:{match['bus'].lower()}:{match['slot'].lower()}"
        return slot if match['function'] is None else slot + '.' + match['function']

    def _pci_paths(self, spec):
        paths = []
        for value in spec.split(';'):
            bdf = self._bdf(value, allow_slot=True)
            matches = sorted(SYS_PCI.glob(bdf + '.*')) if '.' not in bdf else [SYS_PCI / bdf]
            if not matches or any(not p.is_dir() for p in matches):
                raise GPUError(f'Assigned PCI device missing: {value}')
            paths.extend(matches)
        return paths

    def _mapping(self, name):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', name):
            raise GPUError('Invalid PCI resource mapping ID')
        try:
            data = json.loads(self.runner(['pvesh', 'get', '/cluster/mapping/pci/' + name,
                                           '--output-format', 'json']))
            maps = data['map']
            if not isinstance(maps, list):
                raise ValueError('mapping must contain a map list')
            parsed = [dict(f.split('=', 1) for f in entry.split(','))
                      if isinstance(entry, str) else entry for entry in maps]
            local = [entry for entry in parsed if entry.get('node') == self.node]
            if len(local) != 1 or not local[0].get('path'):
                raise ValueError('mapping has no unique path on this node')
            return local[0]['path']
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise GPUError(f'Cannot resolve PCI mapping {name}: {exc}') from exc

    def _qemu_plan(self, guest):
        devices = []
        for key, value in guest['config'].items():
            if not re.fullmatch(r'hostpci\d+', key):
                continue
            fields = value.split(',')
            if any(f.split('=', 1)[0] in ('mdev', 'vgpu') for f in fields):
                raise GPUError('Mediated/vGPU passthrough is unsupported')
            host = next((f[5:] for f in fields if f.startswith('host=')), fields[0])
            mapping = next((f[8:] for f in fields if f.startswith('mapping=')), None)
            if mapping is not None:
                host = self._mapping(mapping)
            for path in self._pci_paths(host):
                try:
                    vendor = int((path / 'vendor').read_text().strip(), 16)
                    klass = int((path / 'class').read_text().strip(), 16)
                except (OSError, ValueError) as exc:
                    raise GPUError(f'Cannot identify assigned PCI device {path.name}') from exc
                if vendor == 0x10de and klass >> 16 == 0x03 and path not in devices:
                    if (path / 'physfn').is_symlink():
                        raise GPUError('NVIDIA virtual functions/vGPU are unsupported')
                    devices.append(path)
        if not devices:
            return []
        if any((p / 'driver').resolve().name == 'vfio-pci' for p in devices):
            vmid = int(guest['id'])
            overrides = self.settings.get('vm_gpu_executables', {})
            executable = overrides.get(str(vmid), overrides.get(vmid, '/usr/bin/nvidia-smi'))
            inventory = self._inventory(vmid, executable)
            if len(inventory) != len(devices):
                raise GPUError('Guest NVIDIA inventory count does not match assigned physical GPUs')
            return inventory
        inventory = self._inventory()
        by_pci = {self._bdf(g['pci']): g for g in inventory}
        if len(by_pci) != len(inventory):
            raise GPUError('Host NVIDIA inventory has duplicate PCI identities')
        if any(p.name not in by_pci for p in devices):
            raise GPUError('Assigned NVIDIA PCI GPU absent from host inventory')
        return [by_pci[p.name] for p in devices]

    def plan(self, guest):
        if guest['kind'] == 'qemu':
            return self._qemu_plan(guest)
        if guest['kind'] != 'lxc':
            raise GPUError('Unsupported guest kind')
        paths = []
        def device_target(target):
            target = Path(os.path.normpath('/' + target.strip('\"\'').lstrip('/')))
            return target == Path('/dev') or Path('/dev') in target.parents

        for key, value in guest['config'].items():
            if re.fullmatch(r'(dev|mp)\d+', key):
                fields = [f.strip() for f in value.split(',')]
                options = dict(f.split('=', 1) for f in fields if '=' in f)
                source = options.get('volume', options.get('path', fields[0])) if key.startswith('mp') else options.get('path', fields[0])
                paths.append((source.strip('\"\''), key.startswith('dev'),
                              device_target(options.get('mp', ''))))
            elif key == 'lxc.mount.entry':
                for entry in value if isinstance(value, list) else [value]:
                    fields = shlex.split(entry)
                    if len(fields) >= 4 and {'bind', 'rbind'}.intersection(fields[3].split(',')):
                        paths.append((fields[0], False, device_target(fields[1])))
        minors = []
        for source, required, targeted in paths:
            path = Path(source)
            source_device = path == Path('/dev') or Path('/dev') in path.parents
            if source_device:
                path = DEV_ROOT / path.relative_to('/dev')
            try:
                if required and not path.exists():
                    raise GPUError(f'Assigned LXC device missing: {source}')
                canonical_root = DEV_ROOT.resolve()
                resolved_source = path.resolve()
                candidates = [path]
                if path.is_dir():
                    if not (required or targeted or source_device or resolved_source == canonical_root
                            or canonical_root in resolved_source.parents):
                        continue
                    # Only device directories/explicit device bundles; never data binds.
                    with os.scandir(path) as entries:
                        candidates = [Path(e.path) for e in itertools.islice(entries, 4097)]
                    if len(candidates) > 4096:
                        raise GPUError('Bind directory exceeds safe scan limit; use explicit devN paths')
                for candidate in candidates:
                    resolved = candidate.resolve()
                    match = re.fullmatch(r'nvidia(\d+)', resolved.name)
                    if match and resolved.parent == canonical_root:
                        if not resolved.exists():
                            raise GPUError(f'NVIDIA device missing: {source}')
                        minors.append(int(match[1]))
            except (OSError, RuntimeError) as exc:
                if isinstance(exc, GPUError):
                    raise
                raise GPUError(f'Cannot inspect LXC device path {source}: {exc}') from exc
        if not minors:
            return []
        by_minor = {g['minor']: g for g in self._inventory()}
        if any(m not in by_minor for m in minors):
            raise GPUError('Assigned NVIDIA minor is absent from host inventory')
        return [by_minor[m] for m in dict.fromkeys(minors)]

    @staticmethod
    def _validate_gpu(gpu):
        uuid, vmid = gpu.get('uuid'), gpu.get('vmid')
        if not isinstance(uuid, str) or not re.fullmatch(r'GPU-[A-Za-z0-9-]+', uuid):
            raise GPUError('Invalid GPU UUID in plan')
        if 'vmid' not in gpu or (vmid is not None and (type(vmid) is not int or vmid <= 0)):
            raise GPUError('Invalid VM identity in GPU plan')
        prefix = 'host:' if vmid is None else f'qemu:{vmid}:'
        if gpu.get('key') != prefix + uuid:
            raise GPUError('GPU plan key does not match identity')
        if vmid is not None and (not isinstance(gpu.get('executable'), str)
                                 or not gpu['executable'].strip() or '\x00' in gpu['executable']):
            raise GPUError('Missing guest executable in GPU plan')

    def apply(self, gpu, action):
        """Run checked clock commands. Partial failures propagate; never retry."""
        self._validate_gpu(gpu)
        if action == 'freeze':
            memory = self.settings.get('memory_clock', 405)
            graphics = self.settings.get('graphics_clock', 210)
            if any(type(clock) is not int or clock <= 0 for clock in (memory, graphics)):
                raise GPUError('Clock settings must be positive integers')
            commands = [['-lmc', str(memory)], ['-lgc', f'{graphics},{graphics}']]
        elif action == 'thaw':
            commands = [['-rmc'], ['-rgc']]
        else:
            raise GPUError(f'Unsupported GPU action: {action}')
        for command in commands:
            args = ['-i', gpu['uuid'], '--error-on-warning'] + command
            if gpu['vmid'] is None:
                self.runner(['nvidia-smi'] + args)
            else:
                self._guest_command(gpu['vmid'], gpu['executable'], args)

    def verify(self, gpu):
        """Confirm UUID presence only, NOT clock-lock settings or instantaneous MHz."""
        inventory = self._inventory(gpu['vmid'], gpu.get('executable'))
        if not any(g['uuid'] == gpu['uuid'] for g in inventory):
            raise GPUError(f"GPU identity disappeared: {gpu['key']}")
        return True

    def explicit(self, indices):
        """Join legacy SMI indices to XML identities by UUID, never array order."""
        inventory = self._inventory()
        text = self.runner(['nvidia-smi', '--query-gpu=index,uuid', '--format=csv,noheader,nounits'])
        by_uuid = {g['uuid']: g for g in inventory}
        by_index, seen = {}, set()
        try:
            for row in csv.reader(text.splitlines(), skipinitialspace=True):
                if len(row) != 2 or not re.fullmatch(r'\d+', row[0].strip()):
                    raise ValueError('malformed index/UUID row')
                index, uuid = int(row[0]), row[1].strip()
                if index in by_index or uuid in seen or uuid not in by_uuid:
                    raise ValueError('missing or duplicate index/UUID identity')
                seen.add(uuid)
                by_index[index] = dict(by_uuid[uuid], index=index)
            if seen != set(by_uuid):
                raise ValueError('XML/CSV NVIDIA inventories disagree')
            if any(type(i) is not int or i not in by_index for i in indices):
                raise ValueError('explicit NVIDIA index not in inventory')
        except (ValueError, csv.Error) as exc:
            raise GPUError(f'Cannot resolve explicit NVIDIA index: {exc}') from exc
        return [by_index[i] for i in dict.fromkeys(indices)]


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
            try:
                request = (base / 'cgroup.freeze').read_text().strip()
                events = dict(line.split() for line in (base / 'cgroup.events').read_text().splitlines())
            except FileNotFoundError:
                return self.stopped_lxc(guest)
            if events.get('populated') == '0':
                return self.stopped_lxc(guest)
            if events.get('populated') != '1':
                raise ControlError(f"LXC {guest['id']}: cgroup not confirmed populated")
            completed = events.get('frozen')
            if request not in ('0', '1') or completed not in ('0', '1'):
                raise ControlError(f"LXC {guest['id']}: invalid cgroup state")
            return {'state': ('paused' if completed == '1' else 'running')
                    if request == completed else 'transitioning', 'pid': None}
        try:
            return qemu_state(self.run, self.node, guest['id'])
        except GPUError as exc:
            raise ControlError(str(exc)) from exc

    def stopped_lxc(self, guest):
        # Missing/empty cgroups alone may mean a wrong path or teardown race.
        try:
            status = json.loads(self.run(['pvesh', 'get',
                f"/nodes/{self.node}/lxc/{guest['id']}/status/current", '--output-format', 'json']))
        except (ValueError, TypeError) as exc:
            raise ControlError(f"LXC {guest['id']}: invalid Proxmox status JSON: {exc}") from exc
        if not isinstance(status, dict) or status.get('status') != 'stopped':
            raise ControlError(f"LXC {guest['id']}: cgroup missing/unpopulated but Proxmox did not confirm stopped: {status!r}")
        events_path = self.cgroups / str(guest['id']) / 'cgroup.events'
        try:
            events = dict(line.split() for line in events_path.read_text().splitlines())
        except FileNotFoundError:
            events = None
        if events is not None and events.get('populated') != '0':
            raise ControlError(f"LXC {guest['id']}: cgroup changed or contradicts stopped status; retry")
        return {'state': 'stopped', 'pid': None}

    def verify(self, guest, action):
        wanted = 'paused' if action == 'freeze' else 'running'
        deadline = time.monotonic() + self.timeout
        while True:
            actual = self.state(guest)['state']
            if actual == 'stopped':
                raise ControlError(f"{guest['kind']} {guest['id']}: stopped during operation; retry")
            if actual == wanted:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ControlError(f"{guest['kind']} {guest['id']}: timed out waiting for {wanted}; got {actual}")
            time.sleep(min(.05, remaining))

    def change(self, guest, action):
        before = self.state(guest)['state']
        if before == 'stopped':
            raise ControlError(f"{guest['kind']} {guest['id']}: stopped during operation; never auto-starting")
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
        self.state_path = directory / 'lxc-freeze-thaw-state.json'
        self.record = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        self.record.setdefault('receipts', {})

    def save(self):
        atomic_write(self.state_path, json.dumps(self.record, indent=2, sort_keys=True) + '\n')

    def execute(self, guests, action, gpu_only=False, no_gpu=False):
        self.record.update(status='in_progress', action=action,
                           mode='gpu-only' if gpu_only else ('cpu-only' if no_gpu else 'gpu'),
                           targets=[f"{g['kind']}:{g['id']}" for g in guests], errors=[], skipped=[])
        try:
            self.save()
            self._execute(guests, action, gpu_only, no_gpu)
            self.record['status'] = 'ok'
            self.save()
        except Exception as exc:
            self.record.update(status='error', errors=[str(exc)])
            detail = ''
            try:
                self.save()
            except Exception as save_exc:
                detail = f'; status write also failed: {save_exc}'
            raise ControlError(f'{exc}{detail}; state may be partial; workload changes are not rolled back') from exc

    def receipt_signature(self, guest, state):
        # Boot ID prevents reuse of receipts after a host reboot.
        return {'fingerprint': fingerprint(guest), 'pid': state.get('pid'),
                'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                'memory_clock': self.settings.get('memory_clock', 405),
                'graphics_clock': self.settings.get('graphics_clock', 210)}

    def _execute(self, guests, action, gpu_only, no_gpu):
        plans, initial, cached = {}, {}, set()
        selected = guests
        guests, skipped = [], []
        # Classify all targets before GPU discovery or any workload mutation.
        for g in selected:
            key = f"{g['kind']}:{g['id']}"
            if g['config'].get('lock'):
                raise ControlError(f"{key}: Proxmox lock={g['config']['lock']}; refusing operation")
            initial[key] = self.cpu.state(g)
            if initial[key]['state'] == 'stopped':
                skipped.append(g)
                self.record['receipts'].pop(key, None)
                self.record['skipped'].append(dict(guest_summary(g), reason='stopped'))
            else:
                guests.append(g)
        self.save()
        for g in guests:
            key = f"{g['kind']}:{g['id']}"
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
        if gpu_only and guests and not any(plans.values()):
            raise ControlError('GPU-only selection contains no supported NVIDIA GPUs')
        applied, errors, gpu_errors = set(), [], {}
        for g in guests:
            key = f"{g['kind']}:{g['id']}"
            try:
                if self.cpu.state(g)['state'] == 'stopped':
                    raise ControlError('Guest stopped after preflight; retry')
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
                        if self.cpu.state(g)['state'] == 'stopped':
                            raise ControlError('Guest stopped before GPU mutation; retry')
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
                elif self.cpu.state(g) != initial[key]:
                    raise ControlError('Guest CPU state changed externally during GPU-only operation')
                for gpu in plans[key] or []:
                    # A paused QGA is unreachable; the persisted receipt records
                    # successful commands before pause, not a live clock readback.
                    if gpu['key'] in verified or (not gpu_only and action == 'freeze' and gpu['vmid'] is not None):
                        continue
                    self.gpu.verify(gpu)
                    verified.add(gpu['key'])
            except Exception as exc:
                errors.append(f'final {key}: {exc}')
        for g in skipped:
            try:
                if self.cpu.state(g)['state'] != 'stopped':
                    raise ControlError('Skipped guest started during operation; retry')
            except Exception as exc:
                errors.append(f"final {g['kind']}:{g['id']}: {exc}")
        current = self.rediscover()
        identity = lambda entries: [(g['kind'], g['id'], fingerprint(g)) for g in entries]
        if identity(current) != identity(selected):
            errors.append('Tag selection or guest configuration changed during operation; retry')
        if errors:
            raise ControlError('; '.join(errors))


def guest_summary(guest):
    return {key: guest[key] for key in ('kind', 'id', 'name')}


DEFAULTS = {'tag': 'heater', 'gpu_only': False, 'no_gpu': True, 'memory_clock': 405,
            'graphics_clock': 210, 'timeout': 15.0, 'command_timeout': 45.0,
            'lock_timeout': 300.0, 'vm_gpu_executables': {},
            'pve_root': '/etc/pve', 'cgroup_root': '/sys/fs/cgroup/lxc', 'node': None}


def validate_settings(supplied):
    settings = dict(DEFAULTS, **supplied)
    if not isinstance(settings['tag'], str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.+-]*', settings['tag']):
        raise ControlError('tag must be one nonempty Proxmox tag (no semicolons/spaces)')
    for key in ('gpu_only', 'no_gpu'):
        if type(settings[key]) is not bool:
            raise ControlError(f'{key} must be a boolean')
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
    # All invocations using this directory share the lock; never unlink it.
    with open(directory / 'lxc-freeze-thaw.lock', 'a') as stream:
        os.chmod(stream.name, 0o600)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ControlError('Guest control is busy (lock timeout)')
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
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('action', choices=('freeze','f','off','thaw','t','unfreeze','u','on',
                        'list','detect-gpus','check-frozen','check-thawed'))
    parser.add_argument('guest_id', nargs='?', help='Legacy explicit guest ID; omitted = tag selection')
    parser.add_argument('--tag', help='Exact tag (default: heater)')
    parser.add_argument('--type', choices=('lxc','qemu'), help='Optional explicit guest type')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--gpu-only', action='store_true', help='Only NVIDIA clocks; never pause/resume CPUs')
    mode.add_argument('-ng','--no-gpu', action='store_true', help='Only CPU pause/resume; no NVIDIA calls')
    mode.add_argument('--gpu', action='store_true', help='Pause/resume CPUs and control NVIDIA clocks (explicit GPU opt-in)')
    parser.add_argument('-g','--gpu-indices', help='Legacy host NVIDIA-SMI indices; explicit LXC ID only (or auto)')
    for key in ('timeout', 'command_timeout', 'lock_timeout'):
        parser.add_argument('--' + key.replace('_', '-'), type=float, default=DEFAULTS[key],
                            help=f'{key.replace("_", " ")} in seconds (default: {DEFAULTS[key]:g})')
    for key in ('memory_clock', 'graphics_clock'):
        parser.add_argument('--' + key.replace('_', '-'), type=int, default=DEFAULTS[key],
                            help=f'GPU freeze clock in MHz (default: {DEFAULTS[key]})')
    parser.add_argument('--vm-gpu-executable', action='append', default=[], metavar='VMID=PATH',
                        help='Guest NVIDIA-SMI path override; repeat for multiple VMs')
    parser.add_argument('--node', help='Local Proxmox node name; default: detect from /etc/pve/local')
    parser.add_argument('--pve-root', default=DEFAULTS['pve_root'], help='Proxmox configuration root')
    parser.add_argument('--cgroup-root', default=DEFAULTS['cgroup_root'], help='LXC cgroup root')
    parser.add_argument('--state-dir', type=Path, help='Shared lock/receipt directory; default: beside script')
    parser.add_argument('--dry-run', action='store_true', help='Discover targets/GPUs without changing guest state')
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code
    directory = args.state_dir or Path(__file__).resolve().parent
    try:
        supplied = {key: getattr(args, key) for key in DEFAULTS
                    if key not in ('gpu_only', 'no_gpu', 'vm_gpu_executables')}
        supplied['tag'] = args.tag if args.tag is not None else DEFAULTS['tag']
        executables = {}
        for override in args.vm_gpu_executable:
            vmid, sep, path = override.partition('=')
            if not sep or vmid in executables:
                raise ControlError('--vm-gpu-executable requires unique VMID=PATH assignments')
            executables[vmid] = path
        supplied['vm_gpu_executables'] = executables
        settings = validate_settings(supplied)
        if args.guest_id is not None and not re.fullmatch(r'[0-9]+', args.guest_id):
            raise ControlError('Guest ID must contain only ASCII digits')
        if args.guest_id and args.tag is not None:
            raise ControlError('Explicit IDs cannot be combined with --tag')
        if args.type and not args.guest_id:
            raise ControlError('--type requires an explicit ID; tag selection includes both guest types')
        if args.gpu_indices and (args.no_gpu or not args.guest_id):
            raise ControlError('-g requires an explicit LXC ID and cannot combine with --no-gpu')
        gpu_only = args.gpu_only
        no_gpu = not (gpu_only or args.gpu or args.gpu_indices)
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
            summary = [guest_summary(g) for g in guests]
            if args.action == 'list':
                print(json.dumps(summary, indent=2))
                return 0
            if args.action in ('check-frozen','check-thawed'):
                skipped = []
                for g in guests:
                    if cpu.state(g)['state'] == 'stopped':
                        skipped.append(dict(guest_summary(g), reason='stopped'))
                    else:
                        cpu.verify(g, 'freeze' if args.action == 'check-frozen' else 'thaw')
                skipped_ids = {(g['kind'], g['id']) for g in skipped}
                for g in guests:
                    if (g['kind'], g['id']) in skipped_ids and cpu.state(g)['state'] != 'stopped':
                        raise ControlError(f"{g['kind']}:{g['id']}: Skipped guest started during verification; retry")
                print(json.dumps({'verified':args.action, 'targets':summary, 'skipped':skipped}))
                return 0
            gpu = None
            if not no_gpu:
                gpu = GPUManager(run, settings, node)
                if args.gpu_indices and args.gpu_indices != 'auto':
                    if guests[0]['kind'] != 'lxc' or not re.fullmatch(r'[0-9]+(?:,[0-9]+)*', args.gpu_indices):
                        raise ControlError('-g requires an LXC and comma-separated host GPU indices')
                    # Resolve indices lazily: stopped selections must not invoke NVIDIA.
                    indices = [int(n) for n in args.gpu_indices.split(',')]
                    gpu.plan = lambda guest: gpu.explicit(indices)
            if args.dry_run or args.action == 'detect-gpus':
                skipped = []
                for g, entry in zip(guests, summary):
                    entry['state'] = cpu.state(g)['state']
                    if entry['state'] == 'stopped':
                        skipped.append(dict(guest_summary(g), reason='stopped'))
                    entry['gpus'] = [] if no_gpu or entry['state'] == 'stopped' else gpu.plan(g)
                print(json.dumps({'mode':'gpu-only' if gpu_only else ('cpu-only' if no_gpu else 'gpu'),
                                  'targets':summary, 'skipped':skipped}, indent=2))
                return 0
            controller = Controller(cpu, gpu, settings, directory, select)
            controller.execute(guests, action, gpu_only=gpu_only, no_gpu=no_gpu)
            print(json.dumps({'status':'ok', 'action':action,
                              'mode':'gpu-only' if gpu_only else ('cpu-only' if no_gpu else 'gpu'),
                              'targets':summary, 'skipped':controller.record['skipped']}))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f'ERR: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
