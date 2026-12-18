#!/usr/bin/python3
"""DCT distribution management: channel selection, status and distribution switching.

Every operation here is a fixed, auditable sequence. Nothing accepts shell text:
targets and channels are validated against fixed lists before use.
"""
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

PACKAGE = 'proxmox-betterdockers'
SHARE = Path('/usr/share/dct')
CONFIG = Path('/etc/dct')
STATE_FILE = CONFIG / 'distribution.json'
SOURCES = Path('/etc/apt/sources.list.d/dct.sources')
PREFERENCES = Path('/etc/apt/preferences.d/dct')
KEYRING = Path('/usr/share/keyrings/dct-archive-keyring.gpg')
LOG = Path('/var/log/dct/distribution.log')
LOCK = Path('/run/lock/dct-distribution.lock')
UPSTREAM_LOCK = Path('/run/lock/betterdocker-install.lock')
TRUST = Path('/etc/betterdocker')
EXTRA_TRUST = TRUST / 'trusted-keys.d'
AUTHORIZATION = Path('/var/lib/betterdocker/installer/deb-authorization')
INSTALL_ROOT = Path('/opt/betterdocker')
PROJECTS = Path('/var/lib/betterdocker/projects')
CHANNELS = ('enhanced', 'original', 'experimental')
TARGETS = ('enhanced', 'original')
DOWNSTREAM = re.compile(r'^(\d+\.\d+\.\d+)\+dct(\d+)(?:~exp(\d+))?$')
UPSTREAM_VERSION = re.compile(r'^(\d+)\.(\d+)\.(\d+)$')
MICROVM_RUNTIMES = re.compile(r'^\s*runtime:\s*["\']?(kata[\w.-]*|io\.containerd\.kata[\w.-]*)["\']?\s*$', re.M)


def defaults():
    """Build-time defaults shipped with the package."""
    return json.loads((SHARE / 'defaults.json').read_text())


def log(event, **fields):
    try:
        LOG.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        with LOG.open('a') as handle:
            handle.write(json.dumps(dict(time=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
                                         event=event, user=os.environ.get('DCT_REQUEST_USER', 'root'), **fields)) + '\n')
    except OSError:
        pass


def run(args, check=True, **kwargs):
    kwargs.setdefault('text', True)
    kwargs.setdefault('capture_output', True)
    return subprocess.run(args, check=check, **kwargs)


# ---------------------------------------------------------------- versions

def split_version(value):
    """Return (upstream tuple, downstream revision, experimental build) for a package version."""
    match = DOWNSTREAM.match(value or '')
    if match:
        base, revision, experimental = match.groups()
        return tuple(map(int, base.split('.'))), int(revision), int(experimental) if experimental else None
    match = UPSTREAM_VERSION.match(value or '')
    if match:
        return tuple(map(int, match.groups())), 0, None
    return None


def distribution_of(value):
    parsed = split_version(value)
    if not parsed:
        return 'unknown'
    if parsed[1] == 0:
        return 'original'
    return 'experimental' if parsed[2] is not None else 'enhanced'


def upstream_of(value):
    parsed = split_version(value)
    return '.'.join(map(str, parsed[0])) if parsed else None


def installed_version(package=PACKAGE):
    result = run(['dpkg-query', '-W', '-f=${db:Status-Status} ${Version}', package], check=False)
    if result.returncode or not result.stdout.startswith('installed '):
        return None
    return result.stdout.split(' ', 1)[1].strip()


def script_installation():
    """An upstream install.sh installation that dpkg does not manage."""
    return Path('/usr/share/perl5/PVE/API2/BetterDocker.pm').exists() and not installed_version() and \
        Path('/var/lib/betterdocker/installer/source/start.sh').exists()


def script_version():
    path = Path('/var/lib/betterdocker/installer/source/scripts/dctlib/version.py')
    match = re.search(r"VERSION = '([^']+)'", path.read_text()) if path.exists() else None
    return match.group(1) if match else None


# ---------------------------------------------------------------- channel configuration

