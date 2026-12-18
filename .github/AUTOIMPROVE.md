# Auto-improve log

This fork of [palermostest25/DCT](https://github.com/palermostest25/DCT) improves itself on a schedule. Each run is a fresh Amp orb that:

1. Merges the latest `palermostest25/DCT` `main` into this fork's `main`.
2. Picks one small, verifiable improvement (a bug fix, a missing test, a hardening fix, or a docs correction), implements it, and runs the local checks.
3. Pushes to `main` and adds one entry below.

Problems the run cannot solve on its own become issues labeled `autoimprove`.

The publishing workflows inherited from the parent (sync, release, publish, health, microVM) are disabled in this fork, because they sign and publish packages with keys this fork does not have. `dct-ci.yml` is disabled too: its build job renders `install.sh` for the repository it runs in and requires it to match the committed one, which names palermostest25, so it fails on every fork. `check.yml` (Validate) still runs on every push.

## Entries

<!-- Newest first. One entry per run: date, commit subject, why it matters, how it was verified. -->

### 2026-12-18: Switch: restore a missing channel when APT fails

- **Why:** when `dct-distribution switch` failed during `apt-get`, it put back the previous `/etc/apt/sources.list.d/dct.sources` and `/etc/dct/distribution.json` only if `dct.sources` existed before the switch. On a node where that file had been removed, a failed switch left APT pointed at the target channel, while the tool printed "The previous channel was restored", and docs/channels-and-switching.md and docs/recovery.md promise the same. Now a failed switch removes the source it created and restores the earlier state in every case.
- **Verified:** the new `Channels.test_failed_switch_restores_a_missing_channel` in `dct/tests/test_dct.py` failed before the fix (`dct.sources` still existed after the failed switch) and passes after it. `python3 dct/tests/test_dct.py` (22 tests) and `python3 dct/enhancements.py verify` pass.
- **Parent sync:** palermostest25/DCT `main` (7ecd7e6) was already merged; nothing new.

### 2026-12-18: MicroVM: refuse removal while a DCT uses the Kata shim name

- **Why:** `dct-microvm remove` checked for DCTs that use the microVM runtime before it deleted the `containerd-shim-kata-v2` link and `/opt/kata`, but it only recognized `runtime: kata`. Docker also accepts the shim name `runtime: io.containerd.kata.v2`, which runs through that same shim, and `dct-distribution` already counts such services as microVM workloads. `remove` would delete the runtime under those DCTs, even though docs/microvm.md says it refuses while any DCT uses it. Now both tools recognize the same runtime names.
- **Verified:** the new `Channels.test_microvm_remove_sees_every_kata_workload` in `dct/tests/test_dct.py` failed before the fix (`dct-microvm` found only the `runtime: kata` projects) and passes after it, with `remove` refusing and both tools agreeing. `python3 dct/tests/test_dct.py` (21 tests) and `python3 dct/enhancements.py verify` pass.
- **Parent sync:** palermostest25/DCT `main` (7ecd7e6) was already merged; nothing new.

### 2026-12-17: Switch: keep downgrade protection when only the DCT revision goes up

- **Why:** `dct-distribution plan` labeled every switch within one upstream release as `same-upstream`, including Original `0.20.3` to Enhanced `0.20.3+dct1`. For that switch, the plan told the user "APT treats 0.20.3 -> 0.20.3+dct1 as a package downgrade", which is false, and `switch` set `BETTERDOCKER_ALLOW_DOWNGRADE=1`, turning off `release.py`'s downgrade check during an ordinary upgrade. Now a higher DCT revision counts as an upgrade. The override stays only where `release.py` needs it: a lower revision (Enhanced to Original) or the same revision with a different signed manifest (Experimental to Enhanced).
- **Verified:** the new `Channels.test_switch_overrides_downgrade_protection_only_when_needed` in `dct/tests/test_dct.py` failed before the fix (`'same-upstream' != 'upgrade'`) and passes after it. `python3 dct/tests/test_dct.py` (20 tests) and `python3 dct/enhancements.py verify` pass.
- **Parent sync:** merged palermostest25/DCT `main` (7ecd7e6, "Release DCT 0.20.4+dct1 on upstream v0.20.4") with no conflicts.

### 2026-12-17: Upstream mirror: require the signature to cover the installer, source archive and DEB

- **Why:** `dct/repo/upstream.py fetch` checked only the files that the signed `RELEASE.json` happened to list. If that list left out `install.sh` or the source archive, the file was still mirrored to the Original channel release as "verified", checked only against the unsigned `SHA256SUMS`. Upstream's own `release.py` rejects such metadata, so DCT now requires the same exact set before mirroring.
- **Verified:** the new `UpstreamMirror` tests in `dct/tests/test_dct.py` run `fetch` against a locally signed release. Before the fix, metadata without `install.sh` was mirrored; after it, the mirror refuses that metadata and still accepts a fully signed release. `python3 dct/tests/test_dct.py` (19 tests) and `python3 dct/enhancements.py verify` pass.
- **Note:** issues are disabled on pcstyleorg/DCT, so this run could not check or open `autoimprove` issues. Unsolved problems are recorded here until issues are enabled.
- **Parent sync:** palermostest25/DCT `main` (ce481f6) was already merged; nothing new.
