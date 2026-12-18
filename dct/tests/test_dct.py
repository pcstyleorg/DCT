"""DCT enhancement tests that run without Proxmox VE.

Usage: python3 dct/tests/test_dct.py [--dist DIR --key PUBLIC_KEY]
With --dist, the built enhanced package is checked against release.py as installed.
"""
import argparse
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import release  # noqa: E402
sys.path.insert(0, str(ROOT / 'dct/repo'))
import upstream  # noqa: E402

loader = importlib.machinery.SourceFileLoader('dct_distribution', str(ROOT / 'dct/companions/dct-distribution/lib/dct_distribution.py'))
spec = importlib.util.spec_from_loader('dct_distribution', loader)
dist = importlib.util.module_from_spec(spec)
loader.exec_module(dist)
guard_spec = importlib.util.spec_from_file_location('apt_guard', ROOT / 'scripts/apt-guard.py')
guard = importlib.util.module_from_spec(guard_spec)
guard_spec.loader.exec_module(guard)
microvm_loader = importlib.machinery.SourceFileLoader('dct_microvm', str(ROOT / 'dct/companions/dct-microvm/dct-microvm'))
microvm = importlib.util.module_from_spec(importlib.util.spec_from_loader('dct_microvm', microvm_loader))
microvm_loader.exec_module(microvm)
ARGS = None


def keypair(folder, bits=3072):
    private, public = Path(folder) / 'private.pem', Path(folder) / 'public.pem'
    subprocess.run(['openssl', 'genpkey', '-algorithm', 'RSA', '-pkeyopt', f'rsa_keygen_bits:{bits}', '-out', str(private)], check=True, capture_output=True)
    subprocess.run(['openssl', 'pkey', '-in', str(private), '-pubout', '-out', str(public)], check=True, capture_output=True)
    return private, public


class Versions(unittest.TestCase):
    def test_distribution_from_version(self):
        self.assertEqual(dist.distribution_of('0.20.3'), 'original')
        self.assertEqual(dist.distribution_of('0.20.3+dct1'), 'enhanced')
        self.assertEqual(dist.distribution_of('0.20.4+dct1~exp12'), 'experimental')
        self.assertEqual(dist.upstream_of('0.20.4+dct2'), '0.20.4')

    def test_debian_ordering(self):
        # original < experimental candidate < enhanced release < next upstream
        ordered = ['0.20.3', '0.20.3+dct1~exp4', '0.20.3+dct1', '0.20.3+dct2', '0.20.4', '0.20.4+dct1']
        for low, high in zip(ordered, ordered[1:]):
            self.assertEqual(subprocess.run(['dpkg', '--compare-versions', low, 'lt', high]).returncode, 0, (low, high))