def read_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def write_atomic(path, text, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name + '.')
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def sources_text(channel, url=None):
    if channel not in CHANNELS:
        raise ValueError('Unknown channel: ' + str(channel))
    url = url or defaults()['repository']
    suites = 'enhanced experimental' if channel == 'experimental' else channel
    return ('# Managed by dct-distribution. Change the channel with: dct-distribution channel <name>\n'
            '# DCT is an independent distribution of Dockers for PVE. The "original" suite mirrors\n'
            '# unmodified upstream packages; it is not an official upstream repository.\n'
            'Types: deb\n'
            f'URIs: {url}\n'
            f'Suites: {suites}\n'
            'Components: main\n'
            f'Signed-By: {KEYRING}\n')


def preferences_text(channel):
    # Channels never mix: exactly one of the original and enhanced suites is configured at a time.
    # This pin only stops another repository from supplying DCT's package names. It stays below
    # 1000, so APT never downgrades on its own.
    return ('# Managed by dct-distribution.\n'
            'Package: ' + PACKAGE + ' dct-distribution dct-microvm\n'
            'Pin: origin "' + defaults()['origin_host'] + '"\n'
            'Pin-Priority: 900\n')


def configure_channel(channel, url=None):
    previous = read_state().get('channel')
    write_atomic(SOURCES, sources_text(channel, url))
    write_atomic(PREFERENCES, preferences_text(channel))
    state = read_state()
    state.update(channel=channel, repository=url or defaults()['repository'], updated=int(datetime.datetime.now().timestamp()))
    write_atomic(STATE_FILE, json.dumps(state, indent=2, sort_keys=True) + '\n')
    log('channel', channel=channel, previous=previous)


def current_channel():
    channel = read_state().get('channel')
    if channel in CHANNELS:
        return channel
    if SOURCES.exists():
        match = re.search(r'^Suites:\s*(.+)$', SOURCES.read_text(), re.M)
        if match:
            suites = match.group(1).split()
            return 'experimental' if 'experimental' in suites else suites[0] if suites[0] in CHANNELS else None
    return None


# ---------------------------------------------------------------- trust bootstrap

def protected(path):
    for part in [path, *path.parents]:
        if not part.exists() and not part.is_symlink():
            continue
        info = part.lstat()
        if part.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('Not a protected root-owned path: ' + str(part))


def fingerprint(key):
    der = run(['openssl', 'pkey', '-pubin', '-in', str(key), '-outform', 'DER'], text=False).stdout
    return hashlib.sha256(der).hexdigest()


def install_key(source, pin_source, key_path, pin_path):
    expected = Path(pin_source).read_text().strip()
    if fingerprint(source) != expected:
        raise ValueError('Packaged key does not match its fingerprint: ' + str(source))
    if key_path.exists() or pin_path.exists():
        protected(key_path); protected(pin_path)
        if not (key_path.exists() and pin_path.exists()):
            raise ValueError('Incomplete release trust in ' + str(key_path.parent) + '; restore both files.')
        if pin_path.read_text().strip() != fingerprint(key_path):
            raise ValueError('Existing release trust in ' + str(key_path.parent) + ' is inconsistent; nothing was changed.')
        return False
    key_path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    protected(key_path.parent)
    shutil.copyfile(source, key_path); os.chmod(key_path, 0o644)
    write_atomic(pin_path, expected + '\n')
    return True


def bootstrap_trust():
    """Provision upstream's pinned key (if absent) and the DCT release key, as upstream's installer does."""
    created = []
    if install_key(SHARE / 'keys/upstream-release-key.pem', SHARE / 'keys/upstream-release-key.sha256',
                   TRUST / 'release-key.pem', TRUST / 'release-key.sha256'):
        created.append('upstream release key')
    EXTRA_TRUST.mkdir(mode=0o755, parents=True, exist_ok=True)
    protected(EXTRA_TRUST)
    key, pin = EXTRA_TRUST / 'dct.pem', EXTRA_TRUST / 'dct.sha256'
    expected = (SHARE / 'keys/dct-release-key.sha256').read_text().strip()
    if not key.exists() or fingerprint(key) != expected:
        # Our own key: replace it on rotation.
        shutil.copyfile(SHARE / 'keys/dct-release-key.pem', key); os.chmod(key, 0o644)
        write_atomic(pin, expected + '\n')
        created.append('DCT release key')
    return created


def remove_trust():
    for path in (EXTRA_TRUST / 'dct.pem', EXTRA_TRUST / 'dct.sha256'):
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
    with contextlib.suppress(OSError):
        EXTRA_TRUST.rmdir()


# ---------------------------------------------------------------- APT hooks for unmodified upstream packages

