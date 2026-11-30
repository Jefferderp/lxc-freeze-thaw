import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location('heater', Path(__file__).with_name('lxc-freeze-thaw.py'))
heater = importlib.util.module_from_spec(SPEC) if SPEC and SPEC.loader and Path(SPEC.origin).exists() else None
if heater:
    SPEC.loader.exec_module(heater)


class DiscoveryTests(unittest.TestCase):
    def test_exact_local_tag_current_section_both_types(self):
        self.assertIsNotNone(heater, 'tag-aware controller must exist')
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'lxc').mkdir()
            (root / 'qemu-server').mkdir()
            (root / 'lxc/125.conf').write_text('hostname: worker\ntags: batch;heater\ndev0: /dev/nvidia0,uid=0\nlxc.mount.entry: /dev/a a none bind 0 0\nlxc.mount.entry: /dev/b b none bind 0 0\n[snapshot]\ntags: retired\n')
            (root / 'qemu-server/200.conf').write_text('name: vm\ntags: heater\n[PENDING]\nhostpci0: 01:00.0\n')
            (root / 'lxc/126.conf').write_text('tags: heater-other\n')
            (root / 'lxc/127.conf').write_text('tags: heater\ntemplate: 1\n')
            found = heater.discover(root, 'heater')
            self.assertEqual([(g['kind'], g['id']) for g in found], [('lxc',125), ('qemu',200)])
            self.assertEqual(len(found[0]['config']['lxc.mount.entry']), 2)
            self.assertNotIn('hostpci0', found[1]['config'])
            self.assertEqual(found[0]['name'], 'worker')
            self.assertRaises(heater.ControlError, heater.discover, root, 'absent')


class GuestStateTests(unittest.TestCase):
    def test_completed_cgroup_not_requested_state(self):
        self.assertTrue(hasattr(heater, 'GuestControl'), 'guest state controller missing')
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            cg = root / '125'
            cg.mkdir()
            (cg / 'cgroup.freeze').write_text('1')
            (cg / 'cgroup.events').write_text('populated 1\nfrozen 0\n')
            ctl = heater.GuestControl(lambda argv: '', 'sammy', root, 0.01)
            guest = {'kind':'lxc', 'id':125, 'config':{}}
            self.assertRaises(heater.ControlError, ctl.verify, guest, 'freeze')
            (cg / 'cgroup.events').write_text('populated 1\nfrozen 1\n')
            ctl.verify(guest, 'freeze')
            (cg / 'cgroup.freeze').write_text('0')
            self.assertRaises(heater.ControlError, ctl.verify, guest, 'thaw')
            (cg / 'cgroup.events').write_text('populated 1\nfrozen 0\n')
            ctl.verify(guest, 'thaw')

    def test_qemu_suspend_resume_and_idempotence(self):
        self.assertTrue(hasattr(heater, 'GuestControl'), 'guest state controller missing')
        calls = []
        state = {'status':'running', 'qmpstatus':'running', 'pid':1234}
        def run(argv):
            calls.append(argv)
            if argv[:2] == ['pvesh', 'get']:
                return json.dumps(state)
            if argv[:2] == ['pvesh', 'create']:
                return json.dumps('VM status: ' + state['qmpstatus'])
            if argv[:2] == ['qm','suspend']:
                self.assertEqual(argv, ['qm','suspend','200','--todisk','0'])
                state['qmpstatus'] = 'paused'
            elif argv[:2] == ['qm','resume']:
                state['qmpstatus'] = 'running'
            else:
                self.fail(argv)
            return ''
        ctl = heater.GuestControl(run, 'sammy', Path('/nonexistent'), .01)
        guest = {'kind':'qemu', 'id':200, 'config':{}}
        ctl.change(guest, 'freeze')
        ctl.change(guest, 'freeze')
        ctl.verify(guest, 'freeze')
        ctl.change(guest, 'thaw')
        ctl.change(guest, 'thaw')
        self.assertEqual(sum(c[:2] == ['qm','suspend'] for c in calls), 1)
        self.assertEqual(sum(c[:2] == ['qm','resume'] for c in calls), 1)
        state['qmpstatus'] = 'io-error'
        self.assertRaises(heater.ControlError, ctl.state, guest)
        state.update(status='stopped', qmpstatus='stopped')
        self.assertRaises(heater.ControlError, ctl.change, guest, 'thaw')


