# Auto-improve log

This fork of [palermostest25/DCT](https://github.com/palermostest25/DCT) improves itself on a schedule. Each run is a fresh Amp orb that:

1. Merges the latest `palermostest25/DCT` `main` into this fork's `main`.
2. Picks one small, verifiable improvement (a bug fix, a missing test, a hardening fix, or a docs correction), implements it, and runs the local checks.
3. Pushes to `main` and adds one entry below.

Problems the run cannot solve on its own become issues labeled `autoimprove`.

The publishing workflows inherited from the parent (sync, release, publish, health, microVM) are disabled in this fork, because they sign and publish packages with keys this fork does not have. `check.yml` and `dct-ci.yml` still run on every push.

## Entries

<!-- Newest first. One entry per run: date, commit subject, why it matters, how it was verified. -->

### 2026-12-17: Upstream mirror: require the signature to cover the installer, source archive and DEB

- **Why:** `dct/repo/upstream.py fetch` checked only the files that the signed `RELEASE.json` happened to list. If that list left out `install.sh` or the source archive, the file was still mirrored to the Original channel release as "verified", checked only against the unsigned `SHA256SUMS`. Upstream's own `release.py` rejects such metadata, so DCT now requires the same exact set before mirroring.
- **Verified:** the new `UpstreamMirror` tests in `dct/tests/test_dct.py` run `fetch` against a locally signed release. Before the fix, metadata without `install.sh` was mirrored; after it, the mirror refuses that metadata and still accepts a fully signed release. `python3 dct/tests/test_dct.py` (19 tests) and `python3 dct/enhancements.py verify` pass.
- **Note:** issues are disabled on pcstyleorg/DCT, so this run could not check or open `autoimprove` issues. Unsolved problems are recorded here until issues are enabled.
- **Open problem:** pushes to `main` start no workflow runs. `check.yml` and `dct-ci.yml` are active and Actions are enabled, but no run appeared for 88ee95b within 6 minutes. The repository's only run is one manually dispatched, cancelled `dct-ci.yml`. CI results for auto-improve commits stay unverified until a maintainer finds out why push events don't trigger runs.
- **Parent sync:** palermostest25/DCT `main` (ce481f6) was already merged; nothing new.
