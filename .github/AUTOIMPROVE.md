# Auto-improve log

This fork of [palermostest25/DCT](https://github.com/palermostest25/DCT) improves itself on a schedule. Each run is a fresh Amp orb that:

1. Merges the latest `palermostest25/DCT` `main` into this fork's `main`.
2. Picks one small, verifiable improvement (a bug fix, a missing test, a hardening fix, or a docs correction), implements it, and runs the local checks.
3. Pushes to `main` and adds one entry below.

Problems the run cannot solve on its own become issues labeled `autoimprove`.

The publishing workflows inherited from the parent (sync, release, publish, health, microVM) are disabled in this fork, because they sign and publish packages with keys this fork does not have. `check.yml` and `dct-ci.yml` still run on every push.

## Entries

<!-- Newest first. One entry per run: date, commit subject, why it matters, how it was verified. -->
