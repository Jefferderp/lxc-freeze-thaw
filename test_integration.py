"""Exercise standalone CLI processes against simulated Proxmox and cgroup files."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = Path(__file__).parent


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.dest = self.root/'installed'
        self.pve = self.root/'pve'
        self.cg = self.root/'cgroups'
        for directory in [self.pve/'lxc',self.pve/'qemu-server',self.cg/'125',self.root/'bin']:
            directory.mkdir(parents=True)
        (self.pve/'lxc/125.conf').write_text('tags: heater;batch\nhostname: worker\n')
        (self.pve/'lxc/126.conf').write_text('tags: not-heater\n')
        (self.pve/'qemu-server/200.conf').write_text('tags: heater\nname: vm\n')
        (self.cg/'125/cgroup.freeze').write_text('0')
        (self.cg/'125/cgroup.events').write_text('populated 1\nfrozen 0\n')
        self.vm = self.root/'vm.json'
        self.vm.write_text(json.dumps({'status':'running','qmpstatus':'running','pid':12345}))
        self.log = self.root/'commands.jsonl'
        self.options = ['--node', 'sammy', '--pve-root', str(self.pve),
                        '--cgroup-root', str(self.cg), '--timeout', '.5',
                        '--command-timeout', '2', '--lock-timeout', '.2']
        fake = '''#!PYTHON
import json,os,pathlib,sys
root=pathlib.Path(os.environ['FIXTURE_ROOT'])
args=sys.argv[1:]
name=pathlib.Path(sys.argv[0]).name
with (root/'commands.jsonl').open('a') as out: out.write(json.dumps([name]+args)+'\\n')
path=root/'vm.json'
state=json.loads(path.read_text())
if name=='pvesh' and args==['get','/nodes/sammy/qemu/200/status/current','--output-format','json']:
 print(json.dumps(state))
elif name=='pvesh' and args==['create','/nodes/sammy/qemu/200/monitor','--command','info status','--output-format','json']:
 print(json.dumps(state.get('monitor_reply','VM status: '+state['qmpstatus'])))
elif name=='qm' and args==['suspend','200','--todisk','0']:
 state['qmpstatus']='paused'; path.write_text(json.dumps(state))
elif name=='qm' and args==['resume','200']:
 state['qmpstatus']='running'; path.write_text(json.dumps(state))
else:
 print('UNEXPECTED COMMAND '+repr([name]+args),file=sys.stderr); sys.exit(9)
'''.replace('PYTHON',sys.executable)
        for name in ['pvesh','qm','nvidia-smi']:
            executable = self.root/'bin'/name
            executable.write_text(fake)
            executable.chmod(0o700)
        self.env = dict(os.environ, PATH=str(self.root/'bin')+':'+os.environ['PATH'], FIXTURE_ROOT=str(self.root))
        self.stop = threading.Event()
        def kernel():
            while not self.stop.is_set():
                request = (self.cg/'125/cgroup.freeze').read_text()
                if request in ('0','1'):
                    temp = self.cg/'125/events.tmp'
                    temp.write_text('populated 1\nfrozen '+request+'\n')
                    temp.replace(self.cg/'125/cgroup.events')
                self.stop.wait(.002)
        thread = threading.Thread(target=kernel)
        thread.start()
        self.addCleanup(lambda:(self.stop.set(),thread.join()))

    def copy_runtime(self):
        self.dest.mkdir()
        for name in ('lxc-freeze-thaw.py', 'heater_gpu.py'):
            shutil.copy2(HERE/name, self.dest/name)

    def invoke(self, action, *args, expected=0):
        # Execute the script's shebang so the test-only GPU launcher can inject
        # device fixtures without modifying either copied runtime file.
        result = subprocess.run([str(self.dest/'lxc-freeze-thaw.py'), action, *args, *self.options],
                                capture_output=True,text=True,env=self.env,timeout=10)
        self.assertEqual(result.returncode,expected,result.stdout+result.stderr)
        return result

    def test_direct_cli_full_cpu_cycle_and_idempotence(self):
        self.copy_runtime()
        self.assertFalse(self.log.exists())
        for _ in range(2):
            self.invoke('freeze','--no-gpu')
            self.assertEqual((self.cg/'125/cgroup.freeze').read_text(),'1')
            self.assertEqual(json.loads(self.vm.read_text())['qmpstatus'],'paused')
        for _ in range(2):
            self.invoke('thaw','--no-gpu')
            self.assertEqual((self.cg/'125/cgroup.freeze').read_text(),'0')
            self.assertEqual(json.loads(self.vm.read_text())['qmpstatus'],'running')
        commands = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(commands.count(['qm','suspend','200','--todisk','0']),1)
        self.assertEqual(commands.count(['qm','resume','200']),1)
        self.assertFalse(any(c[0]=='nvidia-smi' for c in commands))
        self.assertEqual(json.loads((self.dest/'lxc-freeze-thaw-state.json').read_text())['status'],'ok')

    def enable_fake_gpus(self, include_vm=True):
        dev = self.root/'dev'; dev.mkdir()
        (dev/'nvidia7').touch()
        self.pci = self.root/'pci'; self.pci.mkdir()
        if include_vm:
            device = self.pci/'0000:01:00.0'; device.mkdir()
            (device/'vendor').write_text('0x10de')
            (device/'class').write_text('0x030000')
            (device/'driver').symlink_to(self.root/'drivers/vfio-pci')
            (self.pve/'qemu-server/200.conf').write_text('tags: heater\nname: vm\nhostpci0: 01:00.0,pcie=1\n')
        (self.pve/'lxc/125.conf').write_text('tags: heater\nhostname: ct\ndev0: path=/dev/nvidia7,uid=0\n')
        host_xml = '<nvidia_smi_log><gpu><uuid>GPU-host</uuid><minor_number>7</minor_number><pci><pci_bus_id>00000000:02:00.0</pci_bus_id></pci></gpu></nvidia_smi_log>'
        guest_xml = host_xml.replace('GPU-host','GPU-guest').replace('02:00.0','99:00.0')
        (self.root/'host.xml').write_text(host_xml)
        (self.root/'guest.xml').write_text(guest_xml)
        # Test-only Python launcher injects filesystem fixtures into the real GPU
        # backend. Both copied runtime files remain unchanged.
        launcher = '''#!PYTHON
import os,pathlib,runpy,sys
if sys.argv[1].startswith('-'):
 os.execv(sys.executable,[sys.executable]+sys.argv[1:])
script=sys.argv[1]; sys.argv=sys.argv[1:]
sys.path.insert(0,str(pathlib.Path(script).resolve().parent))
import heater_gpu
root=pathlib.Path(os.environ['FIXTURE_ROOT'])
heater_gpu.DEV_ROOT=root/'dev'; heater_gpu.SYS_PCI=root/'pci'
runpy.run_path(script,run_name='__main__')
'''.replace('PYTHON',sys.executable)
        (self.root/'bin/python3').write_text(launcher)
        (self.root/'bin/python3').chmod(0o700)
        fake = (self.root/'bin/qm').read_text()
        fake = fake.replace("else:\n print('UNEXPECTED COMMAND", """elif name=='qm' and args[:3]==['guest','exec','200']:
 if state['qmpstatus']!='running': print('paused',file=sys.stderr); sys.exit(5)
 command=args[args.index('--')+2:]
 if command==['-q','-x']: output=(root/'guest.xml').read_text()
 elif command[0:3]==['-i','GPU-guest','--error-on-warning']: output=''
 else: print('bad guest command',file=sys.stderr); sys.exit(6)
 print(json.dumps({'exited':1,'exitcode':0,'out-data':output}))
