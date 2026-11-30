"""Public CLI contract: no local automation or JSON configuration dependency."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).parent


class StandaloneTests(unittest.TestCase):
    def test_direct_copy_ignores_local_defaults_and_accepts_cli_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ('lxc-freeze-thaw.py', 'heater_gpu.py'):
                shutil.copy2(HERE / name, root / name)
            pve = root / 'pve'
            (pve / 'lxc').mkdir(parents=True)
            (pve / 'qemu-server').mkdir()
            (pve / 'lxc/125.conf').write_text('tags: chosen\n')
            (root / 'homeassistant-heater-defaults.json').write_text('{invalid legacy config')
            command = [sys.executable, str(root / 'lxc-freeze-thaw.py'), 'freeze',
                       '--tag', 'chosen', '--node', 'testnode', '--pve-root', str(pve),
                       '--dry-run', '--memory-clock', '500', '--graphics-clock', '300',
                       '--command-timeout', '5', '--lock-timeout', '1',
                       '--vm-gpu-executable', '200=/custom/nvidia-smi']
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data['mode'], 'cpu-only')
            self.assertEqual([g['id'] for g in data['targets']], [125])
            self.assertEqual(data['targets'][0]['gpus'], [])
            self.assertFalse((root / 'homeassistant-heater-isrunning').exists())
            self.assertFalse((root / 'homeassistant-heater-state.json').exists())

    def test_local_wrapper_switches_are_not_public_api(self):
        for flag in ('--heater', '--config'):
            result = subprocess.run([sys.executable, str(HERE / 'lxc-freeze-thaw.py'),
                                     'freeze', flag, 'unused'] if flag == '--config' else
                                    [sys.executable, str(HERE / 'lxc-freeze-thaw.py'), 'freeze', flag],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('unrecognized arguments', result.stderr)

    def test_distribution_excludes_local_automation(self):
        import build_release
        self.assertFalse(any('homeassistant' in name or name == 'install.sh'
                             or name.endswith('.json') for name in build_release.FILES))
        readme = (HERE / 'README.md').read_text().lower()
        self.assertNotIn('homeassistant', readme)
        self.assertNotIn('home assistant', readme)
        self.assertNotIn('install.sh', readme)

    def test_invalid_settings_fail_before_discovery(self):
        cases = [(['--timeout', 'nan'], 'finite and positive'),
                 (['--command-timeout', '0'], 'finite and positive'),
                 (['--lock-timeout', '-1'], 'finite and positive'),
                 (['--memory-clock', '0'], 'positive integer'),
                 (['--graphics-clock', '-1'], 'positive integer'),
                 (['--vm-gpu-executable', 'oops'], 'VMID=PATH'),
                 (['--vm-gpu-executable', 'x=/bin/tool'], 'numeric VMID'),
                 (['--vm-gpu-executable', '200='], 'executable paths'),
                 (['--vm-gpu-executable', '200=/a', '--vm-gpu-executable', '200=/b'], 'unique'),
                 (['--pve-root', 'relative'], 'absolute path'),
                 (['--node', 'bad/node'], 'Invalid node'),
                 (['125', '--tag', 'heater'], 'Explicit IDs'),
                 (['125', '-g', '0', '--no-gpu'], 'cannot combine')]
        for flags, diagnostic in cases:
            with self.subTest(flags=flags):
                result = subprocess.run([sys.executable, str(HERE / 'lxc-freeze-thaw.py'),
                                         'freeze', *flags], capture_output=True, text=True)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(diagnostic, result.stderr)


if __name__ == '__main__':
    unittest.main()
