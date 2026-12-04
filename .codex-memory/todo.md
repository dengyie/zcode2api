# TODO

## In Progress
- (none)

## Next
- [ ] Stabilize `tests/unit/test_reqlog.py::test_hourly_buckets_aggregate` across hour boundaries (`:00:00–:00:29` clock sensitivity)
- [ ] Stub `install._sleep` in `tests/unit/test_install_identity.py::test_per_account_install_sequence_tolerates_failures` to eliminate ~150s sleep in unit suite
- [ ] Address `gcp-zcode-hub` running as `root` causing root-owned `app/__pycache__` friction during `scripts/deploy-backend.sh` swaps
- [ ] [Manual/Infra] Evaluate `google-vps-next` (`e2-micro` 958MiB RAM) capacity upgrade or solver offloading for headless Chromium CAPTCHA workload

## Done
- [x] Fix non-CAPTCHA backend core reliability/concurrency/probe/compat bugs (`app/` `v2.7.95`, commit `9ca9ae6`)
- [x] Fix admin UI bugs and bump frontend assets (`frontend/version = 2.7.58`, commit `9ca9ae6`)
- [x] Update deploy & ops scripts for `google-vps-next` + scoped sudoers + `0600` env hardening (`9ca9ae6`)
- [x] Verify `ruff`, unit/integration pytest suites, `py_compile`, `bash -n`, live `/meta`, `/admin/*`, and service logs
- [x] Sync Obsidian vault ops docs (`pxed zcode-hub 部署与运维.md`, `生产变更速记.md`) and pass governance scans
- [x] Delete obsolete untracked `ops/rotate-zcode-gw-key.sh`
- [x] Add `docs/development/08-current-architecture-guide.md`, `docs/development/09-devlog.md`, and `.codex-memory/`