class EngineTests(unittest.TestCase):
    def test_gpu_only_deduplicates_and_updates_marker_without_cpu_calls(self):
        self.assertTrue(hasattr(heater, 'Controller'), 'batch controller missing')
        guests = [{'kind':'lxc', 'id':n, 'name':str(n), 'config':{}} for n in [125,148]]
        events = []
        class CPU:
            def state(self, g):
                raise AssertionError('GPU-only LXC must not need cgroups')
            change = state
            verify = state
        class GPU:
            def plan(self, g):
                return [{'key':'host:GPU-test', 'uuid':'GPU-test', 'vmid':None}]
            def apply(self, gpu, action):
                events.append(action)
            def verify(self, gpu):
                events.append('verify')
        with tempfile.TemporaryDirectory() as d:
            ctl = heater.Controller(CPU(), GPU(), {}, Path(d), lambda: guests)
            ctl.execute(guests, 'thaw', gpu_only=True, marker=True)
            marker = Path(d) / 'homeassistant-heater-isrunning'
            self.assertTrue(marker.exists())
            ctl.execute(guests, 'freeze', gpu_only=True, marker=True)
            self.assertFalse(marker.exists())
            self.assertEqual(events.count('freeze'), 1)
            self.assertEqual(events.count('thaw'), 1)
            self.assertEqual(json.loads((Path(d)/'homeassistant-heater-state.json').read_text())['status'], 'ok')

    def test_qemu_gpu_order_receipt_and_resume_before_agent(self):
        self.assertTrue(hasattr(heater, 'Controller'), 'batch controller missing')
        guest = {'kind':'qemu','id':200,'name':'vm','config':{'hostpci0':'01:00.0'}}
        events = []
        state = {'state':'running','pid':45}
        class CPU:
            def state(self, g): return dict(state)
            def change(self, g, action):
                events.append('cpu:'+action)
                state['state'] = 'paused' if action == 'freeze' else 'running'
            def verify(self, g, action):
                if state['state'] != ('paused' if action == 'freeze' else 'running'):
                    raise RuntimeError('wrong CPU state')
        class GPU:
            def plan(self, g):
                if state['state'] == 'paused': raise RuntimeError('QGA unavailable while paused')
                events.append('plan')
                return [{'key':'qemu:200:GPU-test','uuid':'GPU-test','vmid':200}]
            def apply(self, gpu, action):
                if state['state'] == 'paused': raise RuntimeError('QGA unavailable while paused')
                events.append('gpu:'+action)
            def verify(self, gpu):
                if state['state'] == 'paused': raise RuntimeError('QGA unavailable while paused')
        with tempfile.TemporaryDirectory() as d:
            ctl = heater.Controller(CPU(), GPU(), {}, Path(d), lambda:[guest])
            ctl.execute([guest], 'freeze', marker=True)
            self.assertLess(events.index('gpu:freeze'), events.index('cpu:freeze'))
            ctl = heater.Controller(CPU(), GPU(), {}, Path(d), lambda:[guest])
            ctl.execute([guest], 'freeze', marker=True)
            self.assertEqual(events.count('gpu:freeze'),1)
            ctl.execute([guest], 'thaw', marker=True)
            self.assertLess(events.index('cpu:thaw'),events.index('gpu:thaw'))
            self.assertTrue((Path(d)/'homeassistant-heater-isrunning').exists())
            ctl.execute([guest], 'freeze', marker=True)
            state['pid'] = 46
            self.assertRaises(heater.ControlError, ctl.execute, [guest], 'freeze', marker=True)

    def test_selection_change_and_gpu_verification_failure_block_marker(self):
        guest = {'kind':'lxc','id':125,'name':'ct','config':{'tags':'heater'}}
        class GPU:
            def plan(self,g): return [{'key':'host:GPU-test','uuid':'GPU-test','vmid':None}]
            def apply(self,g,a): pass
            def verify(self,g): pass
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d)/'homeassistant-heater-isrunning'
            marker.write_text('prior')
            ctl = heater.Controller(None,GPU(),{},Path(d),lambda:[])
            self.assertRaises(heater.ControlError,ctl.execute,[guest],'freeze',gpu_only=True,marker=True)
            self.assertEqual(marker.read_text(),'prior')
            gpu = GPU()
            def fail(g): raise RuntimeError('GPU disappeared')
            gpu.verify = fail
            ctl = heater.Controller(None,gpu,{},Path(d),lambda:[guest])
            self.assertRaises(heater.ControlError,ctl.execute,[guest],'freeze',gpu_only=True,marker=True)
            self.assertEqual(marker.read_text(),'prior')

    def test_gpu_only_paused_vm_is_not_resumed(self):
        guest = {'kind':'qemu','id':200,'name':'vm','config':{}}
        class CPU:
            def state(self,g): return {'state':'paused','pid':23}
            def change(self,*args): raise AssertionError('CPU mutation forbidden')
        class GPU:
            def plan(self,g): raise AssertionError('No guest commands while paused')
        with tempfile.TemporaryDirectory() as d:
            ctl = heater.Controller(CPU(),GPU(),{},Path(d),lambda:[guest])
            with self.assertRaisesRegex(heater.ControlError,'requires a running VM'):
                ctl.execute([guest],'thaw',gpu_only=True,marker=True)
            self.assertFalse((Path(d)/'homeassistant-heater-isrunning').exists())

    def test_gpu_preflight_failure_happens_before_any_cpu_changes(self):
        guests = [{'kind':'lxc','id':n,'name':'ct','config':{}} for n in [125,148]]
        class CPU:
            def state(self,g): return {'state':'running','pid':None}
            def change(self,*args): raise AssertionError('Premature mutation')
        class GPU:
            def plan(self,g):
                if g['id']==148: raise RuntimeError('GPU unavailable')
                return []
        with tempfile.TemporaryDirectory() as d:
            ctl = heater.Controller(CPU(),GPU(),{},Path(d),lambda:guests)
            with self.assertRaisesRegex(heater.ControlError,'GPU unavailable'):
                ctl.execute(guests,'freeze',marker=True)

    def test_lxc_reset_failure_does_not_thaw_cpu(self):
        guest = {'kind':'lxc','id':125,'name':'ct','config':{}}
        class CPU:
            def state(self,g): return {'state':'paused','pid':None}
            def change(self,*args): raise AssertionError('Must not thaw after GPU failure')
            def verify(self,g,a): raise RuntimeError('still frozen')
        class GPU:
            def plan(self,g): return [{'key':'host:GPU-test','uuid':'GPU-test','vmid':None}]
            def apply(self,g,a): raise RuntimeError('reset failed')
            def verify(self,g): pass
        with tempfile.TemporaryDirectory() as d:
            ctl = heater.Controller(CPU(),GPU(),{},Path(d),lambda:[guest])
            with self.assertRaisesRegex(heater.ControlError,'reset failed'):
                ctl.execute([guest],'thaw',marker=True)
            self.assertFalse((Path(d)/'homeassistant-heater-isrunning').exists())

    def test_cpu_only_freeze_never_certifies_gpu_success(self):
        guest={'kind':'qemu','id':200,'name':'vm','config':{'hostpci0':'01:00.0'}}
        state={'state':'running','pid':45}
        class CPU:
            def state(self,g): return dict(state)
            def change(self,g,a): state['state']='paused' if a=='freeze' else 'running'
            def verify(self,g,a): pass
        class GPU:
            def plan(self,g): raise RuntimeError('QGA paused; cannot discover')
        with tempfile.TemporaryDirectory() as d:
            ctl=heater.Controller(CPU(),GPU(),{},Path(d),lambda:[guest])
            ctl.execute([guest],'freeze',no_gpu=True)
            self.assertNotIn('qemu:200',ctl.record['receipts'])
            self.assertRaises(heater.ControlError,ctl.execute,[guest],'freeze')

    def test_vm_restart_during_freeze_does_not_leave_reusable_receipt(self):
        guest={'kind':'qemu','id':200,'name':'vm','config':{}}
        state={'state':'running','pid':45}
        class CPU:
            def state(self,g): return dict(state)
            def change(self,g,a): state.update(state='paused',pid=46)
            def verify(self,g,a): pass
        class GPU:
            def plan(self,g): return []
        with tempfile.TemporaryDirectory() as d:
            ctl=heater.Controller(CPU(),GPU(),{},Path(d),lambda:[guest])
            self.assertRaises(heater.ControlError,ctl.execute,[guest],'freeze')
            self.assertNotIn('qemu:200',ctl.record['receipts'])

    def test_shared_gpu_failure_is_not_retried_for_another_guest(self):
        guests=[{'kind':'lxc','id':n,'name':'ct','config':{}} for n in [125,148]]
        attempts=[]
        class GPU:
            def plan(self,g): return [{'key':'host:GPU-test','uuid':'GPU-test','vmid':None}]
            def apply(self,g,a):
                attempts.append(g['key'])
                raise RuntimeError('mutation outcome unknown')
            def verify(self,g): pass
        with tempfile.TemporaryDirectory() as d:
            ctl=heater.Controller(None,GPU(),{},Path(d),lambda:guests)
            self.assertRaises(heater.ControlError,ctl.execute,guests,'freeze',gpu_only=True)
            self.assertEqual(attempts,['host:GPU-test'])

    def test_failed_operation_keeps_marker_and_writes_error(self):
        self.assertTrue(hasattr(heater, 'Controller'), 'batch controller missing')
        guests = [{'kind':'lxc', 'id':125, 'name':'ct', 'config':{}}]
        class CPU:
            def state(self, g): return {'state':'running','pid':None}
            def change(self, g, action): raise RuntimeError('injected failure')
            def verify(self, g, action): raise RuntimeError('not frozen')
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d)/'homeassistant-heater-isrunning'
            marker.write_text('old')
            ctl = heater.Controller(CPU(), None, {}, Path(d), lambda: guests)
            self.assertRaises(heater.ControlError, ctl.execute, guests, 'freeze', no_gpu=True, marker=True)
            self.assertEqual(marker.read_text(), 'old')
            state = json.loads((Path(d)/'homeassistant-heater-state.json').read_text())
            self.assertEqual(state['status'], 'error')
            self.assertIn('injected failure', str(state))