elif name=='nvidia-smi':
 if args==['-q','-x']: print((root/'host.xml').read_text())
 elif args==['--query-gpu=index,uuid','--format=csv,noheader,nounits']: print('0, GPU-host')
 elif args[0:3]==['-i','GPU-host','--error-on-warning']: pass
 else: print('bad host command',file=sys.stderr); sys.exit(7)
else:
 print('UNEXPECTED COMMAND""")
        for name in ['qm','pvesh','nvidia-smi']:
            (self.root/'bin'/name).write_text(fake)

    def test_default_mode_pauses_guests_without_any_gpu_commands(self):
        self.copy_runtime()
        self.enable_fake_gpus()
        result = self.invoke('freeze', '--dry-run')
        self.assertEqual(json.loads(result.stdout)['mode'], 'cpu-only')
        for action, frozen, vm_state in [('freeze', '1', 'paused'), ('thaw', '0', 'running')]:
            result = self.invoke(action)
            self.assertEqual(json.loads(result.stdout)['mode'], 'cpu-only')
            self.assertEqual((self.cg/'125/cgroup.freeze').read_text(), frozen)
            self.assertEqual(json.loads(self.vm.read_text())['qmpstatus'], vm_state)
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertFalse(any(c[0] == 'nvidia-smi' or c[:2] == ['qm', 'guest'] for c in calls))

    def test_gpu_mode_options_and_explicit_inventory(self):
        self.copy_runtime()
        self.enable_fake_gpus()
        for flags, expected in [
            ([], 'cpu-only'),
            (['--gpu'], 'gpu'),
            (['--gpu-only'], 'gpu-only'),
            (['--no-gpu'], 'cpu-only'),
        ]:
            with self.subTest(flags=flags):
                result = self.invoke('freeze', '--dry-run', *flags)
                data = json.loads(result.stdout)
                self.assertEqual(data['mode'], expected)
                self.assertEqual(any(g['gpus'] for g in data['targets']), expected != 'cpu-only')
        data = json.loads(self.invoke('detect-gpus').stdout)
        self.assertTrue(all(g['gpus'] for g in data['targets']))
        data = json.loads(self.invoke('freeze', '125', '-g', 'auto', '--dry-run').stdout)
        self.assertEqual(data['mode'], 'gpu')
        self.assertTrue(data['targets'][0]['gpus'])
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertFalse(any(c[:2] in (['qm', 'suspend'], ['qm', 'resume']) or '-lgc' in c or '-rgc' in c for c in calls))
        self.assertEqual((self.cg/'125/cgroup.freeze').read_text(), '0')

    def test_gpu_flag_and_index_selector_are_distinct(self):
        self.copy_runtime()
        self.enable_fake_gpus()
        help_text = self.invoke('--help').stdout
        self.assertIn('--gpu-indices', help_text)
        self.assertNotIn('--full', help_text)
        for selector in ('-g', '--gpu-indices'):
            for value in ('auto', '0'):
                with self.subTest(selector=selector, value=value):
                    result = self.invoke('freeze', '125',
                                         selector, value, '--dry-run')
                    data = json.loads(result.stdout)
                    self.assertEqual(data['mode'], 'gpu')
                    self.assertTrue(data['targets'][0]['gpus'])
        for flags in [('--gpu', '--gpu-only'), ('--gpu', '--no-gpu'), ('--gpu-only', '--no-gpu'),
                      ('--full',), ('--gpu-indices', '0')]:
            self.invoke('freeze', *flags,
                        expected=1 if flags[0] == '--gpu-indices' else 2)
        self.assertEqual((self.cg/'125/cgroup.freeze').read_text(), '0')
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertFalse(any(c[:2] in (['qm', 'suspend'], ['qm', 'resume']) or
                             '-lgc' in c or '-rgc' in c for c in calls))

    def test_real_gpu_backend_gpu_and_gpu_only_cycles(self):
        self.copy_runtime()
        self.enable_fake_gpus()
        self.invoke('freeze', '--gpu')
        self.assertEqual(json.loads(self.vm.read_text())['qmpstatus'],'paused')
        self.assertEqual((self.cg/'125/cgroup.freeze').read_text(),'1')
        self.invoke('freeze', '--gpu')
        result = self.invoke('thaw', '--gpu')
        self.assertEqual(json.loads(result.stdout)['mode'], 'gpu')
        state = json.loads((self.dest/'lxc-freeze-thaw-state.json').read_text())
        self.assertEqual(state['mode'], 'gpu')
        self.assertEqual((self.cg/'125/cgroup.freeze').read_text(),'0')
        self.assertEqual(json.loads(self.vm.read_text())['qmpstatus'],'running')
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        pause = calls.index(['qm','suspend','200','--todisk','0'])
        resume = calls.index(['qm','resume','200'])
        locks = [i for i,c in enumerate(calls) if c[0:3]==['qm','guest','exec'] and '-lgc' in c]
        resets = [i for i,c in enumerate(calls) if c[0:3]==['qm','guest','exec'] and '-rgc' in c]
        self.assertEqual(len(locks),1)
        self.assertLess(locks[0],pause)
        self.assertGreater(resets[0],resume)
        self.log.write_text('')
        for action in ('freeze', 'thaw'):
            self.invoke(action,'--gpu-only')
            self.assertEqual((self.cg/'125/cgroup.freeze').read_text(),'0')
            self.assertEqual(json.loads(self.vm.read_text())['qmpstatus'],'running')
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertFalse(any(c[:2] in (['qm','resume'],['qm','suspend']) for c in calls))
        self.assertTrue(any('-lgc' in c for c in calls))
        self.assertTrue(any('-rgc' in c for c in calls))

    def test_gpu_clock_and_guest_executable_options_reach_backend(self):
        self.copy_runtime()
        self.enable_fake_gpus()
        result = self.invoke('freeze', '--gpu-only', '--memory-clock', '810',
                             '--graphics-clock', '420',
                             '--vm-gpu-executable', '200=/custom/nvidia-smi')
        self.assertEqual(json.loads(result.stdout)['mode'], 'gpu-only')
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        for flag, clock in (('-lmc', '810'), ('-lgc', '420,420')):
            self.assertIn(['nvidia-smi', '-i', 'GPU-host', '--error-on-warning', flag, clock], calls)
            guest_calls = [c for c in calls if c[:4] == ['qm', 'guest', 'exec', '200'] and flag in c]
            self.assertEqual(len(guest_calls), 1)
            command = guest_calls[0][guest_calls[0].index('--') + 1:]
            self.assertEqual(command, ['/custom/nvidia-smi', '-i', 'GPU-guest',
                                       '--error-on-warning', flag, clock])
        self.assertFalse(any(c[:2] in (['qm', 'resume'], ['qm', 'suspend']) for c in calls))
        self.assertEqual((self.cg/'125/cgroup.freeze').read_text(), '0')
        self.assertEqual(json.loads(self.vm.read_text())['qmpstatus'], 'running')

    def test_monitor_error_exit_zero_prevents_cli_success_and_mutation(self):
        self.copy_runtime()
        state = json.loads(self.vm.read_text())
        state['monitor_reply'] = 'ERROR: monitor connection failed'
        # status/current still claims running, as Proxmox's fallback can do.
        self.vm.write_text(json.dumps(state))
        result = self.invoke('freeze', '--no-gpu', expected=1)
        self.assertIn('ERROR: monitor connection failed', result.stderr)
        self.assertEqual((self.cg / '125/cgroup.freeze').read_text(), '0')
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertFalse(any(c[0] in ('qm', 'nvidia-smi') for c in calls))

    def test_zero_targets_stopped_vm_and_lock_failure_prevent_mutation(self):
        self.copy_runtime()
        self.invoke('freeze','--no-gpu','--tag','missing',expected=1)
        self.assertFalse(self.log.exists())
        self.vm.write_text(json.dumps({'status':'stopped','qmpstatus':'stopped'}))
        self.invoke('freeze','--no-gpu',expected=1)
        self.assertEqual((self.cg/'125/cgroup.freeze').read_text(),'0')
        before = self.log.read_text()
        self.assertFalse(any(json.loads(line)[0] == 'qm' for line in before.splitlines()))
        import fcntl
        with (self.dest/'lxc-freeze-thaw.lock').open('a') as stream:
            fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
            result = self.invoke('freeze','--no-gpu',expected=1)
            self.assertIn('busy',result.stderr)
        self.assertEqual(self.log.read_text(), before)
        self.assertEqual((self.cg/'125/cgroup.freeze').read_text(),'0')


if __name__=='__main__':
    unittest.main()
