"""Synthetic, non-privileged GPU discovery/control regression tests."""
import importlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

try:
    gpu_module = importlib.import_module('heater_gpu')
except ModuleNotFoundError:
    gpu_module = None


def xml(*items):
    return '<nvidia_smi_log>' + ''.join(
        f'<gpu><uuid>{uuid}</uuid><minor_number>{minor}</minor_number>'
        f'<pci><pci_bus_id>{bdf}</pci_bus_id></pci></gpu>'
        for uuid, minor, bdf in items) + '</nvidia_smi_log>'


HOST_XML = xml(('GPU-a', 7, '00000000:01:00.0'),
               ('GPU-b', 2, '00000000:02:00.0'))


class Runner:
    def __init__(self, host=HOST_XML):
        self.calls = []
        self.host = host
        self.indices = '0, GPU-a\n1, GPU-b\n'
        self.guest = xml(('GPU-guest', 0, '00000000:99:00.0'))
        self.mapping = {'map': [{'node': 'node1', 'path': '0000:01:00.0'}]}
        self.status = {'status': 'running', 'qmpstatus': 'running'}
        self.response = None

    def __call__(self, argv):
        self.calls.append(argv)
        if argv == ['nvidia-smi', '-q', '-x']:
            return self.host
        if argv == ['nvidia-smi', '--query-gpu=index,uuid', '--format=csv,noheader,nounits']:
            return self.indices
        if argv[:3] == ['qm', 'guest', 'exec']:
            return json.dumps(self.response if self.response is not None else {
                'exited': 1, 'exitcode': 0, 'out-data': self.guest, 'err-data': ''})
        if argv[:2] == ['pvesh', 'create'] and argv[2].endswith('/monitor'):
            return json.dumps('VM status: ' + self.status.get('qmpstatus', 'unknown'))
        if argv[:2] == ['pvesh', 'get']:
            return json.dumps(self.status if argv[2].endswith('/status/current') else self.mapping)
        if argv[0] == 'nvidia-smi' and '-i' in argv:
            return ''
        raise AssertionError(f'Unexpected command: {argv!r}')


