# Runbook: cut a ZAAF Gracia release

Release v0.1.0 is cut from `main` by the owner. CI builds and tests everything; nothing is published until the owner has verified the draft.

## Checklist (all items ticked in the release PR description)

- [ ] `main` is green on both architectures: `Rust`, `web-console`, `Local console` and `Package` workflows.
- [ ] V4, V5, V6a, V6b and V7 are merged.
- [ ] Workspace `version` in `Cargo.toml` equals the version being released.
- [ ] README Status table and Known limitations re-checked against the code by someone other than the author of each section.
- [ ] `docs/releases/v<version>.md` written: highlights, breaking changes, known limitations, performance envelope as measured, evidence, and every unmeasured item listed as "not measured".
- [ ] V7 performance baseline (`tests/performance/baseline.py`) run on the lab VM; its JSON report and the 100-reload run (`tests/integration/test_reload.py`) archived and linked from the release notes.
- [ ] Security review of the admin socket, `deploy/vm/install.sh`, `deploy/vm/uninstall.sh`, `deploy/vm/gatewayd.service` and `deploy/Dockerfile.gatewayd`, recorded in the release PR.
- [ ] Not measured for v0.1.0, and listed so in the release notes: the 5-user usability test (NFR-01) and the 24-hour soak (NFR-10). The 10-minute CI soak report is attached instead.

## Steps

1. Open a release PR that only updates `docs/releases/v<version>.md` (and the version, if needed). Merge it after review.
2. Tag the merge commit, signed: `git tag -s v<version> -m "ZAAF Gracia v<version>"` and `git push origin v<version>`.
3. The `Release` workflow runs `Package` on both architectures (fmt, clippy, tests, e2e, 10-minute soak, tarball, SBOM, VM install test, container test), then writes `SHA256SUMS`, attests build provenance (only when the repository is public; on a private repository the step is skipped and the release has checksums and SBOMs only) and creates a **draft** GitHub release with the tarballs, SBOMs, checksums and soak reports.
4. The owner downloads both tarballs on clean Ubuntu 24.04 VMs (amd64 and arm64) and follows `vm.md`; someone who did not write the install scripts repeats it. Record the result in the release PR.
5. The owner publishes the draft. Until then it is invisible to users.

## If something is wrong

- Before publishing: delete the draft release and the tag (`git push origin :refs/tags/v<version>`), fix on `main`, and start again from step 1.
- After publishing: never re-tag or replace assets. Fix on `main` and release the next patch version (for example v0.1.1); point users to `rollback.md` meanwhile.
