#!/usr/bin/env python3
"""Discover and verify upstream Dockers for PVE releases.

  upstream.py list                 JSON list of upstream releases (prereleases included), oldest first
  upstream.py fetch TAG DIR        download a release's assets and verify them, for the Original channel

Verification uses upstream's own mechanism: RELEASE.json signed with the upstream
release key, pinned in dct/keys/upstream-release-key.sha256 (the same fingerprint
upstream's install.sh embeds). A GitHub "verified" commit is not artifact verification.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
UPSTREAM = 'GDLev/Dockers-for-PVE'
KEY = ROOT / 'dct/keys/upstream-release-key.pem'
PIN = (ROOT / 'dct/keys/upstream-release-key.sha256').read_text().strip()
EXPECTED = {'install.sh', 'RELEASE.json', 'RELEASE.sig', 'SHA256SUMS', 'release-key.pem'}


def api(path):
    request = urllib.request.Request('https://api.github.com/' + path, headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'dct-sync'})
    token = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN')
    if token:
        request.add_header('Authorization', 'Bearer ' + token)
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read())


def releases():
    items = []
    page = 1
    while True:
        batch = api(f'repos/{UPSTREAM}/releases?per_page=100&page={page}')
        items += batch
        if len(batch) < 100:
            break
        page += 1
    result = []
    for item in items:
        if item['draft'] or not re.fullmatch(r'v\d+\.\d+\.\d+', item['tag_name']):
            continue
        result.append({'tag': item['tag_name'], 'version': item['tag_name'][1:], 'prerelease': item['prerelease'],
                       'published': item['published_at'], 'url': item['html_url'], 'notes': item['body'] or '',
                       'assets': {a['name']: a['browser_download_url'] for a in item['assets']}})
    return sorted(result, key=lambda r: tuple(map(int, r['version'].split('.'))))


def sha256(path):
    with open(path, 'rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def fetch(tag, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    release = next((r for r in releases() if r['tag'] == tag), None)
    if not release:
        raise SystemExit(f'Upstream release {tag} not found')
    version = release['version']
    # As upstream's release.py requires: the signature covers exactly these files.
    signed = {'install.sh', f'betterdockers-{version}.tar.gz', f'proxmox-betterdockers_{version}_all.deb'}
    wanted = EXPECTED | signed
    unexpected = set(release['assets']) - wanted
    if unexpected:
        raise SystemExit(f'Unexpected upstream assets in {tag}: {sorted(unexpected)}; review before mirroring')
    missing = wanted - set(release['assets'])
    if missing:
        raise SystemExit(f'Upstream release {tag} lacks {sorted(missing)}')
    for name in sorted(wanted):
        subprocess.run(['curl', '--proto', '=https', '--fail', '--silent', '--show-error', '--location', '--retry', '5',
                        '--max-filesize', str(256 * 1024 * 1024), '-o', str(directory / name), release['assets'][name]], check=True)
    der = subprocess.run(['openssl', 'pkey', '-pubin', '-in', str(KEY), '-outform', 'DER'], capture_output=True, check=True).stdout
    if hashlib.sha256(der).hexdigest() != PIN:
        raise SystemExit('Pinned upstream key mismatch')
    subprocess.run(['openssl', 'dgst', '-sha256', '-verify', str(KEY), '-signature', str(directory / 'RELEASE.sig'),
                    str(directory / 'RELEASE.json')], check=True, capture_output=True)
    metadata = json.loads((directory / 'RELEASE.json').read_text())
    if metadata.get('version') != version:
        raise SystemExit('Signed metadata names a different version')
    if set(metadata['artifacts']) != signed:
        raise SystemExit('Signed metadata must identify exactly the installer, source archive and DEB')
    for name, digest in metadata['artifacts'].items():
        if sha256(directory / name) != digest:
            raise SystemExit(f'{name} does not match the signed upstream metadata')
    published_key = (directory / 'release-key.pem').read_bytes()
    if published_key.strip() != KEY.read_bytes().strip():
        print('NOTE: release-key.pem in the release differs from the pinned key; the pinned key was used.', file=sys.stderr)
    # Upstream's SHA256SUMS is republished unchanged; it must agree with the files.
    for line in (directory / 'SHA256SUMS').read_text().splitlines():
        digest, name = line.split(None, 1)
        if sha256(directory / name.lstrip('*')) != digest:
            raise SystemExit(f'{name} does not match upstream SHA256SUMS')
    (directory / 'release.json').write_text(json.dumps({'tagName': 'upstream-' + tag, 'isPrerelease': False,
                                                        'publishedAt': release['published'], 'upstreamPrerelease': release['prerelease']}) + '\n')
    print(f'Verified upstream {tag}: signature by pinned key {PIN[:16]}…, {len(metadata["artifacts"])} artifacts')


def main():
    if sys.argv[1:2] == ['list']:
        print(json.dumps(releases(), indent=2))
    elif sys.argv[1:2] == ['fetch'] and len(sys.argv) == 4:
        fetch(sys.argv[2], sys.argv[3])
    else:
        raise SystemExit(__doc__)


if __name__ == '__main__':
    main()