def planned_archives(lines):
    """Parse the APT Pre-Install-Pkgs version 2 protocol into (package, version, archive)."""
    lines = iter(lines)
    if next(lines, '').strip() != 'VERSION 2':
        return []
    for line in lines:
        if not line.strip():
            break
    result = []
    for line in lines:
        fields = line.split()
        if len(fields) >= 5 and fields[3] != '-' and fields[4].endswith('.deb'):
            result.append((fields[0], fields[3], fields[4]))
    return result


def fetch(url, limit=4 * 1024 * 1024):
    # HTTPS in production; a plain-HTTP repository (integration tests) may serve its own metadata.
    # Either way the content is authenticated by the upstream signature, not by the transport.
    if not url.startswith(('https://', 'http://')):
        raise ValueError('Unsupported metadata URL: ' + url)
    request = urllib.request.Request(url, headers={'User-Agent': 'dct-distribution'})
    with urllib.request.urlopen(request, timeout=30) as response:
        if not response.geturl().startswith('https://') and response.geturl().split(':')[0] != url.split(':')[0]:
            raise ValueError('Refusing a redirect to another scheme for ' + url)
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Release metadata is too large: ' + url)
    return data


def metadata_urls(version):
    settings = defaults()
    base = read_state().get('repository', settings['repository']).rstrip('/')
    site = base.rsplit('/apt', 1)[0]
    return [(f'{site}/metadata/{PACKAGE}/{version}/RELEASE.json', f'{site}/metadata/{PACKAGE}/{version}/RELEASE.sig'),
            (f'{settings["upstream_releases"]}/download/v{version}/RELEASE.json',
             f'{settings["upstream_releases"]}/download/v{version}/RELEASE.sig')]


def verify_upstream(version, archive, folder):
    """Fetch upstream's signed metadata for this version and check the archive against it."""
    key, pin = TRUST / 'release-key.pem', TRUST / 'release-key.sha256'
    protected(key); protected(pin)
    shipped = (SHARE / 'keys/upstream-release-key.sha256').read_text().strip()
    if fingerprint(key) != pin.read_text().strip() or pin.read_text().strip() != shipped:
        raise ValueError('/etc/betterdocker/release-key.pem is not the pinned upstream release key')
    errors = []
    for manifest_url, signature_url in metadata_urls(version):
        try:
            manifest, signature = fetch(manifest_url), fetch(signature_url, 16384)
        except Exception as error:  # try the next mirror
            errors.append(f'{manifest_url}: {error}')
            continue
        (folder / '.release.json').write_bytes(manifest)
        (folder / '.release.sig').write_bytes(signature)
        result = run(['openssl', 'dgst', '-sha256', '-verify', str(key), '-signature', str(folder / '.release.sig'),
                      str(folder / '.release.json')], check=False)
        if result.returncode:
            raise ValueError('Upstream release signature is invalid for ' + version)
        metadata = json.loads(manifest)
        name = f'{PACKAGE}_{version}_all.deb'
        if metadata.get('version') != version or 'downstream' in metadata:
            raise ValueError('Upstream metadata does not describe ' + version)
        with open(archive, 'rb') as handle:
            if hashlib.file_digest(handle, 'sha256').hexdigest() != metadata['artifacts'].get(name):
                raise ValueError('Package ' + archive + ' is not the signed upstream ' + name)
        return name
    raise ValueError('Cannot download signed upstream metadata for ' + version + ':\n  ' + '\n  '.join(errors))


def stage_authorization(lines):
    """DPkg::Pre-Install-Pkgs: authorize unmodified upstream packages the way release.py deb does.

    Upstream's preinst accepts a package only with signed upstream metadata staged next to a
    copy of the package. Enhanced packages carry their own signed metadata and need nothing here.
    """
    cleanup_authorization(force=True)
    for package, version, archive in planned_archives(lines):
        if package != PACKAGE or distribution_of(version) != 'original':
            continue
        with tempfile.TemporaryDirectory(prefix='dct-auth-') as folder:
            folder = Path(folder)
            name = verify_upstream(version, archive, folder)
            AUTHORIZATION.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            AUTHORIZATION.mkdir(mode=0o700)
            for item in ('.release.json', '.release.sig'):
                shutil.copyfile(folder / item, AUTHORIZATION / item)
                os.chmod(AUTHORIZATION / item, 0o600)
            shutil.copyfile(archive, AUTHORIZATION / name)
            os.chmod(AUTHORIZATION / name, 0o600)
        print(f'DCT: verified upstream signature for {PACKAGE} {version}.', file=sys.stderr)
        log('authorize-upstream', version=version)