class Channels(unittest.TestCase):
    def test_sources_use_deb822_and_signed_by(self):
        with mock.patch.object(dist, 'defaults', return_value={'repository': 'https://example.test/DCT/apt', 'origin_host': 'example.test'}):
            text = dist.sources_text('original')
            self.assertIn('Suites: original\n', text)
            self.assertIn('Signed-By: /usr/share/keyrings/dct-archive-keyring.gpg', text)
            self.assertIn('Suites: enhanced experimental', dist.sources_text('experimental'))
            self.assertNotIn('Pin-Priority: 1', dist.preferences_text('enhanced').replace('Pin-Priority: 900', ''))
            with self.assertRaises(ValueError):
                dist.sources_text('nightly; rm -rf /')

    def test_hook_protocol(self):
        lines = ['VERSION 2', 'APT::Architecture=amd64', '', 'proxmox-betterdockers 0.20.3+dct1 > 0.20.3 /var/cache/apt/archives/p_0.20.3_all.deb',
                 'vim 1 < 2 /var/cache/apt/archives/vim.deb', 'old 1 > - **REMOVE**']
        self.assertEqual(dist.planned_archives(lines)[0], ('proxmox-betterdockers', '0.20.3', '/var/cache/apt/archives/p_0.20.3_all.deb'))
        self.assertEqual(len(dist.planned_archives(lines)), 2)

    def test_enhanced_packages_need_no_staging(self):
        lines = ['VERSION 2', '', 'proxmox-betterdockers - < 0.20.3+dct1 /x.deb']
        with mock.patch.object(dist, 'verify_upstream') as verify, mock.patch.object(dist, 'cleanup_authorization'):
            dist.stage_authorization(lines)
            verify.assert_not_called()

    def test_microvm_workloads_block_original(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder) / ('a' * 32)
            project.mkdir()
            (project / 'compose.source.yaml').write_text('services:\n  app:\n    image: nginx\n    runtime: kata\n')
            (Path(folder) / ('b' * 32)).mkdir()
            with mock.patch.object(dist, 'PROJECTS', Path(folder)):
                self.assertEqual(dist.microvm_workloads(), ['a' * 32])

    def test_microvm_remove_sees_every_kata_workload(self):
        # Docker also accepts the shim name, which resolves to the containerd-shim-kata-v2 that remove deletes.
        cases = {'kata-yaml': ('compose.source.yaml', 'services:\n  app:\n    runtime: kata\n'),
                 'kata-json': ('compose.runtime.json', '{"services": {"app": {"runtime": "kata"}}}'),
                 'shim-yaml': ('compose.source.yaml', 'services:\n  app:\n    runtime: io.containerd.kata.v2\n'),
                 'shim-json': ('compose.runtime.json', '{"services": {"app": {"runtime": "io.containerd.kata.v2"}}}'),
                 'runc': ('compose.runtime.json', '{"services": {"app": {"runtime": "runc"}}}'),
                 'katana': ('compose.source.yaml', 'services:\n  app:\n    image: katana\n')}
        with tempfile.TemporaryDirectory() as folder:
            for name, (file, text) in cases.items():
                (Path(folder) / name).mkdir()
                (Path(folder) / name / file).write_text(text)
            sandbox = {name: Path(folder) / 'absent' / name for name in ('DAEMON', 'SHIM', 'KATA', 'STATE')}
            with mock.patch.object(dist, 'PROJECTS', Path(folder)), mock.patch.multiple(microvm, PROJECTS=Path(folder), **sandbox):
                expected = ['kata-json', 'kata-yaml', 'shim-json', 'shim-yaml']
                self.assertEqual(dist.microvm_workloads(), expected)
                self.assertEqual(microvm.workloads(), expected)
                with self.assertRaises(SystemExit):
                    microvm.remove()

    def test_switch_overrides_downgrade_protection_only_when_needed(self):
        def plan(current, target, offered):
            with tempfile.TemporaryDirectory() as folder, \
                    mock.patch.multiple(dist, installed_version=mock.Mock(return_value=current), pve_version=mock.Mock(return_value=None),
                                        channel_candidate=mock.Mock(return_value=(offered, None)), cluster_nodes=mock.Mock(return_value=[]),
                                        microvm_workloads=mock.Mock(return_value=[]), KEYRING=Path(__file__), UPSTREAM_LOCK=Path(folder) / 'lock'):
                return dist.plan(target)
        # A higher DCT revision of the same upstream release is an ordinary upgrade for APT and release.py.
        result = plan('0.20.3', 'enhanced', '0.20.3+dct1')
        self.assertEqual(result['transition'], 'upgrade')
        self.assertNotIn('downgrade', ' '.join(result['notes']))
        # Going back to a lower or equal revision needs the reviewed override.
        self.assertEqual(plan('0.20.3+dct1', 'original', '0.20.3')['transition'], 'same-upstream')
        self.assertEqual(plan('0.20.3+dct1~exp2', 'enhanced', '0.20.3+dct1')['transition'], 'same-upstream')

    def test_failed_switch_restores_a_missing_channel(self):
        # A node without dct.sources (removed by hand) must not keep the target channel when APT fails.
        proposal = {'scope': '', 'notes': [], 'blockers': [], 'plan_id': 'x', 'actions': [], 'current': '0.20.3+dct1',
                    'version': '0.20.3', 'transition': 'same-upstream'}
        failing = mock.Mock(return_value=subprocess.CompletedProcess([], 100, stdout='E: failed'))
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            paths = dict(SOURCES=folder / 'dct.sources', PREFERENCES=folder / 'preferences', STATE_FILE=folder / 'distribution.json',
                         LOCK=folder / 'lock', LOG=folder / 'log')
            with mock.patch.multiple(dist, plan=mock.Mock(return_value=proposal), guest_inventory=mock.Mock(return_value=None),
                                     defaults=mock.Mock(return_value={'repository': 'https://example.test/apt', 'origin_host': 'example.test'}),
                                     **paths), mock.patch.object(dist.subprocess, 'run', failing):
                with self.assertRaises(ValueError):
                    dist.switch('original', assume_yes=True, out=lambda line: None)
                self.assertFalse(paths['SOURCES'].exists())
                self.assertIsNone(dist.current_channel())

    def test_requirements_parsed_without_execution(self):
        self.assertTrue(dist.supports(dist.requirements_from(ROOT), 'pve-manager/9.3.1/abc'))
        self.assertFalse(dist.supports({(9, 3): (9, 3, 1)}, 'pve-manager/9.4.0/abc'))