class GPUTests(unittest.TestCase):
    def manager(self, runner=None, settings=None):
        self.assertIsNotNone(gpu_module, 'GPU module must exist')
        return gpu_module.GPUManager(runner or Runner(), settings or {}, 'node1')

    def test_explicit_indices_resolve_uuid_not_minor(self):
        r = Runner()
        result = self.manager(r).explicit([1, 0, 1])
        self.assertEqual([g['uuid'] for g in result], ['GPU-b', 'GPU-a'])
        self.assertEqual(result[0]['key'], 'host:GPU-b')
        self.assertIsNone(result[0]['vmid'])
        self.assertEqual(r.calls, [['nvidia-smi', '-q', '-x'],
                                   ['nvidia-smi', '--query-gpu=index,uuid', '--format=csv,noheader,nounits']])
        json.dumps(result)

    def test_explicit_index_lookup_joins_csv_uuid_not_xml_position(self):
        r = Runner()
        r.indices = '4, GPU-b\n9, GPU-a\n'
        result = self.manager(r).explicit([9, 4])
        self.assertEqual([g['uuid'] for g in result], ['GPU-a', 'GPU-b'])
        self.assertEqual([g['index'] for g in result], [9, 4])
        for csv in ('0, GPU-a\n0, GPU-b', '0, GPU-a\n1, GPU-a', '0, GPU-other',
                    'not csv', '0, GPU-a', '0, GPU-a\n1, GPU-b\n2, GPU-other'):
            r.indices = csv
            with self.subTest(csv=csv), self.assertRaises(RuntimeError):
                self.manager(r).explicit([0])

    def test_invalid_explicit_identity_fails_closed(self):
        for indices in ([-1], [2], [True], ['0']):
            with self.subTest(indices=indices), self.assertRaises(RuntimeError):
                self.manager().explicit(indices)
        for content in ('bad XML', '<other/>', xml(('GPU-a', 1, '01:00.0'), ('GPU-a', 2, '02:00.0')),
                        xml(('N/A', 1, '01:00.0')), xml(('GPU-a', 1, '01:00.0'), ('GPU-b', 1, '02:00.0'))):
            with self.subTest(content=content), self.assertRaises(RuntimeError):
                self.manager(Runner(content)).explicit([0])

    def test_lxc_device_paths_map_host_minors(self):
        manager = self.manager()
        self.assertTrue(callable(getattr(manager, 'plan', None)), 'plan is required')
        with tempfile.TemporaryDirectory() as tmp, patch.object(gpu_module, 'DEV_ROOT', Path(tmp)):
            root = Path(tmp)
            (root / 'nvidia7').touch()
            (root / 'nvidia2').touch()
            (root / 'nvidiactl').touch()
            (root / 'alias').symlink_to(root / 'nvidia2')
            (root / 'bundle').mkdir()
            (root / 'bundle' / 'gpu').symlink_to(root / 'nvidia7')
            cases = [({'dev0': 'path=/dev/nvidia7,uid=0,gid=44'}, ['GPU-a']),
                     ({'dev9': '/dev/nvidia2,mode=0660'}, ['GPU-b']),
                     ({'mp2': '/dev/alias,mp=/dev/gpu'}, ['GPU-b']),
                     ({'mp0': 'path=/dev/bundle,mp=/gpus'}, ['GPU-a']),
                     ({'lxc.mount.entry': ['/dev/nvidia2 dev/nvidia0 none bind,optional 0 0',
                                           '/dev/nvidia7 dev/nvidia1 none bind 0 0']}, ['GPU-b', 'GPU-a']),
                     ({'lxc.mount.entry': '/dev/nvidia7 dev/nvidia0 none bind 0 0'}, ['GPU-a'])]
            for config, expected in cases:
                with self.subTest(config=config):
                    result = manager.plan({'kind': 'lxc', 'id': 101, 'name': 'ct', 'config': config})
                    self.assertEqual([g['uuid'] for g in result], expected)
            for path in ('/dev/nvidia8', '/dev/nvidia9'):
                if path.endswith('8'):
                    (root / 'nvidia8').touch()
                with self.subTest(path=path), self.assertRaises(RuntimeError):
                    manager.plan({'kind': 'lxc', 'id': 101, 'config': {'dev0': path}})
            r = Runner()
            result = self.manager(r).plan({'kind': 'lxc', 'id': 101,
                                          'config': {'dev0': '/dev/nvidiactl', 'mp0': '/data,mp=/data'}})
            self.assertEqual(result, [])
            self.assertEqual(r.calls, [])

    @staticmethod
    def pci(root, bdf, vendor='0x10de', klass='0x030000', driver='nvidia'):
        device = root / bdf
        device.mkdir()
        (device / 'vendor').write_text(vendor)
        (device / 'class').write_text(klass)
        if driver:
            (device / 'driver').symlink_to(root / driver)

    def test_qemu_host_pci_gpu_function_filtering(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(gpu_module, 'SYS_PCI', Path(tmp)):
            root = Path(tmp)
            self.pci(root, '0000:01:00.0')
            self.pci(root, '0000:01:00.1', klass='0x040300')
            self.pci(root, '0000:02:00.0', klass='0x030200')
            self.pci(root, '0000:03:00.0', vendor='0x1002')
            for config in ({'hostpci0': '01:00,pcie=1', 'hostpci2': 'host=0000:02:00.0;0000:03:00.0'},
                           {'hostpci1': 'host=0000:01:00.0;02:00.0', 'hostpci0': '01:00.1'}):
                with self.subTest(config=config):
                    r = Runner()
                    result = self.manager(r).plan({'kind': 'qemu', 'id': 102, 'config': config})
                    self.assertEqual({g['uuid'] for g in result}, {'GPU-a', 'GPU-b'})
                    self.assertTrue(all(g['vmid'] is None for g in result))
                    self.assertEqual(r.calls, [['nvidia-smi', '-q', '-x']])
            r = Runner()
            self.assertEqual(self.manager(r).plan({'kind': 'qemu', 'id': 102,
                                                  'config': {'hostpci0': '01:00.1;03:00.0'}}), [])
            self.assertEqual(r.calls, [])
            self.assertEqual(self.manager(r).plan({'kind': 'qemu', 'id': 102, 'config': {}}), [])
            for config in ({'hostpci0': '99:00.0'}, {'hostpci0': '01:00.0,mdev=type1'},
                           {'hostpci0': 'not-a-pci-id'}):
                with self.subTest(config=config), self.assertRaises(RuntimeError):
                    self.manager().plan({'kind': 'qemu', 'id': 102, 'config': config})

    def test_qemu_resource_mapping_selects_local_node(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(gpu_module, 'SYS_PCI', Path(tmp)):
            self.pci(Path(tmp), '0000:01:00.0')
            for maps in ([{'node': 'other', 'path': '09:00.0'}, {'node': 'node1', 'path': '01:00.0'}],
                         ['node=other,path=09:00.0', 'node=node1,path=01:00.0']):
                r = Runner()
                r.mapping = {'map': maps}
                result = self.manager(r).plan({'kind': 'qemu', 'id': 102,
                                              'config': {'hostpci4': 'mapping=render,pcie=1'}})
                self.assertEqual(result[0]['uuid'], 'GPU-a')
                self.assertEqual(r.calls[0], ['pvesh', 'get', '/cluster/mapping/pci/render',
                                             '--output-format', 'json'])
            for maps in ([], [{'node': 'other', 'path': '01:00.0'}],
                         [{'node': 'node1'}], [{'node': 'node1', 'path': '01:00.0'}] * 2):
                r = Runner()
                r.mapping = {'map': maps}
                with self.subTest(maps=maps), self.assertRaises(RuntimeError):
                    self.manager(r).plan({'kind': 'qemu', 'id': 102,
                                          'config': {'hostpci0': 'mapping=render'}})

    def test_vfio_inventory_uses_qga_uuid_not_guest_pci(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(gpu_module, 'SYS_PCI', Path(tmp)):
            self.pci(Path(tmp), '0000:01:00.0', driver='vfio-pci')
            r = Runner()
            settings = {'vm_gpu_executables': {'102': r'C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe'}}
            result = self.manager(r, settings).plan({'kind': 'qemu', 'id': 102,
                                                     'config': {'hostpci0': '01:00.0'}})
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0]['key'], 'qemu:102:GPU-guest')
            self.assertEqual(result[0]['vmid'], 102)
            self.assertEqual(r.calls, [
                ['pvesh', 'get', '/nodes/node1/qemu/102/status/current', '--output-format', 'json'],
                ['pvesh', 'create', '/nodes/node1/qemu/102/monitor', '--command', 'info status', '--output-format', 'json'],
                ['qm', 'guest', 'exec', '102', '--synchronous', '1', '--timeout', '30', '--',
                 settings['vm_gpu_executables']['102'], '-q', '-x']])
            json.dumps(result)
            for inventory in (xml(), xml(('GPU-x', 0, '99:00.0'), ('GPU-y', 1, '98:00.0')),
                              xml(('GPU-x', 0, '99:00.0'), ('GPU-x', 1, '98:00.0'))):
                r.guest = inventory
                with self.subTest(inventory=inventory), self.assertRaises(RuntimeError):
                    self.manager(r).plan({'kind': 'qemu', 'id': 102,
                                          'config': {'hostpci0': '01:00.0'}})

    def test_qga_rejects_paused_or_incomplete_or_failed_execution(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(gpu_module, 'SYS_PCI', Path(tmp)):
            self.pci(Path(tmp), '0000:01:00.0', driver='vfio-pci')
            guest = {'kind': 'qemu', 'id': 102, 'config': {'hostpci0': '01:00.0'}}
            for status in ({'status': 'running', 'qmpstatus': 'paused'}, {'status': 'stopped'},
                           {'status': 'paused'}, {}, {'status': 'running', 'qmpstatus': 'prelaunch'}):
                r = Runner()
                r.status = status
                with self.subTest(status=status):
                    with self.assertRaises(RuntimeError):
                        self.manager(r).plan(guest)
                    self.assertFalse(any(c[0] == 'qm' for c in r.calls))
            one_gpu = xml(('GPU-guest', 0, '99:00.0'))
            for response in ({'pid': 123}, {'exited': 0, 'pid': 123}, {'exited': 1},
                             {'exited': 1, 'exitcode': 3, 'out-data': one_gpu, 'err-data': 'denied'},
                             {'exited': 1, 'exitcode': '0', 'out-data': one_gpu},
                             {'exited': '1', 'exitcode': 0, 'out-data': one_gpu}, []):
                r = Runner()
                r.response = response
                with self.subTest(response=response), self.assertRaises(RuntimeError):
                    self.manager(r).plan(guest)
                self.assertEqual(sum(c[:3] == ['qm', 'guest', 'exec'] for c in r.calls), 1)

    def test_apply_host_uuid_clock_commands_and_readonly_verification(self):
        r = Runner()
        manager = self.manager(r)
        gpu = manager.explicit([0])[0]
        self.assertTrue(callable(getattr(manager, 'apply', None)), 'apply is required')
        r.calls.clear()
        manager.apply(gpu, 'freeze')
        manager.apply(gpu, 'thaw')
        self.assertEqual(r.calls, [
            ['nvidia-smi', '-i', 'GPU-a', '--error-on-warning', '-lmc', '405'],
            ['nvidia-smi', '-i', 'GPU-a', '--error-on-warning', '-lgc', '210,210'],
            ['nvidia-smi', '-i', 'GPU-a', '--error-on-warning', '-rmc'],
            ['nvidia-smi', '-i', 'GPU-a', '--error-on-warning', '-rgc']])
        r.calls.clear()
        self.assertTrue(manager.verify(gpu))
        self.assertEqual(r.calls, [['nvidia-smi', '-q', '-x']])
        r.host = xml(('GPU-other', 7, '01:00.0'))
        with self.assertRaises(RuntimeError):
            manager.verify(gpu)
        r.calls.clear()
        with self.assertRaises(RuntimeError):
            manager.apply(gpu, 'invalid')
        self.assertEqual(r.calls, [])
        configured = self.manager(r, {'memory_clock': 500, 'graphics_clock': 300})
        configured.apply(gpu, 'freeze')
        self.assertEqual(r.calls[-2][-2:], ['-lmc', '500'])
        self.assertEqual(r.calls[-1][-2:], ['-lgc', '300,300'])

    def test_apply_guest_and_verify_identity_use_persisted_executable(self):
        r = Runner()
        manager = self.manager(r)
        gpu = {'key': 'qemu:102:GPU-guest', 'uuid': 'GPU-guest', 'vmid': 102,
               'executable': r'C:\NVSMI\nvidia-smi.exe'}
        manager.apply(gpu, 'freeze')
        manager.apply(gpu, 'thaw')
        commands = [c for c in r.calls if c[:3] == ['qm', 'guest', 'exec']]
        self.assertEqual([c[9:] for c in commands], [
            [gpu['executable'], '-i', 'GPU-guest', '--error-on-warning', '-lmc', '405'],
            [gpu['executable'], '-i', 'GPU-guest', '--error-on-warning', '-lgc', '210,210'],
            [gpu['executable'], '-i', 'GPU-guest', '--error-on-warning', '-rmc'],
            [gpu['executable'], '-i', 'GPU-guest', '--error-on-warning', '-rgc']])
        r.calls.clear()
        self.assertTrue(manager.verify(gpu))
        self.assertEqual(r.calls[-1][9:], [gpu['executable'], '-q', '-x'])
        r.guest = xml(('GPU-other', 0, '99:00.0'))
        with self.assertRaises(RuntimeError):
            manager.verify(gpu)
        for response in ({'pid': 200}, {'exited': 1, 'exitcode': 9, 'err-data': 'failure'}):
            r.calls.clear()
            r.response = response
            with self.subTest(response=response), self.assertRaises(RuntimeError):
                manager.apply(gpu, 'freeze')
            self.assertEqual(sum(c[:3] == ['qm', 'guest', 'exec'] for c in r.calls), 1)
        r.calls.clear()
        r.status['qmpstatus'] = 'paused'
        with self.assertRaises(RuntimeError):
            manager.apply(gpu, 'thaw')
        self.assertFalse(any(c[0] == 'qm' for c in r.calls))

    def test_apply_rejects_corrupt_plans_and_invalid_clocks_before_commands(self):
        good = {'key': 'host:GPU-a', 'uuid': 'GPU-a', 'vmid': None}
        bad = [dict(good, uuid=''), dict(good, uuid='GPU-a,GPU-b'), dict(good, key='host:GPU-b'),
               dict(good, vmid='102'), dict(good, vmid=True),
               {'key': 'qemu:102:GPU-a', 'uuid': 'GPU-a', 'vmid': 102, 'executable': ''}]
        for gpu in bad:
            r = Runner()
            with self.subTest(gpu=gpu):
                with self.assertRaises(RuntimeError):
                    self.manager(r).apply(gpu, 'freeze')
                self.assertEqual(r.calls, [])
        for value in (0, -1, True, '405', 1.5):
            r = Runner()
            with self.subTest(value=value):
                with self.assertRaises(RuntimeError):
                    self.manager(r, {'graphics_clock': value}).apply(good, 'freeze')
                self.assertEqual(r.calls, [])

    def test_lxc_canonical_identity_and_bind_only_directory_detection(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as data, \
                patch.object(gpu_module, 'DEV_ROOT', Path(tmp)):
            root = Path(tmp)
            (root / 'nvidia7').touch()
            (root / 'bundle').mkdir()
            (root / 'bundle' / 'alias').symlink_to(root / 'nvidia7')
            (Path(data) / 'nvidia7').touch()
            cases = [({'mp0': f'{data},mp=/data'}, []),
                     ({'mp0': 'mp=/gpu,path=/dev/bundle'}, ['GPU-a']),
                     ({'lxc.mount.entry': '/dev/nvidia7 dev/nvidia0 ext4 defaults 0 0'}, []),
                     ({'lxc.mount.entry': '/dev/bundle dev/gpus none rbind 0 0'}, ['GPU-a'])]
            for config, expected in cases:
                with self.subTest(config=config):
                    guest = {'kind': 'lxc', 'id': 101, 'config': config}
                    with patch.object(Path, 'rglob', side_effect=AssertionError('No recursive traversal')):
                        self.assertEqual([g['uuid'] for g in self.manager().plan(guest)], expected)
            (root / 'broken').symlink_to(root / 'no-device')
            for source in ('/dev/absent-alias', '/dev/broken'):
                guest = {'kind': 'lxc', 'id': 101, 'config': {'dev0': source}}
                with self.subTest(source=source), self.assertRaises(RuntimeError):
                    self.manager().plan(guest)

    def test_qemu_rejects_duplicate_pci_inventory_and_virtual_functions(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(gpu_module, 'SYS_PCI', Path(tmp)):
            root = Path(tmp)
            self.pci(root, '0000:01:00.0')
            guest = {'kind': 'qemu', 'id': 102, 'config': {'hostpci0': '01:00.0'}}
            r = Runner(xml(('GPU-a', 1, '01:00.0'), ('GPU-b', 2, '00000000:01:00.0')))
            with self.assertRaises(RuntimeError):
                self.manager(r).plan(guest)
            (root / '0000:01:00.0' / 'physfn').symlink_to(root / '0000:02:00.0')
            with self.assertRaises(RuntimeError):
                self.manager().plan(guest)


if __name__ == '__main__':
    unittest.main()