def cleanup_authorization(force=False):
    """DPkg::Post-Invoke: remove staged authorization once the package is configured."""
    if not AUTHORIZATION.exists():
        return
    status = run(['dpkg-query', '-W', '-f=${db:Status-Status}', PACKAGE], check=False).stdout.strip()
    if force or status in ('installed', 'not-installed', 'config-files', ''):
        shutil.rmtree(AUTHORIZATION, ignore_errors=True)


# ---------------------------------------------------------------- inspection

def pve_version():
    if not shutil.which('pveversion'):
        return None
    result = run(['pveversion'], check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def requirements_from(root):
    """Read PVE_MINIMUMS from a Dockers for PVE source tree without executing it."""
    import ast
    tree = ast.parse(Path(root, 'scripts/dctlib/requirements.py').read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and [getattr(t, 'id', None) for t in node.targets] == ['PVE_MINIMUMS']:
            return ast.literal_eval(node.value)
    raise ValueError('No PVE_MINIMUMS in ' + str(root))


def requirements_from_deb(archive):
    import ast
    payload = run(['dpkg-deb', '--fsys-tarfile', str(archive)], text=False).stdout
    with tarfile.open(fileobj=io.BytesIO(payload)) as handle:
        tree = ast.parse(handle.extractfile('./opt/betterdocker/scripts/dctlib/requirements.py').read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and [getattr(t, 'id', None) for t in node.targets] == ['PVE_MINIMUMS']:
            return ast.literal_eval(node.value)
    raise ValueError('No PVE_MINIMUMS in ' + str(archive))


def supports(minimums, pve):
    match = re.match(r'^pve-manager/(\d+)\.(\d+)\.(\d+)', pve or '')
    version = tuple(map(int, match.groups())) if match else ()
    minimum = minimums.get(version[:2])
    return minimum is not None and version >= minimum


def describe_minimums(minimums):
    return ', '.join(f'{a}.{b} (pve-manager >= {".".join(map(str, m))})' for (a, b), m in sorted(minimums.items()))


def compatibility():
    pve = pve_version()
    if not INSTALL_ROOT.exists() and not script_installation():
        return {'status': 'not-installed', 'pve': pve, 'supported': None}
    root = INSTALL_ROOT if INSTALL_ROOT.exists() else Path('/var/lib/betterdocker/installer/source')
    try:
        minimums = requirements_from(root)
    except (OSError, ValueError, SyntaxError) as error:
        return {'status': 'unknown', 'pve': pve, 'detail': str(error)}
    ok = supports(minimums, pve)
    integration = run(['python3', '/usr/local/lib/betterdocker/patch.py', 'status'], check=False) \
        if Path('/usr/local/lib/betterdocker/patch.py').exists() else None
    return {'status': 'compatible' if ok else 'unsupported', 'pve': pve, 'supported': describe_minimums(minimums),
            'integration': 'current' if integration and integration.returncode == 0 else 'needs repair' if integration else 'unknown'}


def candidate(package=PACKAGE):
    result = run(['apt-cache', 'policy', package], check=False)
    match = re.search(r'^\s*Candidate:\s*(\S+)', result.stdout, re.M)
    return match.group(1) if match and match.group(1) != '(none)' else None


def runtime_integrations():
    items = []
    microvm = installed_version('dct-microvm')
    if microvm:
        state = run(['/usr/sbin/dct-microvm', 'status', '--json'], check=False)
        try:
            detail = json.loads(state.stdout)
        except ValueError:
            detail = {'available': False, 'reason': state.stderr.strip() or 'status unavailable'}
        items.append({'name': 'MicroVM (Kata Containers)', 'package': 'dct-microvm', 'version': microvm,
                      'available': bool(detail.get('available')), 'detail': detail.get('reason') or detail.get('runtime')})
    return items


def cluster_nodes():
    members = Path('/etc/pve/.members')
    try:
        data = json.loads(members.read_text())
        return sorted(data.get('nodelist', {}).keys())
    except (OSError, ValueError):
        return []


def status():
    version = installed_version()
    channel = current_channel()
    info = {
        'node': socket.gethostname().split('.')[0],
        'package': PACKAGE,
        'installed': version,
        'distribution': distribution_of(version) if version else ('script' if script_installation() else 'not-installed'),
        'upstream_version': upstream_of(version) if version else script_version(),
        'channel': channel,
        'channel_label': {'enhanced': 'Enhanced', 'original': 'Original (unmodified upstream, mirrored by DCT)',
                          'experimental': 'Experimental (opt-in)'}.get(channel, 'Not configured'),
        'candidate': candidate() if channel else None,
        'compatibility': compatibility(),
        'runtimes': runtime_integrations(),
        'companion': installed_version('dct-distribution'),
        'cluster_nodes': cluster_nodes(),
        'repository': read_state().get('repository', defaults()['repository']),
    }
    info['update_available'] = bool(version and info['candidate'] and info['candidate'] != version and
                                    run(['dpkg', '--compare-versions', info['candidate'], 'gt', version], check=False).returncode == 0)
    return info


def microvm_workloads():
    """Workloads on this node whose services request a microVM runtime."""
    found = []
    if not PROJECTS.exists():
        return found
    for project in sorted(PROJECTS.iterdir()):
        for name in ('compose.source.yaml', 'compose.runtime.json'):
            path = project / name
            with contextlib.suppress(OSError):
                text = path.read_text()
                if MICROVM_RUNTIMES.search(text) or re.search(r'"runtime"\s*:\s*"(kata[^"]*|io\.containerd\.kata[^"]*)"', text):
                    found.append(project.name)
                    break
    return found


def guest_inventory():
    result = run(['dct', 'list', '--output-format', 'json'], check=False, timeout=120) if shutil.which('dct') else None
    if not result or result.returncode:
        return None
    try:
        items = json.loads(result.stdout)
    except ValueError:
        return None
    node = socket.gethostname().split('.')[0]
    return sorted((str(i.get('vmid') or i.get('id')), i.get('status')) for i in items if i.get('node') in (None, node))


# ---------------------------------------------------------------- planning

@contextlib.contextmanager
def private_index(channel):
    """An APT index for one channel that leaves the system's lists, sources and locks untouched."""
    with tempfile.TemporaryDirectory(prefix='dct-plan-') as folder:
        folder = Path(folder)
        (folder / 'sources.d').mkdir()
        (folder / 'lists/partial').mkdir(parents=True)
        (folder / 'cache/archives/partial').mkdir(parents=True)
        (folder / 'sources.d/dct.sources').write_text(sources_text(channel, read_state().get('repository')))
        options = ['-o', 'Dir::Etc::SourceList=/dev/null', '-o', f'Dir::Etc::SourceParts={folder}/sources.d',
                   '-o', f'Dir::State::Lists={folder}/lists', '-o', f'Dir::Cache={folder}/cache',
                   '-o', 'Dir::Cache::pkgcache=', '-o', 'Dir::Cache::srcpkgcache=', '-o', 'APT::Sandbox::User=root']
        result = run(['apt-get', *options, 'update'], check=False, timeout=300)
        if result.returncode:
            raise ValueError('Cannot read the ' + channel + ' channel: ' + (result.stderr.strip() or result.stdout.strip())[-800:])
        yield options, folder


def channel_candidate(channel):
    with private_index(channel) as (options, folder):
        result = run(['apt-cache', *options, 'madison', PACKAGE], check=False)
        versions = [line.split('|')[1].strip() for line in result.stdout.splitlines() if '|' in line]
        if not versions:
            return None, None
        best = versions[0]
        for item in versions[1:]:
            if run(['dpkg', '--compare-versions', item, 'gt', best], check=False).returncode == 0:
                best = item
        download = run(['apt-get', *options, '-o', f'Dir::Cache::archives={folder}/cache/archives', 'download', f'{PACKAGE}={best}'],
                       check=False, cwd=folder, timeout=600)
        archives = list(folder.glob(f'{PACKAGE}_*.deb'))
        minimums = requirements_from_deb(archives[0]) if download.returncode == 0 and archives else None
        return best, minimums


def plan(target):
    if target not in TARGETS:
        raise ValueError('Target must be one of: ' + ', '.join(TARGETS))
    current = installed_version()
    pve = pve_version()
    blockers, notes, actions = [], [], []
    if not current:
        blockers.append('Dockers for PVE is not installed as a package on this node. Use the DCT installer.')
    source = distribution_of(current) if current else None
    if source == target:
        blockers.append(f'This node already runs the {target} distribution ({current}).')
    if not KEYRING.exists():
        blockers.append('The DCT repository keyring is missing; reinstall dct-distribution.')
    if UPSTREAM_LOCK.exists() and run(['flock', '-n', str(UPSTREAM_LOCK), 'true'], check=False).returncode:
        blockers.append('The Dockers for PVE installer is running. Wait for it to finish.')
    try:
        version, minimums = channel_candidate(target)
    except ValueError as error:
        version, minimums = None, None
        blockers.append(str(error))
    if not version and not any('Cannot read' in b for b in blockers):
        blockers.append(f'The {target} channel has no {PACKAGE} package.')
    transition = None
    if version and current:
        cur, new = split_version(current), split_version(version)
        if cur and new and new[0] < cur[0]:
            transition = 'downgrade'
            blockers.append(f'The {target} channel offers upstream {upstream_of(version)}, older than the installed upstream '
                            f'{upstream_of(current)}. Downgrades across upstream versions are refused because data-format '
                            'compatibility is unknown. Switch once the channel has caught up.')
        elif cur and new and new[0] == cur[0] and new[1] > cur[1]:
            transition = 'upgrade'
            notes.append(f'Upstream version stays {upstream_of(current)}; {current} -> {version} is an ordinary package upgrade.')
        elif cur and new and new[0] == cur[0]:
            # release.py refuses a lower revision, or the same revision with a different signed manifest, without its override.
            transition = 'same-upstream'
            notes.append(f'Upstream version stays {upstream_of(current)}. Dockers for PVE treats {current} -> {version} as a '
                         'downgrade or a different signed release, so the switch installs that exact version deliberately.')
        else:
            transition = 'upgrade'
            notes.append(f'This also upgrades upstream from {upstream_of(current)} to {upstream_of(version)}.')
    if minimums is not None and not supports(minimums, pve):
        blockers.append(f'{PACKAGE} {version} does not support {pve}. Supported: {describe_minimums(minimums)}.')
    if target == 'original':
        microvm = microvm_workloads()
        if microvm:
            blockers.append('These DCTs use a microVM runtime, which original Dockers for PVE does not manage: '
                            + ', '.join(microvm) + '. Remove "runtime:" from their services (they will then run as '
                            'ordinary containers, with weaker isolation) or keep the enhanced distribution.')
    if not blockers:
        actions = [f'Point APT on this node at the {target} channel of the DCT repository.',
                   f'Install {PACKAGE} {version} through APT' + (' (upstream signature verified before installation).' if target == 'original' else '.'),
                   'The package reapplies the PVE integration (repair) and reloads the PVE web and API services.',
                   'Containers, Compose stacks, DCT IDs, volumes, bind mounts, images, networks, limits, backups, snapshots, '
                   'permissions and cluster configuration are not touched.',
                   'Verify that the integration is current and every DCT kept its state.']
        notes.append('Running containers are not restarted. The PVE web interface reloads; refresh the page afterwards.')
        if target == 'original':
            notes.append('The dct-distribution companion stays installed so APT keeps updating this node from the original '
                         'channel. Switching back needs one command (see the DCT README); the panel is not part of original '
                         'Dockers for PVE.')
    nodes = cluster_nodes()
    scope = 'This node only (' + socket.gethostname().split('.')[0] + ').' + (
        f' Other cluster nodes ({len(nodes) - 1}) are not changed; switch them one at a time.' if len(nodes) > 1 else '')
    summary = dict(target=target, current=current, version=version, pve=pve, transition=transition)
    plan_id = hashlib.sha256(json.dumps(summary, sort_keys=True).encode()).hexdigest()
    return dict(summary, plan_id=plan_id, source=source, blockers=blockers, notes=notes, actions=actions, scope=scope,
                ready=not blockers)


# ---------------------------------------------------------------- switching

@contextlib.contextmanager
def exclusive():
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, 'w') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Another DCT distribution operation is running on this node.')
        yield


def verify_after(before):
    problems = []
    if not installed_version():
        problems.append(PACKAGE + ' is not installed after the switch.')
    if Path('/usr/local/lib/betterdocker/patch.py').exists():
        if run(['python3', '/usr/local/lib/betterdocker/patch.py', 'status'], check=False).returncode:
            problems.append('The PVE integration is not current. Run: bash /opt/betterdocker/start.sh repair')
    for service in ('pveproxy', 'pvedaemon'):
        if run(['systemctl', 'is-active', '--quiet', service], check=False).returncode:
            problems.append(service + ' is not running.')
    after = guest_inventory()
    if before is not None and after is not None and before != after:
        problems.append('DCT inventory changed during the switch: before ' + json.dumps(before) + ', after ' + json.dumps(after))
    return problems


def switch(target, assume_yes=False, expected_plan=None, out=print):
    with exclusive():
        proposal = plan(target)
        out(f'Switching {PACKAGE} on {socket.gethostname()} to the {target} distribution.')
        out('Scope: ' + proposal['scope'])
        for line in proposal['notes']:
            out('Note: ' + line)
        if proposal['blockers']:
            for line in proposal['blockers']:
                out('Blocked: ' + line)
            log('switch-blocked', target=target, blockers=proposal['blockers'])
            raise ValueError('Nothing was changed.')
        if expected_plan and expected_plan != proposal['plan_id']:
            raise ValueError('The installation changed since the switch was reviewed. Review the plan again; nothing was changed.')
        for number, line in enumerate(proposal['actions'], 1):
            out(f'{number}. {line}')
        if not assume_yes:
            if not sys.stdin.isatty():
                raise ValueError('Confirmation required: rerun with --yes after reviewing the plan.')
            if input('Continue? Type "switch" to confirm: ').strip() != 'switch':
                raise ValueError('Cancelled; nothing was changed.')
        before = guest_inventory()
        previous_sources = SOURCES.read_text() if SOURCES.exists() else None
        previous_state = read_state()
        log('switch-start', target=target, current=proposal['current'], version=proposal['version'])
        configure_channel(target, previous_state.get('repository'))
        environment = dict(os.environ, DEBIAN_FRONTEND='noninteractive')
        if proposal['transition'] == 'same-upstream':
            # Same upstream release with a different signed manifest: an explicit, reviewed replacement.
            environment['BETTERDOCKER_ALLOW_DOWNGRADE'] = '1'
        try:
            for command in (['apt-get', '-o', 'DPkg::Lock::Timeout=120', 'update'],
                            ['apt-get', '-o', 'DPkg::Lock::Timeout=120', '-y', '--allow-downgrades', '--no-remove',
                             'install', f'{PACKAGE}={proposal["version"]}']):
                out('$ ' + ' '.join(command))
                result = subprocess.run(command, env=environment, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                for line in result.stdout.splitlines():
                    out('  ' + line)
                if result.returncode:
                    raise ValueError(f'{command[-1]} failed with exit code {result.returncode}')
        except Exception:
            if previous_sources is None:
                SOURCES.unlink(missing_ok=True)
            else:
                write_atomic(SOURCES, previous_sources)
            write_atomic(STATE_FILE, json.dumps(previous_state, indent=2, sort_keys=True) + '\n')
            subprocess.run(['apt-get', '-o', 'DPkg::Lock::Timeout=120', 'update'], capture_output=True)
            log('switch-failed', target=target)
            out('The switch failed. The previous channel was restored. Installed packages were left as APT finished them; '
                'run "dct-distribution status" and see docs/recovery.md.')
            raise
        problems = verify_after(before)
        for line in problems:
            out('Check failed: ' + line)
        log('switch-done', target=target, version=installed_version(), problems=problems)
        if problems:
            raise ValueError('The switch completed with problems. See docs/recovery.md.')
        out(f'Done: {PACKAGE} {installed_version()} ({target}). Refresh the PVE web interface (Ctrl+Shift+R).')


# ---------------------------------------------------------------- doctor

def doctor():
    checks = []
    def check(name, ok, detail=''):
        checks.append({'check': name, 'ok': bool(ok), 'detail': detail})
    check('repository keyring', KEYRING.exists(), str(KEYRING))
    check('APT source', SOURCES.exists(), SOURCES.read_text().split('Suites:')[1].splitlines()[0].strip() if SOURCES.exists() else 'missing')
    for name, key, pin in (('upstream release key', TRUST / 'release-key.pem', TRUST / 'release-key.sha256'),
                           ('DCT release key', EXTRA_TRUST / 'dct.pem', EXTRA_TRUST / 'dct.sha256')):
        try:
            protected(key); protected(pin)
            check(name, fingerprint(key) == pin.read_text().strip(), str(key))
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            check(name, False, str(error))
    check('no stale package authorization', not AUTHORIZATION.exists(), str(AUTHORIZATION))
    info = compatibility()
    check('Proxmox VE compatibility', info.get('status') in ('compatible', 'not-installed'), info.get('pve') or '')
    if info.get('integration'):
        check('PVE integration', info['integration'] == 'current', info['integration'])
    return checks


# ---------------------------------------------------------------- command line

def main(argv=None):
    parser = argparse.ArgumentParser(prog='dct-distribution', description='Manage the DCT distribution of Dockers for PVE on this node.')
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('status', help='Show distribution, version, channel and compatibility'); p.add_argument('--json', action='store_true')
    p = sub.add_parser('channel', help='Select the APT channel (does not install anything)')
    p.add_argument('name', choices=CHANNELS); p.add_argument('--repository', help=argparse.SUPPRESS)
    p = sub.add_parser('plan', help='Explain what switching would do, without changing anything')
    p.add_argument('target', choices=TARGETS); p.add_argument('--json', action='store_true')
    p = sub.add_parser('switch', help='Switch this node to the original or enhanced distribution')
    p.add_argument('target', choices=TARGETS); p.add_argument('--yes', action='store_true')
    p.add_argument('--plan', help='Plan ID that was reviewed (the web interface passes it)')
    p = sub.add_parser('doctor', help='Check repository, keys and integration'); p.add_argument('--json', action='store_true')
    sub.add_parser('configure', help=argparse.SUPPRESS)
    sub.add_parser('bootstrap-trust', help=argparse.SUPPRESS)
    sub.add_parser('remove-trust', help=argparse.SUPPRESS)
    sub.add_parser('apt-stage', help=argparse.SUPPRESS)
    sub.add_parser('apt-cleanup', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if os.geteuid() != 0 and args.command not in ('status', 'doctor'):
        raise ValueError('Run as root.')
    if args.command == 'status':
        info = status()
        if args.json:
            print(json.dumps(info, indent=2))
        else:
            comp = info['compatibility']
            for key, value in (('Node', info['node']), ('Distribution', info['distribution']), ('Installed', info['installed'] or '-'),
                               ('Upstream version', info['upstream_version'] or '-'), ('Channel', info['channel_label']),
                               ('Latest available', info['candidate'] or '-'),
                               ('Proxmox VE', f"{comp.get('pve') or '-'} ({comp.get('status')})"),
                               ('Runtimes', ', '.join(r['name'] + (' (available)' if r['available'] else ' (unavailable)') for r in info['runtimes']) or 'Standard Docker')):
                print(f'{key:18} {value}')
    elif args.command == 'channel':
        configure_channel(args.name, args.repository)
        print(f'APT channel set to {args.name}. Run "apt update" to refresh. Nothing was installed or removed.')
    elif args.command == 'plan':
        result = plan(args.target)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Switch to {args.target}: {result['current']} -> {result['version'] or '?'}")
            for key in ('blockers', 'notes', 'actions'):
                for line in result[key]:
                    print(f'  {key[:-1]}: {line}')
            print('  scope: ' + result['scope'])
    elif args.command == 'switch':
        switch(args.target, args.yes, args.plan, out=lambda line: print(line, flush=True))
    elif args.command == 'doctor':
        checks = doctor()
        if args.json:
            print(json.dumps(checks, indent=2))
        else:
            for item in checks:
                print(('ok    ' if item['ok'] else 'FAIL  ') + item['check'] + (': ' + item['detail'] if item['detail'] else ''))
        return 0 if all(item['ok'] for item in checks) else 1
    elif args.command == 'configure':
        # Package configuration: trust, a channel if none is set, and the pin file.
        for item in bootstrap_trust():
            print('Configured ' + item)
        if not SOURCES.exists():
            configure_channel('enhanced')
        else:
            write_atomic(PREFERENCES, preferences_text(current_channel()))
    elif args.command == 'bootstrap-trust':
        for item in bootstrap_trust():
            print('Configured ' + item)
    elif args.command == 'remove-trust':
        remove_trust()
    elif args.command == 'apt-stage':
        stage_authorization(sys.stdin.read().splitlines())
    elif args.command == 'apt-cleanup':
        cleanup_authorization()
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print('dct-distribution: ' + str(error), file=sys.stderr)
        sys.exit(1)