class MultiKeyTrust(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        folder = Path(self.temp.name)
        (folder / 'up').mkdir(); (folder / 'dct').mkdir()
        self.up_private, self.up_public = keypair(folder / 'up', 2048)
        self.dct_private, self.dct_public = keypair(folder / 'dct', 2048)
        self.extra = [(self.dct_public, release.fingerprint(self.dct_public))]
        self.manifest, self.signature = folder / 'RELEASE.json', folder / 'RELEASE.sig'

    def write(self, metadata, key):
        self.manifest.write_text(json.dumps(metadata))
        subprocess.run(['openssl', 'dgst', '-sha256', '-sign', str(key), '-out', str(self.signature), str(self.manifest)], check=True)

    def read(self):
        return release.read_manifest(self.manifest, self.signature, self.up_public, release.fingerprint(self.up_public), extra=self.extra)

    def downstream(self, revision=1):
        return {'format': 1, 'version': '0.20.3', 'source': {'a': 'a' * 64}, 'artifacts': {'dct-source.tar.gz': 'b' * 64},
                'downstream': {'name': 'dct', 'revision': revision}}

    def test_extra_key_accepts_downstream_metadata(self):
        self.write(self.downstream(), self.dct_private)
        self.assertEqual(release.downstream_revision(self.read()), 1)

    def test_upstream_key_cannot_carry_downstream_field(self):
        self.write(self.downstream(), self.up_private)
        with self.assertRaisesRegex(ValueError, 'Unsupported'):
            self.read()

    def test_extra_key_requires_downstream_identity(self):
        metadata = self.downstream(); del metadata['downstream']
        self.write(metadata, self.dct_private)
        with self.assertRaisesRegex(ValueError, 'Unsupported'):
            self.read()

    def test_unknown_key_rejected(self):
        self.write(self.downstream(), self.dct_private)
        with self.assertRaises(subprocess.CalledProcessError):
            release.read_manifest(self.manifest, self.signature, self.up_public, release.fingerprint(self.up_public), extra=[])

    def test_revision_ordering(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / 'state.json'
            state.write_text(json.dumps({'version': '0.20.3', 'revision': 2, 'manifest_sha256': 'x'}))
            with mock.patch.object(release, 'protected'):
                release.check_version(self.downstream(3), state=state, manifest_digest='y')
                with self.assertRaisesRegex(ValueError, 'Downgrade'):
                    release.check_version(self.downstream(1), state=state, manifest_digest='y')
                upstream = {'format': 1, 'version': '0.20.3'}
                with self.assertRaisesRegex(ValueError, 'Downgrade'):
                    release.check_version(upstream, state=state, manifest_digest='y')
                release.check_version(upstream, True, state=state, manifest_digest='y')
                release.check_version({'version': '0.20.4'}, state=state, manifest_digest='y')


class UpstreamMirror(unittest.TestCase):
    """upstream.fetch mirrors a release for the Original channel only when the signature covers every package file."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source, self.target = Path(self.temp.name) / 'source', Path(self.temp.name) / 'target'
        self.source.mkdir()
        self.private, self.public = keypair(self.source, 2048)
        self.files = ['install.sh', 'betterdockers-0.20.3.tar.gz', 'proxmox-betterdockers_0.20.3_all.deb']
        for name in self.files:
            (self.source / name).write_text('content of ' + name)
        (self.source / 'release-key.pem').write_bytes(self.public.read_bytes())
        sums = ''.join(f'{release.digest(self.source / name)}  {name}\n' for name in self.files)
        (self.source / 'SHA256SUMS').write_text(sums)

    def fetch(self, signed):
        metadata = {'format': 1, 'version': '0.20.3', 'source': {}, 'artifacts': {n: release.digest(self.source / n) for n in signed}}
        (self.source / 'RELEASE.json').write_text(json.dumps(metadata))
        subprocess.run(['openssl', 'dgst', '-sha256', '-sign', str(self.private), '-out', str(self.source / 'RELEASE.sig'),
                        str(self.source / 'RELEASE.json')], check=True)
        names = [*self.files, 'RELEASE.json', 'RELEASE.sig', 'SHA256SUMS', 'release-key.pem']
        listing = [{'tag': 'v0.20.3', 'version': '0.20.3', 'prerelease': False, 'published': 'x', 'url': 'x', 'notes': '',
                    'assets': {name: 'https://example.test/' + name for name in names}}]
        real_run = subprocess.run

        def run(args, **kwargs):
            if args[0] == 'curl':  # serve the asset from the local folder
                shutil.copyfile(self.source / args[-1].rsplit('/', 1)[1], args[args.index('-o') + 1])
                return subprocess.CompletedProcess(args, 0)
            return real_run(args, **kwargs)
        with mock.patch.object(upstream, 'releases', return_value=listing), mock.patch.object(upstream, 'KEY', self.public), \
                mock.patch.object(upstream, 'PIN', release.fingerprint(self.public)), mock.patch.object(upstream.subprocess, 'run', run):
            upstream.fetch('v0.20.3', self.target)

    def test_fully_signed_release_is_mirrored(self):
        self.fetch(self.files)
        self.assertTrue((self.target / 'release.json').exists())

    def test_unsigned_installer_is_refused(self):
        with self.assertRaisesRegex(SystemExit, 'installer, source archive and DEB'):
            self.fetch(self.files[1:])
        self.assertFalse((self.target / 'release.json').exists())


class TransactionGuard(unittest.TestCase):
    def test_incoming_release_supports_target(self):
        self.assertTrue(guard.supported_by({(9, 4): (9, 4, 0)}, '9.4.1'))
        self.assertFalse(guard.supported_by({(9, 3): (9, 3, 1)}, '9.4.1'))
        lines = ['VERSION 2', '', 'pve-manager 9.3.1 < 9.4.1 /a.deb', 'proxmox-betterdockers 0.20.3 < 0.21.0 /b.deb']
        self.assertEqual(guard.planned(lines, 'proxmox-betterdockers'), ('0.21.0', '/b.deb'))


class PanelApi(unittest.TestCase):
    """PVE::RESTHandler refuses a fixed child next to a regex ({id}) child of one handler."""

    def test_docker_handler_has_no_fixed_children(self):
        import re
        files = [ROOT / 'backend/PVE/API2/BetterDocker.pm', *(ROOT / 'backend/PVE/API2/BetterDocker').glob('*.pm'),
                 *(ROOT / 'backend/PVE/BetterDocker').glob('*.pm')]
        fixed = []
        for path in files:
            for value in re.findall(r"path\s*=>\s*'([^']*)'", path.read_text()):
                if value and not value.startswith('{'):
                    fixed.append(f'{path.name}: {value}')
        # Only the DCT registration, which targets the node handler, may use a fixed path.
        self.assertEqual(fixed, ['BetterDocker.pm: dct'])
        self.assertIn("register_method('PVE::API2::Nodes::Nodeinfo', { subclass => 'PVE::API2::DCTDistribution', path => 'dct' })",
                      (ROOT / 'backend/PVE/API2/BetterDocker.pm').read_text())


class BuiltPackage(unittest.TestCase):
    """Checks on the exact package bytes produced by dct/packaging/build.py."""

    def setUp(self):
        if not ARGS or not ARGS.dist:
            self.skipTest('no --dist')
        self.dist = Path(ARGS.dist)
        self.deb = next(self.dist.glob('proxmox-betterdockers_*+dct*_all.deb'))

    def test_payload_verifies_with_release_py(self):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(['dpkg-deb', '-x', str(self.deb), folder], check=True)
            root = Path(folder) / 'opt/betterdocker'
            key, upstream = Path(ARGS.key), ROOT / 'dct/keys/upstream-release-key.pem'
            # As installed: release-key.pem is upstream's, the DCT key is in trusted-keys.d.
            metadata = release.read_manifest(root / '.release.json', root / '.release.sig', upstream,
                                             release.fingerprint(upstream), extra=[(key, release.fingerprint(key))])
            self.assertIn('downstream', metadata)
            release.verify_tree(root, metadata, tuple(n for n in release.SOURCE_PATHS if (root / n).exists()))

    def test_control(self):
        fields = subprocess.run(['dpkg-deb', '-f', str(self.deb), 'Version', 'Pre-Depends', 'Depends'], capture_output=True, text=True, check=True).stdout
        self.assertIn('+dct', fields)
        self.assertIn('Pre-Depends: dct-distribution', fields)
        self.assertNotIn('pve-manager (<<', fields)

    def test_panel_and_api_in_payload(self):
        listing = subprocess.run(['dpkg-deb', '-c', str(self.deb)], capture_output=True, text=True, check=True).stdout
        self.assertIn('frontend/dct-distribution.js', listing)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--dist'); parser.add_argument('--key')
    ARGS, rest = parser.parse_known_args()
    unittest.main(argv=[sys.argv[0], *rest])
