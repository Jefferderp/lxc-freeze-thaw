"""Review reproductions: no live Proxmox/NVIDIA commands."""
import ast
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from test_controller import heater
import heater_gpu
from test_gpu import Runner


class ReviewRegressions(unittest.TestCase):
    def test_lxc_equals_assignments_preserve_values_and_unselected_discovery(self):
        text = ('tags: other\nlxc.cgroup2.devices.allow = c 195:* rwm\n'
                'lxc.mount.entry = /dev/nvidia7 dev/nvidia7 none bind 0 0\n'
                'lxc.mount.entry: /dev/nvidia2 dev/nvidia2 none bind 0 0\n')
        config = heater.active_config(text)
        self.assertEqual(config['lxc.cgroup2.devices.allow'], ['c 195:* rwm'])
        self.assertEqual(config['lxc.mount.entry'], [
            '/dev/nvidia7 dev/nvidia7 none bind 0 0',
            '/dev/nvidia2 dev/nvidia2 none bind 0 0'])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'lxc').mkdir()
            (root / 'qemu-server').mkdir()
            (root / 'lxc/125.conf').write_text(text)
            (root / 'lxc/126.conf').write_text('tags: heater\n')
            self.assertEqual([g['id'] for g in heater.discover(root, 'heater')], [126])

    def test_nvidia_mutations_require_error_on_warning_host_and_guest(self):
        runner = Runner()
        manager = heater_gpu.GPUManager(runner, {}, 'sammy')
        for vmid in (None, 200):
            gpu = {'uuid': 'GPU-a', 'vmid': vmid, 'executable': '/usr/bin/nvidia-smi',
                   'key': ('host:' if vmid is None else 'qemu:200:') + 'GPU-a'}
            for action in ('freeze', 'thaw'):
                with self.subTest(vmid=vmid, action=action):
                    runner.calls.clear()
                    # QGA status behavior is covered separately; isolate the mutation args.
                    with patch.object(manager, '_guest_command', side_effect=lambda v, e, a: runner.calls.append(a)):
                        manager.apply(gpu, action)
                    self.assertEqual(len(runner.calls), 2)
                    for call in runner.calls:
                        self.assertIn('--error-on-warning', call)

    def test_warning_failure_keeps_stdout_and_stderr_diagnostics(self):
        runner = Runner()
        runner.response = {'exited': 1, 'exitcode': 3, 'out-data': 'clock warning',
                           'err-data': 'driver diagnostic'}
        manager = heater_gpu.GPUManager(runner, {}, 'sammy')
        gpu = {'key': 'qemu:200:GPU-a', 'uuid': 'GPU-a', 'vmid': 200,
               'executable': '/usr/bin/nvidia-smi'}
        with self.assertRaises(heater_gpu.GPUError) as caught:
            manager.apply(gpu, 'freeze')
        self.assertIn('clock warning', str(caught.exception))
        self.assertIn('driver diagnostic', str(caught.exception))
        result = heater.subprocess.CompletedProcess([], 3, stdout='clock warning', stderr='driver diagnostic')
        with patch.object(heater.subprocess, 'run', return_value=result):
            with self.assertRaises(heater.ControlError) as caught:
                heater.checked_runner(1)(['nvidia-smi', '--error-on-warning'])
        self.assertIn('clock warning', str(caught.exception))
        self.assertIn('driver diagnostic', str(caught.exception))

    def test_monitor_authority_rejects_status_fallback_and_malformed_responses(self):
        guest = {'kind': 'qemu', 'id': 200, 'config': {}}
        responses = [json.dumps('ERROR: monitor unavailable'), json.dumps('VM status: paused (io-error)'),
                     json.dumps('VM status: suspended'), json.dumps('VM status: io-error'),
                     json.dumps({'status': 'running'}), 'not json', json.dumps(None)]
        for response in responses:
            calls = []
            def run(argv):
                calls.append(argv)
                if argv[:2] == ['pvesh', 'get']:
                    return json.dumps({'status': 'running', 'qmpstatus': 'running', 'pid': 123})
                if argv[:2] == ['pvesh', 'create']:
                    self.assertEqual(argv, ['pvesh', 'create', '/nodes/sammy/qemu/200/monitor',
                                           '--command', 'info status', '--output-format', 'json'])
                    return response
                self.fail('must not execute QGA or CPU mutation after monitor failure')
            with self.subTest(response=response):
                cpu = heater.GuestControl(run, 'sammy')
                with self.assertRaises(heater.ControlError):
                    cpu.state(guest)
                manager = heater_gpu.GPUManager(run, {}, 'sammy')
                with self.assertRaises(heater_gpu.GPUError):
                    manager._guest_command(200, '/usr/bin/nvidia-smi', ['-q', '-x'])

    def test_monitor_overrides_fallback_and_accepts_only_exact_running_paused(self):
        for actual in ('running', 'paused'):
            calls = []
            def run(argv):
                calls.append(argv)
                if argv[:2] == ['pvesh', 'get']:
                    return json.dumps({'status': 'running', 'qmpstatus': 'running', 'pid': 123})
                if argv[:2] == ['pvesh', 'create']:
                    return json.dumps('  VM status: ' + actual + '\n')
                return json.dumps({'exited': 1, 'exitcode': 0, 'out-data': 'inventory'})
            with self.subTest(actual=actual):
                cpu = heater.GuestControl(run, 'sammy')
                self.assertEqual(cpu.state({'kind': 'qemu', 'id': 200}), {'state': actual, 'pid': 123})
                manager = heater_gpu.GPUManager(run, {}, 'sammy')
                if actual == 'paused':
                    with self.assertRaises(heater_gpu.GPUError):
                        manager._guest_command(200, '/usr/bin/nvidia-smi', ['-q', '-x'])
                    self.assertFalse(any(c[0] == 'qm' for c in calls))
                else:
                    self.assertEqual(manager._guest_command(200, '/usr/bin/nvidia-smi', ['-q', '-x']), 'inventory')

    def test_paused_vm_host_gpu_receipt_does_not_skip_reapplication(self):
        vm = {'kind': 'qemu', 'id': 200, 'config': {}}
        lxc = {'kind': 'lxc', 'id': 125, 'config': {}}
        state = {'state': 'running', 'pid': 123}
        events = []
        class CPU:
            def state(self, guest): return dict(state)
            def change(self, guest, action): state['state'] = 'paused' if action == 'freeze' else 'running'
            def verify(self, guest, action):
                if state['state'] != ('paused' if action == 'freeze' else 'running'):
                    raise RuntimeError('wrong CPU state')
        class GPU:
            def plan(self, guest):
                events.append(('plan', guest['kind']))
                return [{'key': 'host:GPU-a', 'uuid': 'GPU-a', 'vmid': None}]
            def apply(self, gpu, action): events.append(('apply', action))
            def verify(self, gpu): pass
        with tempfile.TemporaryDirectory() as temp:
            selection = [vm]
            ctl = heater.Controller(CPU(), GPU(), {}, Path(temp), lambda: selection)
            ctl.execute(selection, 'freeze')
            selection = [lxc]
            ctl.execute(selection, 'thaw', gpu_only=True)
            selection = [vm]
            ctl.execute(selection, 'freeze')
        self.assertEqual([e for e in events if e[0] == 'apply'],
                         [('apply', 'freeze'), ('apply', 'thaw'), ('apply', 'freeze')])
        self.assertEqual(events.count(('plan', 'qemu')), 2)

    def test_release_publication_is_staged_after_verification_static_contract(self):
        # Do not run the packager: parent owns archive publication. Check its
        # source contract without executing main or writing any archive.
        import build_release
        self.assertIn('test_review_regressions.py', build_release.FILES)
        tree = ast.parse(Path(build_release.__file__).read_text())
        main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main')
        calls = [n for n in ast.walk(main) if isinstance(n, ast.Call)]
        publishes = [n for n in calls if ast.unparse(n.func) == 'os.replace'
                     and ast.unparse(n.args[1]) == 'archive']
        self.assertEqual(len(publishes), 1)
        extracted_checks = [n for n in calls if ast.unparse(n.func) == 'verify'
                            and ast.unparse(n.args[0]) == 'extracted']
        self.assertLess(extracted_checks[0].lineno, publishes[0].lineno)
        for n in calls:
            if ast.unparse(n.func) == 'tarfile.open' and len(n.args) > 1 and 'w' in ast.literal_eval(n.args[1]):
                self.assertNotEqual(ast.unparse(n.args[0]), 'archive')

    def test_empty_cgroup_cannot_certify_running_or_paused_guest(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            base = root / '125'
            base.mkdir()
            cpu = heater.GuestControl(lambda argv: '', 'sammy', root, .01)
            for populated in ('populated 0\n', '', 'populated 2\n'):
                for value in ('0', '1'):
                    (base / 'cgroup.freeze').write_text(value)
                    (base / 'cgroup.events').write_text(populated + 'frozen ' + value + '\n')
                    with self.subTest(populated=populated, value=value), self.assertRaises(heater.ControlError):
                        cpu.state({'kind': 'lxc', 'id': 125})

    def test_status_commit_failure_does_not_advance_marker(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            guest = {'kind': 'lxc', 'id': 125, 'config': {}}
            ctl = heater.Controller(None, None, {}, root, lambda: [guest])
            save = ctl.save
            calls = []
            def failing_save():
                calls.append(True)
                if len(calls) == 2:
                    raise OSError('injected disk-full at status commit')
                save()
            with patch.object(ctl, '_execute'), patch.object(ctl, 'save', failing_save):
                with self.assertRaises(heater.ControlError):
                    ctl.execute([guest], 'thaw', no_gpu=True, marker=True)
            self.assertFalse(ctl.marker_path.exists())

    def test_no_status_write_after_marker_mutation(self):
        for action in ('thaw', 'freeze'):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as temp:
                ctl = heater.Controller(None, None, {}, Path(temp), lambda: [])
                if action == 'freeze':
                    ctl.marker_path.write_text('old')
                save = ctl.save
                def guarded_save():
                    self.assertEqual(ctl.marker_path.exists(), action == 'freeze',
                                     'status write happened after marker commit')
                    save()
                with patch.object(ctl, '_execute'), patch.object(ctl, 'save', guarded_save):
                    ctl.execute([], action, marker=True)
                self.assertEqual(ctl.marker_path.exists(), action == 'thaw')

    def test_marker_write_failure_restores_previous_bytes(self):
        for previous in (None, b'old\xff'):
            with self.subTest(previous=previous), tempfile.TemporaryDirectory() as temp:
                ctl = heater.Controller(None, None, {}, Path(temp), lambda: [])
                if previous is not None:
                    ctl.marker_path.write_bytes(previous)
                write = heater.atomic_write
                attempts = []
                def failing_write(path, text):
                    write(path, text)
                    if path == ctl.marker_path:
                        attempts.append(True)
                        if len(attempts) == 1:
                            raise OSError('injected failure after marker replace')
                with patch.object(ctl, '_execute'), patch.object(heater, 'atomic_write', failing_write):
                    with self.assertRaisesRegex(heater.ControlError, 'previous marker restored'):
                        ctl.execute([], 'thaw', marker=True)
                self.assertEqual(ctl.marker_path.read_bytes() if ctl.marker_path.exists() else None,
                                 previous)

    def test_marker_failure_records_error_without_masking_failed_error_save(self):
        for fail_error_save in (False, True):
            with self.subTest(fail_error_save=fail_error_save), tempfile.TemporaryDirectory() as temp:
                ctl = heater.Controller(None, None, {}, Path(temp), lambda: [])
                write = heater.atomic_write
                save = ctl.save
                def failing_write(path, text):
                    if path == ctl.marker_path:
                        raise OSError('marker unavailable')
                    write(path, text)
                def maybe_failing_save():
                    if fail_error_save and ctl.record['status'] == 'error':
                        raise OSError('error journal unavailable')
                    save()
                with patch.object(ctl, '_execute'), patch.object(heater, 'atomic_write', failing_write), \
                        patch.object(ctl, 'save', maybe_failing_save):
                    with self.assertRaisesRegex(heater.ControlError, 'Marker commit failed: marker unavailable') as raised:
                        ctl.execute([], 'thaw', marker=True)
                self.assertEqual(ctl.record['status'], 'error')
                if fail_error_save:
                    self.assertIn('error journal unavailable', str(raised.exception))
                else:
                    self.assertEqual(json.loads(ctl.state_path.read_text())['status'], 'error')
                self.assertFalse(ctl.marker_path.exists())

    def test_marker_readback_failure_restores_removed_marker(self):
        with tempfile.TemporaryDirectory() as temp:
            ctl = heater.Controller(None, None, {}, Path(temp), lambda: [])
            ctl.marker_path.write_bytes(b'old\xff')
            read = Path.read_bytes
            calls = []
            def failing_read(path):
                if path == ctl.marker_path:
                    calls.append(True)
                    if len(calls) == 2:
                        raise PermissionError('injected marker readback failure')
                return read(path)
            with patch.object(ctl, '_execute'), patch.object(Path, 'read_bytes', failing_read):
                with self.assertRaisesRegex(heater.ControlError, 'previous marker restored'):
                    ctl.execute([], 'freeze', marker=True)
            self.assertEqual(ctl.marker_path.read_bytes(), b'old\xff')

    def test_marker_restore_failure_reports_unknown_not_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            ctl = heater.Controller(None, None, {}, Path(temp), lambda: [])
            write = heater.atomic_write
            def failing_write(path, text):
                write(path, text)
                if path == ctl.marker_path:
                    raise OSError('injected marker failure')
            with patch.object(ctl, '_execute'), patch.object(heater, 'atomic_write', failing_write), \
                    patch.object(Path, 'unlink', side_effect=OSError('injected restore failure')):
                with self.assertRaisesRegex(heater.ControlError, 'marker state unknown.*restore failure'):
                    ctl.execute([], 'thaw', marker=True)
            self.assertTrue(ctl.marker_path.exists())

    def test_disk_full_error_reporting_does_not_mask_original_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            ctl = heater.Controller(None, None, {}, Path(temp), lambda: [])
            save = ctl.save
            calls = []
            def failing_save():
                calls.append(True)
                if len(calls) > 1:
                    raise OSError('disk full')
                save()
            with patch.object(ctl, '_execute', side_effect=RuntimeError('workload failure')), \
                    patch.object(ctl, 'save', failing_save):
                with self.assertRaisesRegex(heater.ControlError, 'workload failure.*status.*disk full'):
                    ctl.execute([], 'thaw', marker=True)
            self.assertFalse(ctl.marker_path.exists())

    def test_ordinary_data_mount_does_not_trigger_gpu_directory_scan(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp) / 'data'
            data.mkdir()
            guest = {'kind': 'lxc', 'id': 125,
                     'config': {'mp0': str(data) + ',mp=/data'}}
            manager = heater_gpu.GPUManager(Runner(), {}, 'sammy')
            configs = [guest['config'], {'mp0': f'volume={data},mp=/data'},
                       {'mp0': f'mp=/data,volume={data}'},
                       {'lxc.mount.entry': f'{data} data none bind 0 0'},
                       {'lxc.mount.entry': f'{data} data none rbind 0 0'}]
            with patch.object(heater_gpu.os, 'scandir', side_effect=AssertionError('data crawl forbidden')):
                for config in configs:
                    with self.subTest(config=config):
                        guest['config'] = config
                        self.assertEqual(manager.plan(guest), [])

    def test_device_directory_aliases_explicit_bundles_and_volume_fields(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dev = root / 'dev'
            dev.mkdir()
            (dev / 'nvidia7').touch()
            bundle = root / 'custom'
            bundle.mkdir()
            (bundle / 'gpu').symlink_to(dev / 'nvidia7')
            (dev / 'bundle').mkdir()
            (dev / 'bundle' / 'gpu').symlink_to(dev / 'nvidia7')
            alias = root / 'dev-alias'
            alias.symlink_to(dev / 'bundle')
            configs = [{'mp0': f'{alias},mp=/data'},
                       {'mp0': 'volume=/dev/bundle,mp=/data'},
                       {'mp0': 'mp=/data,volume=/dev/bundle'},
                       {'mp0': f'{bundle},mp=/dev/gpus'},
                       {'dev0': f'path={bundle}'},
                       {'lxc.mount.entry': f'{bundle} dev/gpus none bind 0 0'},
                       {'lxc.mount.entry': f'{bundle} /dev/gpus none rbind 0 0'}]
            manager = heater_gpu.GPUManager(Runner(), {}, 'sammy')
            with patch.object(heater_gpu, 'DEV_ROOT', dev):
                for config in configs:
                    with self.subTest(config=config):
                        result = manager.plan({'kind': 'lxc', 'id': 125, 'config': config})
                        self.assertEqual([g['uuid'] for g in result], ['GPU-a'])
                # A custom bundle in an ordinary data bind is deliberately not inferred.
                with patch.object(heater_gpu.os, 'scandir', side_effect=AssertionError('no data crawl')):
                    result = manager.plan({'kind': 'lxc', 'id': 125,
                                           'config': {'mp0': f'{bundle},mp=/data'}})
                    self.assertEqual(result, [])


if __name__ == '__main__':
    unittest.main()
