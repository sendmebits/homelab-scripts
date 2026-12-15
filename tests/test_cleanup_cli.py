"""Run only a rewritten Bash fixture; no live maintenance commands."""
import json
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1] / 'general/cleanup.sh'
OLD = 'sha256:' + 'a' * 64
NOW = '1768435200.500000000'  # 2026-01-15 00:00:00.500 UTC
CID = 'b' * 64
UPDATE_URL = 'https://raw.githubusercontent.com/sendmebits/homelab-scripts/refs/heads/main/general/cleanup.sh'
UPDATE_END = '# homelab-scripts cleanup.sh end v1\n'


class CleanupCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.calls = self.root / 'calls'
        self.calls.touch()
        self.script = self.root / 'cleanup.sh'
        self.config = self.root / 'docker-config'
        self.config.mkdir()
        self.socket = self.root / 'docker.sock'
        with socket.socket(socket.AF_UNIX) as stub:
            stub.bind(str(self.socket))  # A filesystem socket, with no listening daemon.
        self.responses = {}
        self.now = NOW
        self.apt_status = 0
        self.docker_present = True
        self.stall = False

    def run_cli(self, *args, uid=0):
        source = SOURCE.read_text()
        self.assertNotIn('rm -rf', source, 'do not execute the historic cleanup')
        for old, new in {
            '/usr/bin/apt-get': self.bin / 'apt-get', '/usr/bin/docker': self.bin / 'docker',
            '/usr/bin/date': self.bin / 'date', '/usr/bin/timeout': self.bin / 'timeout',
            '/usr/bin/curl': self.bin / 'curl',
            '/proc/self/fd': self.config,
            '/var/run/docker.sock': self.socket, '$EUID': uid,
        }.items():
            self.assertIn(old, source, 'verify hardwired path rewrites before running')
            source = source.replace(old, str(new))
        self.script.write_text(source)
        fixture = self.root / 'fixture.json'
        fixture.write_text(json.dumps(self.responses))
        mock = f'''#!{sys.executable}
import json, os, signal, sys, time
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
if name == 'timeout':
    tool = Path(args[2]).name
    expected = '30s' if tool == 'docker' else '5m'
    if args[:2] != ['--kill-after=5s', expected] or Path(args[2]).parent != Path(__file__).parent:
        sys.exit('unexpected timeout arguments: ' + repr(args))
    if {self.stall!r}:
        args[:2] = ['--kill-after=0.2s', '0.2s']
    os.execv('/usr/bin/timeout', ['/usr/bin/timeout', *args])
with open({str(self.calls)!r}, 'a') as f:
    f.write(json.dumps([name, args, {{k: os.environ[k] for k in os.environ if k.startswith(('DOCKER_', 'APT_CONFIG', 'HTTP_PROXY', 'HOME'))}}]) + '\\n')
if name == 'apt-get':
    sys.exit({self.apt_status!r})
if name == 'date':
    if args == ['+%s.%N']:
        print({self.now!r})
        sys.exit(0)
    os.execv('/usr/bin/date', ['/usr/bin/date', *args])
if name != 'docker':
    sys.exit('unexpected mock operation: ' + name)
if {self.stall!r}:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(10)
if args[:4] != ['--config', {str(self.config)!r}, '--host', {'unix://' + str(self.socket)!r}]:
    sys.exit('Docker not pinned to the fixture socket and config')
args = args[4:]
key = ' '.join(args[:2])
if key in ('image ls', 'container ls'):
    expected = ['--filter', 'dangling=true'] if key == 'image ls' else ['--all']
    if args[2:] != expected + ['--no-trunc', '--format', '{{{{.ID}}}}']:
        sys.exit('list must report full IDs with an explicit Go format')
if args[:2] == ['image', 'rm']:
    if args != ['image', 'rm', '--no-prune', args[-1]]:
        sys.exit('unsafe Docker removal arguments')
if args[:2] in (['image', 'inspect'], ['container', 'inspect']):
    fields = ('Id', 'Created', 'RepoTags', 'RepoDigests') if args[0] == 'image' else ('Id', 'Image')
    if len(args) != 5 or args[2] != '--format' or not all(field in args[3] for field in fields):
        sys.exit('unexpected Docker inspection arguments')
    key += ' ' + args[-1]
fixture = Path({str(fixture)!r})
responses = json.loads(fixture.read_text())
if key not in responses or not responses[key]:
    sys.exit('unexpected Docker operation: ' + repr(args))
status, output = responses[key].pop(0)
fixture.write_text(json.dumps(responses))
sys.stdout.write(output)
sys.exit(status)
'''
        for name in ('apt-get', 'docker', 'date', 'timeout', 'curl'):
            path = self.bin / name
            if name == 'docker' and not self.docker_present:
                path.unlink(missing_ok=True)
                continue
            path.write_text(mock)
            path.chmod(0o755)
        self.calls.write_text('')
        env = {'PATH': f'{self.bin}:/usr/bin:/bin', 'HOME': str(self.root),
               'APT_CONFIG': '/not-allowed', 'DOCKER_HOST': 'tcp://untrusted:2375',
               'DOCKER_CONTEXT': 'untrusted', 'DOCKER_CONFIG': '/not-allowed',
               'DOCKER_API_VERSION': '1.00', 'HTTP_PROXY': 'http://untrusted:1'}
        return subprocess.run(['/bin/bash', str(self.script), *args], capture_output=True,
                              text=True, env=env, timeout=15)

    def commands(self):
        return [json.loads(row) for row in self.calls.read_text().splitlines()]

    def removals(self):
        return [args[6:] for cmd, args, _ in self.commands()
                if cmd == 'docker' and args[4:6] == ['image', 'rm']]

    def reply(self, key, output='', status=0, repeat=1):
        self.responses.setdefault(key, []).extend([[status, output]] * repeat)

    def old_image(self, *, repeat=2):
        self.reply('image ls', OLD + '\n', repeat=repeat)
        self.reply('container ls', repeat=repeat)
        self.reply('image inspect ' + OLD, OLD + '|2025-12-01T00:00:00Z|[]|null\n', repeat=repeat)

    def test_no_arguments_runs_only_apt_autoclean_and_exact_docker_rm(self):
        self.old_image()
        self.reply('image rm')
        p = self.run_cli()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(OLD, p.stdout)
        self.assertEqual(self.removals(), [['--no-prune', OLD]])
        calls = self.commands()
        self.assertEqual([tuple(args[4:6]) for cmd, args, _ in calls if cmd == 'docker'],
                         [('image', 'ls'), ('container', 'ls'), ('image', 'inspect')] * 2 + [('image', 'rm')])
        apt = [args for cmd, args, _ in calls if cmd == 'apt-get']
        self.assertEqual(apt, [['-o', 'DPkg::Lock::Timeout=0', 'autoclean']])
        self.assertTrue(all(not env for cmd, _, env in calls if cmd in ('apt-get', 'docker')))
        self.assertEqual({cmd for cmd, _, _ in calls}, {'apt-get', 'date', 'docker'})

    def test_dry_run_reports_root_disk_usage(self):
        self.docker_present = False
        self.socket.unlink()
        p = self.run_cli('--dry-run')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('Root filesystem usage:', p.stdout)
        self.assertNotIn('apt-get', [cmd for cmd, _, _ in self.commands()])

    def test_invalid_args_never_probe(self):
        for args in [('--apply',), ('--dryrun',), ('',), ('--',),
                     ('--dry-run', '--help'), ('--help', '--dry-run'),
                     ('--update', '--dry-run'), ('--help', '--update')]:
            with self.subTest(args=args):
                self.assertEqual(self.run_cli(*args).returncode, 2)
                self.assertEqual(self.commands(), [])

    def test_help_never_probes(self):
        p = self.run_cli('--help', uid=1000)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('no arguments', p.stdout.lower())
        self.assertEqual(self.commands(), [])

    def test_nonroot_apply_never_probes(self):
        p = self.run_cli(uid=1000)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('root', p.stderr)
        self.assertEqual(self.commands(), [])

    def test_dry_run_lists_full_ids_but_does_not_mutate(self):
        self.old_image(repeat=1)
        p = self.run_cli('--dry-run', uid=1000)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(OLD, p.stdout)
        self.assertEqual(self.removals(), [])
        self.assertEqual({cmd for cmd, _, _ in self.commands()}, {'date', 'docker'})

    def test_creation_cutoff_is_strict_including_fractional_seconds(self):
        for created, eligible in [('2026-01-01T00:00:00.499999999Z', True),
                                  ('2026-01-01T00:00:00.500Z', False),
                                  ('2026-01-01T01:00:00.500000001+01:00', False),
                                  ('2026-01-16T00:00:00Z', False)]:
            with self.subTest(created=created):
                self.responses.clear()
                self.reply('image ls', OLD + '\n')
                self.reply('container ls')
                self.reply('image inspect ' + OLD, f'{OLD}|{created}|[]|[]\n')
                p = self.run_cli('--dry-run')
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(OLD in p.stdout, eligible)

    def test_stopped_container_protects_exact_image(self):
        self.old_image(repeat=1)
        self.responses['container ls'] = [[0, CID + '\n']]
        self.reply('container inspect ' + CID, f'{CID}|{OLD}\n')
        p = self.run_cli()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn(OLD, p.stdout)
        self.assertEqual(self.removals(), [])

    def test_tag_or_digest_each_protects_image(self):
        for refs in ['["local:test"]|[]', '[]|["local@' + OLD + '"]']:
            with self.subTest(refs=refs):
                self.responses.clear()
                self.old_image(repeat=1)
                self.responses['image inspect ' + OLD] = [[0, f'{OLD}|2025-12-01T00:00:00Z|{refs}\n']]
                p = self.run_cli()
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertNotIn(OLD, p.stdout)
                self.assertEqual(self.removals(), [])

    def test_recheck_skips_changed_candidates(self):
        for probe, row in [('image ls', ''), ('container ls', CID + '\n'),
                           ('image inspect ' + OLD, f'{OLD}|2025-12-01T00:00:00Z|["local:new"]|[]\n'),
                           ('image inspect ' + OLD, f'{OLD}|2025-12-01T00:00:00Z|[]|["local@{OLD}"]\n')]:
            with self.subTest(probe=probe):
                self.responses.clear()
                self.old_image()
                self.responses[probe][1] = [0, row]
                self.reply('container inspect ' + CID, f'{CID}|{OLD}\n')
                p = self.run_cli()
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn('Skipped after final recheck: ' + OLD, p.stdout)
                self.assertEqual(self.removals(), [])

    def test_docker_missing_malformed_or_failed_probes_fail_closed(self):
        cases = [('image ls', 0, 'sha256:abc\n', 0), ('image ls', 0, OLD, 0),
                 ('image ls', 0, OLD + '\n\n', 0), ('image ls', 0, '\n', 0),
                 ('image ls', 0, OLD[:10] + '\0' + OLD[10:] + '\n', 0),
                 ('image ls', 1, '', 0), ('container ls', 124, '', 1),
                 ('container ls', 0, 'truncated-id\n', 0), ('container ls', 0, CID + '\n', 0),
                 ('image inspect ' + OLD, 1, '', 0), ('image inspect ' + OLD, 0, '', 1),
                 ('image inspect ' + OLD, 0, f'{OLD}|2025-12-01T00:00:00Z||[]\n', 0),
                 ('image inspect ' + OLD, 0, f'{OLD}|2025-12-01T00:00:00Z|false|[]\n', 0),
                 ('image inspect ' + OLD, 0, f'{OLD}|2025-02-30T00:00:00Z|[]|[]\n', 0),
                 ('image inspect ' + OLD, 0, f'sha256:{CID}|2025-12-01T00:00:00Z|[]|[]\n', 0)]
        for key, code, output, index in cases:
            with self.subTest(key=key, code=code, output=output, index=index):
                self.responses.clear()
                self.old_image()
                self.reply('container inspect ' + CID, f'{CID}|sha256:short\n')
                self.responses[key][index] = [code, output]
                p = self.run_cli()
                self.assertNotEqual(p.returncode, 0, p.stdout)
                self.assertIn('Docker', p.stderr)
                self.assertEqual(self.removals(), [])
                self.assertNotIn('apt-get', {cmd for cmd, _, _ in self.commands()})

    def test_bad_clock_fails_without_removing_images(self):
        self.now = 'not a timestamp'
        self.old_image()
        p = self.run_cli()
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertEqual(self.removals(), [])

    def test_incomplete_initial_inventory_cannot_remove_other_candidates(self):
        other = 'sha256:' + CID
        self.old_image()
        self.responses['image ls'][0] = [0, f'{OLD}\n{other}\n']
        self.reply('image inspect ' + other, status=1)
        p = self.run_cli()
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertEqual(self.removals(), [])

    def test_stalled_docker_is_bounded(self):
        self.stall = True
        p = self.run_cli()
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn('Docker image ls failed or timed out', p.stderr)
        self.assertEqual(self.removals(), [])

    def test_missing_docker_socket_fails_before_mutating(self):
        self.socket.unlink()
        p = self.run_cli()
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn('Docker socket', p.stderr)
        self.assertEqual(self.commands(), [])

    def test_guest_without_docker_can_autoclean(self):
        self.docker_present = False
        self.socket.unlink()
        p = self.run_cli()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([cmd for cmd, _, _ in self.commands()], ['apt-get'])

    def test_mutator_failures_preserve_nonzero_status(self):
        self.old_image()
        self.reply('image rm', status=1)
        p = self.run_cli()
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn(OLD, p.stderr)
        self.responses.clear()
        self.reply('image ls')
        self.reply('container ls')
        self.apt_status = 1
        p = self.run_cli()
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn('APT autoclean', p.stderr)


