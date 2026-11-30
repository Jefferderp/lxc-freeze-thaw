"""Read-only GPU plans and UUID-targeted clock control.

The supplied runner must check command exit status and impose a bounded process
 timeout (longer than the QGA synchronous timeout of 30 seconds).
"""
from pathlib import Path
import csv
import itertools
import json
import os
import re
import shlex
import xml.etree.ElementTree as ET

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
