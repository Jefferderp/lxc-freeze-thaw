#!/usr/bin/env python3
"""Verify a temporary release candidate before atomically publishing its archive."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parent
FILES = ['lxc-freeze-thaw.py', 'heater_gpu.py', 'homeassistant-heater-on.sh',
         'homeassistant-heater-off.sh', 'homeassistant-heater-control.sh',
         'homeassistant-heater.example.json', 'install.sh', 'README.md',
         'test_controller.py', 'test_gpu.py', 'test_integration.py',
         'test_review_regressions.py', 'build_release.py']


def verify(directory, scratch):
    env = dict(os.environ, TMPDIR=str(scratch), PYTHONDONTWRITEBYTECODE='1')
    commands = [[sys.executable, '-m', 'unittest', 'discover', '-v'],
                ['shellcheck', 'homeassistant-heater-on.sh', 'homeassistant-heater-off.sh',
                 'homeassistant-heater-control.sh', 'install.sh']]
    checks = []
    for cmd in commands:
        result = subprocess.run(cmd, cwd=directory, env=env, capture_output=True, text=True, timeout=120)
        checks.append({'command':cmd, 'exit_code':result.returncode,
                       'output':result.stdout + result.stderr})
        if result.returncode:
            raise RuntimeError(json.dumps(checks, indent=2))
    import re
    count = re.search(r'Ran (\d+) tests? in ', checks[0]['output'])
    if not count:
        raise RuntimeError('Missing unittest completion/count')
    return {'tests':int(count[1]), 'checks':checks, 'hardware_tested':False,
            'installed_on_sammy':False}


def main():
    # Same filesystem as the publication target, so os.replace is atomic.
    with tempfile.TemporaryDirectory(prefix='release-check-', dir=ROOT) as work:
        work = Path(work)
        scratch = work / 'tmp'
        scratch.mkdir()
        result = verify(ROOT, scratch)
        stage = work / 'stage'
        stage.mkdir()
        files = FILES + ['verification.json']
        for name in FILES:
            shutil.copyfile(ROOT / name, stage / name)
        (stage / 'verification.json').write_text(json.dumps(result, indent=2) + '\n')
        for name in files:
            (stage / name).chmod(0o700 if name.endswith('.sh') or name in
                                ('lxc-freeze-thaw.py', 'build_release.py') else 0o600)
        hashes = ''.join(hashlib.sha256((stage / name).read_bytes()).hexdigest() + '  ' + name + '\n'
                         for name in files)
        (stage / 'SHA256SUMS').write_text(hashes)
        archive = ROOT / 'heater-tagged-rewrite.tar.gz'
        candidate = work / 'candidate.tar.gz'
        members = ['heater-tagged-rewrite/' + name for name in files + ['SHA256SUMS']]
        with tarfile.open(candidate, 'w:gz') as tar:
            for name, member in zip(files + ['SHA256SUMS'], members):
                tar.add(stage / name, arcname=member, recursive=False)
        with tarfile.open(candidate) as tar:
            if tar.getnames() != members or any(not member.isfile() for member in tar.getmembers()):
                raise RuntimeError('Candidate archive member/count mismatch')
            tar.extractall(work, filter='data')
        extracted = work / 'heater-tagged-rewrite'
        if (extracted / 'SHA256SUMS').read_text() != hashes:
            raise RuntimeError('Extracted hash manifest mismatch')
        for line in hashes.splitlines():
            digest, name = line.split('  ', 1)
            if hashlib.sha256((extracted / name).read_bytes()).hexdigest() != digest:
                raise RuntimeError('Extracted hash mismatch: ' + name)
        repeated = verify(extracted, scratch)
        if repeated['tests'] != result['tests']:
            raise RuntimeError('Extracted unittest count mismatch')
        digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
        # Validation failures above leave all published artifacts unchanged.
        # Sidecar publication precedes the archive, which is replaced last.
        os.replace(stage / 'verification.json', ROOT / 'verification.json')
        os.replace(stage / 'SHA256SUMS', ROOT / 'SHA256SUMS')
        os.replace(candidate, archive)
        print(json.dumps({'archive':str(archive), 'sha256':digest,
                          'test_count':result['tests'], 'extracted_release_tests':repeated['tests'],
                          'shellcheck':'passed', 'hardware_tested':False,
                          'installed_on_sammy':False}, indent=2))


if __name__ == '__main__':
    main()