class CleanupUpdate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Resolve the harness path before the test deliberately introduces links.
        self.root = Path(tmp.name).resolve()
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.install = self.root / 'install'
        self.parent = self.install / 'sbin'
        self.parent.mkdir(parents=True)
        for directory in (self.install, self.parent):
            directory.chmod(0o755)
        self.script = self.parent / 'cleanup.sh'
        self.calls = self.root / 'calls'
        self.calls.touch()
        self.stats = self.root / 'stats'
        self.stats.touch()
        self.body = f'#!/bin/bash\nprintf ran > "{self.root / "executed"}"\n{UPDATE_END}'.encode()
        self.serve_installed = False
        self.status = 0
        self.http = '200'
        self.fail_rename = False
        self.foreign_owner = None

    def run_update(self, *, args=('--update',), uid=0, entry=None, setup=None):
        source = SOURCE.read_text()
        tools = ('curl', 'stat', 'mv', 'apt-get', 'docker', 'df', 'date')
        for name in tools:
            path = f'/usr/bin/{name}'
            self.assertIn(path, source, 'verify pinned path rewrite before running')
            source = source.replace(path, str(self.bin / name))
        # Intentionally not a production knob. Real modes are retained inside
        # the sandbox; model root ownership and secure parents outside it.
        source = source.replace('$EUID', str(uid))
        self.script.write_text(source)
        self.script.chmod(0o751)
        if setup:
            setup()
        self.before = self.script.stat()
        self.original = self.script.read_bytes()
        root = str(self.root)
        mocks = f'''#!{sys.executable}
import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
if name == 'stat':
    path = Path(args[-1])
    with open({str(self.stats)!r}, 'a') as f:
        f.write(str(path) + '\\n')
    if str(path) == {self.foreign_owner!r}:
        print('1000 ' + format(path.stat().st_mode & 0o7777, 'o'), end='')
    elif Path({root!r}) in path.parents or path == Path({root!r}):
        print('0 ' + format(path.stat().st_mode & 0o7777, 'o'), end='')
    elif path in Path({root!r}).parents:
        print('0 755', end='')
    else:
        sys.exit('unexpected stat target: ' + str(path))
    sys.exit(0)
with open({str(self.calls)!r}, 'a') as f:
    f.write(json.dumps([name, args, dict(os.environ)]) + '\\n')
if name == 'curl':
    path = Path(args[args.index('--output') + 1])
    if path.parent != Path({str(self.parent)!r}) or not path.is_file() or path.is_symlink() or path.stat().st_mode & 0o777 != 0o600:
        sys.exit('download must use a private temporary sibling')
    path.write_bytes({self.original if self.serve_installed else self.body!r})
    print({self.http!r}, end='')
    sys.exit({self.status!r})
if name == 'mv':
    target = Path(args[-1])
    if target.read_bytes() != {self.original!r} or target.stat().st_ino != {self.before.st_ino!r}:
        sys.exit('installed script was changed before rename')
    if {self.fail_rename!r}:
        sys.exit(1)
    os.execv('/usr/bin/mv', ['/usr/bin/mv', *args])
sys.exit('unexpected operation: ' + name)
'''
        for name in tools:
            path = self.bin / name
            path.write_text(mocks)
            path.chmod(0o755)
        env = {'PATH': str(self.bin), 'HOME': root, 'CURL_HOME': root,
               'CURL_CA_BUNDLE': '/not-allowed', 'SSL_CERT_FILE': '/not-allowed',
               'https_proxy': 'http://untrusted:1', 'HTTPS_PROXY': 'http://untrusted:1',
               'DOCKER_HOST': 'tcp://untrusted:2375', 'APT_CONFIG': '/not-allowed'}
        return subprocess.run(['/bin/bash', str(entry or self.script), *args], env=env,
                              cwd=self.parent, capture_output=True, text=True, timeout=15)

    def update_calls(self):
        return [json.loads(row) for row in self.calls.read_text().splitlines()]

    def assert_no_staged_file(self):
        self.assertEqual(sorted(p.name for p in self.parent.iterdir()), ['cleanup.sh'])

    def test_valid_update_atomically_replaces_only_the_script_without_running_it(self):
        p = self.run_update(entry='./cleanup.sh')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.script.read_bytes(), self.body)
        after = self.script.stat()
        self.assertNotEqual(after.st_ino, self.before.st_ino)
        self.assertEqual(stat.S_IMODE(after.st_mode), 0o751)
        self.assertEqual((after.st_uid, after.st_gid), (self.before.st_uid, self.before.st_gid))
        self.assertFalse((self.root / 'executed').exists())
        self.assert_no_staged_file()
        calls = self.update_calls()
        self.assertEqual([name for name, _, _ in calls], ['curl', 'mv'])
        _, options, env = calls[0]
        self.assertEqual(options[0], '--disable')
        self.assertEqual(options[-1], UPDATE_URL)
        for flag, value in [('--proto', '=https'), ('--noproxy', '*'),
                            ('--connect-timeout', '10'), ('--max-time', '30'),
                            ('--max-filesize', '1048576')]:
            self.assertEqual(options[options.index(flag) + 1], value)
        self.assertNotIn('--location', options)
        self.assertEqual(set(env), {'PATH', 'LC_ALL'})
        self.assertIn('-fT', calls[1][1])

    def assert_original_unchanged(self):
        after = self.script.stat()
        self.assertEqual(after.st_ino, self.before.st_ino)
        self.assertEqual(after.st_mtime_ns, self.before.st_mtime_ns)
        self.assertEqual(stat.S_IMODE(after.st_mode), stat.S_IMODE(self.before.st_mode))
        self.assertEqual(self.script.read_bytes(), self.original)
        self.assertFalse((self.root / 'executed').exists())

    def test_identical_payload_does_not_replace_installed_inode(self):
        self.serve_installed = True
        p = self.run_update()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('already up to date', p.stdout)
        self.assert_original_unchanged()
        self.assert_no_staged_file()
        self.assertEqual([name for name, _, _ in self.update_calls()], ['curl'])

    def test_legacy_truncated_binary_non_bash_and_bad_syntax_are_rejected(self):
        valid = self.body
        for label, content in [
            ('legacy/no publish', b'#!/bin/bash\nprintf legacy\\n\n'),
            ('truncated', valid[:-4]),
            ('missing final newline', valid[:-1]),
            ('HTML', b'<html>Not Found</html>\n'),
            ('wrong shebang', valid.replace(b'#!/bin/bash', b'#!/bin/sh')),
            ('NUL', valid.replace(b'printf', b'pr\0intf')),
            ('invalid syntax', b'#!/bin/bash\nif true; then\n' + UPDATE_END.encode()),
        ]:
            with self.subTest(label=label):
                self.calls.write_text('')
                self.body = content
                p = self.run_update()
                self.assertNotEqual(p.returncode, 0, p.stdout)
                self.assertIn('format' if label != 'invalid syntax' else 'syntax', p.stderr)
                self.assert_original_unchanged()
                self.assert_no_staged_file()
                self.assertEqual([name for name, _, _ in self.update_calls()], ['curl'])

    def test_failed_download_and_unexpected_http_status_preserve_target(self):
        for status, http, error in [(28, '000', 'download failed'),
                                    (22, '404', 'download failed'),
                                    (0, '206', 'HTTP status (206)'),
                                    (0, '302', 'HTTP status (302)')]:
            with self.subTest(status=status, http=http):
                self.calls.write_text('')
                self.status, self.http = status, http
                p = self.run_update()
                self.assertNotEqual(p.returncode, 0, p.stdout)
                self.assertIn(error, p.stderr)
                self.assert_original_unchanged()
                self.assert_no_staged_file()
                self.assertEqual([name for name, _, _ in self.update_calls()], ['curl'])

    def test_failed_rename_preserves_target_and_removes_stage(self):
        self.fail_rename = True
        p = self.run_update()
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn('Cannot replace installed script', p.stderr)
        self.assert_original_unchanged()
        self.assert_no_staged_file()
        self.assertEqual([name for name, _, _ in self.update_calls()], ['curl', 'mv'])

    def test_nonroot_and_combined_update_options_do_not_probe(self):
        for args, uid, status in [(('--update',), 1000, 1),
                                  (('--update', '--help'), 0, 2),
                                  (('--dry-run', '--update'), 0, 2)]:
            with self.subTest(args=args, uid=uid):
                p = self.run_update(args=args, uid=uid)
                self.assertEqual(p.returncode, status, p.stderr)
                self.assertEqual(self.stats.read_text(), '')
                self.assertEqual(self.update_calls(), [])
                self.assert_original_unchanged()
                self.assert_no_staged_file()

    def assert_unsafe_update(self, p, diagnostic):
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn(diagnostic, p.stderr)
        self.assert_original_unchanged()
        self.assert_no_staged_file()
        self.assertEqual(self.update_calls(), [])

    def test_writable_or_non_root_ancestor_is_refused(self):
        for directory, mode in [(self.parent, 0o775), (self.install, 0o757)]:
            with self.subTest(directory=directory):
                original_mode = stat.S_IMODE(directory.stat().st_mode)
                try:
                    directory.chmod(mode)
                    self.assert_unsafe_update(self.run_update(), f'Unsafe update directory: {directory}')
                finally:
                    directory.chmod(original_mode)
        self.foreign_owner = str(self.install)
        self.assert_unsafe_update(self.run_update(), f'Unsafe update directory: {self.install}')

    def test_symlinked_directory_and_parent_traversal_are_refused(self):
        alias = self.root / 'alias'
        alias.symlink_to(self.parent, target_is_directory=True)
        self.assert_unsafe_update(self.run_update(entry=alias / self.script.name),
                                  f'Unsafe update directory: {alias}')
        self.assert_unsafe_update(self.run_update(entry='../sbin/cleanup.sh'), 'parent traversal')

    def test_writable_non_root_or_symlinked_target_is_refused(self):
        for mode in (0o771, 0o4751):
            with self.subTest(mode=mode):
                self.assert_unsafe_update(self.run_update(setup=lambda: self.script.chmod(mode)),
                                          'Unsafe update target')
        self.foreign_owner = str(self.script)
        self.assert_unsafe_update(self.run_update(), 'Unsafe update target')
        self.foreign_owner = None
        moved = self.root / 'real-cleanup.sh'

        def link_target():
            self.script.rename(moved)
            self.script.symlink_to(moved)

        self.assert_unsafe_update(self.run_update(setup=link_target), 'Unsafe update target')
        self.assertTrue(self.script.is_symlink())