class CLITests(unittest.TestCase):
    def test_missing_config_defaults_and_no_gpu_validation(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'defaults.json'
            settings = heater.load_settings(path)
            self.assertIs(settings['no_gpu'], True)
            self.assertIs(settings['gpu_only'], False)
            for invalid in ('true', 1, None):
                path.write_text(json.dumps({'no_gpu': invalid}))
                with self.assertRaisesRegex(heater.ControlError, 'no_gpu must be a JSON boolean'):
                    heater.load_settings(path)

    def test_legacy_entry_points_tag_discovery_and_gpu_only_flags(self):
        import subprocess
        directory = Path(__file__).parent
        for name in ['lxc-freeze-thaw.py','homeassistant-heater-on.sh','homeassistant-heater-off.sh','homeassistant-heater-control.sh']:
            self.assertTrue((directory/name).is_file(), name + ' missing')
        for name in ['homeassistant-heater-on.sh', 'homeassistant-heater-off.sh']:
            result = subprocess.run(['bash',str(directory/name),'--help'],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertIn('--gpu-only',result.stdout)
            self.assertIn('--tag',result.stdout)
        self.assertTrue(hasattr(heater,'main'), 'CLI main missing')
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p/'lxc').mkdir(); (p/'qemu-server').mkdir()
            (p/'lxc/125.conf').write_text('tags: selected\n')
            cfg = p/'config.json'
            cfg.write_text(json.dumps({'pve_root':d,'node':'sammy','tag':'selected'}))
            import contextlib
            import io
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(heater.main(['list','--config',str(cfg)]),0)
                self.assertEqual(heater.main(['list','--config',str(cfg),'--tag','no-match']),1)
                self.assertEqual(heater.main(['list','--config',str(cfg),'--tag','']),1)
                self.assertEqual(heater.main(['f','125','--config',str(cfg),'--gpu-only','--no-gpu']),2)
            self.assertFalse((p/'homeassistant-heater-isrunning').exists())


if __name__ == '__main__':
    unittest.main()
