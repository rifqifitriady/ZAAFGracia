# Runbook: cut a ZAAF Gracia release

Releases are cut from `main` by the owner. CI builds and tests everything; nothing is published until the owner has verified the draft.

## Checklist (all items ticked in the release PR description)

- [ ] `main` is green: `Rust` and `Package` on both architectures, `web-console` and `local-console`.
- [ ] V4, V5, V6a, V6b, V7 and V8, the console milestones U3a, U3b and U3c, and the stale-connection retry (ADR-019) are merged.
- [ ] Workspace `version` in `Cargo.toml` equals the version being released.
- [ ] README Status table and Known limitations re-checked against the code by someone other than the author of each section.
- [ ] `docs/releases/v<version>.md` written: highlights, breaking changes, known limitations, performance envelope as measured, evidence, and every unmeasured item listed as "not measured". Its first line is `# ZAAF Gracia v<version>`, and it contains neither `DRAFT` nor `VERIFY AT RELEASE`.
- [ ] `deploy/check-release-notes.sh v<version>` passes on the commit to be tagged. The `Release` workflow runs the same check first and fails without building anything when the notes are still a draft, or when the tag, the notes title and the `Cargo.toml` version disagree.
- [ ] V7 performance baseline (`tests/performance/baseline.py`, NFR-02/03): run on the lab VM and its JSON report linked from the release notes, or listed there as "not measured" by owner decision, recorded in the release PR. For v0.1.0 and v0.2.0 it is listed as not measured. The 100-reload run (NFR-04) is the end-to-end test `test_100_reloads_under_load_lose_no_request` in `tests/integration/test_reload.py`, which every `Package` run executes on both architectures.
- [ ] Security review of the admin socket, `deploy/vm/install.sh`, `deploy/vm/uninstall.sh`, `deploy/vm/gatewayd.service` and `deploy/Dockerfile.gatewayd`, recorded in the release PR.
- [ ] Not measured for v0.1.0 and v0.2.0, and listed so in the release notes: the 5-user usability test (NFR-01) and the 24-hour soak (NFR-10); for v0.2.0 also the Python plugin latency profile and the manual accessibility pass (NFR-11) of the consoles. The 10-minute CI soak report is attached instead.

## Steps

1. Open a release PR that only updates `docs/releases/v<version>.md` (and the version, if needed). Merge it after review.
2. Tag the merge commit, signed: `git tag -s v<version> -m "ZAAF Gracia v<version>"` and `git push origin v<version>`.
3. The `Release` workflow first checks the release notes (`deploy/check-release-notes.sh`), then runs `Package` on both architectures (fmt, clippy, tests, e2e, 10-minute soak, tarball, SBOM, VM install test, container test, vulnerability scan of the gateway image), then writes `SHA256SUMS`, attests build provenance (only when the repository is public; on a private repository the step is skipped and the release has checksums and SBOMs only) and creates a **draft** GitHub release with the tarballs, SBOMs, checksums and soak reports. The scan (Trivy, high and critical findings that have a fix) fails `Package`, and so the release, when the base image or a package has a fixed finding; rebuild after the base is refreshed rather than skipping the step. `Package` also runs every Monday at 04:37 UTC on `main`, so a new finding in the base image or a locked package shows up without a code change.
4. The owner downloads both tarballs on clean Ubuntu 24.04 VMs (amd64 and arm64) and follows `vm.md`; someone who did not write the install scripts repeats it. Record the result in the release PR.
5. The owner publishes the draft. Until then it is invisible to users.

## If something is wrong

- Before publishing: delete the draft release and the tag (`git push origin :refs/tags/v<version>`), fix on `main`, and start again from step 1.
- After publishing: never re-tag or replace assets. Fix on `main` and release the next patch version (for example v0.1.1); point users to `rollback.md` meanwhile.
