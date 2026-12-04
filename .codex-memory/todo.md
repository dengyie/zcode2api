# TODO

## In Progress
- (none)

## Next
- [ ] Stabilize `tests/unit/test_reqlog.py::test_hourly_buckets_aggregate` across hour boundaries (`:00:00–:00:29` clock sensitivity)
- [ ] Stub `install._sleep` in `tests/unit/test_install_identity.py::test_per_account_install_sequence_tolerates_failures` to eliminate ~150s sleep in unit suite
- [ ] Address `gcp-zcode-hub` running as `root` causing root-owned `app/__pycache__` friction during `scripts/deploy-backend.sh` swaps
- [ ] Watch the first 19:00 claim window after `v2.7.96` for an end-to-end `billing/claim` success (solve verified live; claim path not yet exercised on a deliverable plan)
- [ ] Add remote solver `/health` (`http://10.144.144.32:9120/health`) to `ops/zcode-hub-alert-loop.sh` — tebi solver is the new single point for claiming
- [ ] Automate `SOLVER_TOKEN` / `ZCODE_CAPTCHA_REMOTE_TOKEN` rotation (two-host sync, currently manual)
- [ ] Unexplained: `ashquince42` saw a delivery at 2026-12-05 00:04 and none at 00:21 — stock exhausted vs one-shot delivery not confirmed

## Done
- [x] Fix non-CAPTCHA backend core reliability/concurrency/probe/compat bugs (`app/` `v2.7.95`, commit `9ca9ae6`)
- [x] Fix admin UI bugs and bump frontend assets (`frontend/version = 2.7.58`, commit `9ca9ae6`)
- [x] Update deploy & ops scripts for `google-vps-next` + scoped sudoers + `0600` env hardening (`9ca9ae6`)
- [x] Verify `ruff`, unit/integration pytest suites, `py_compile`, `bash -n`, live `/meta`, `/admin/*`, and service logs
- [x] Sync Obsidian vault ops docs (`pxed zcode-hub 部署与运维.md`, `生产变更速记.md`) and pass governance scans
- [x] Delete obsolete untracked `ops/rotate-zcode-gw-key.sh`
- [x] Offload CAPTCHA solving to a tebi solver (`v2.7.96`, commit `__COMMIT1__`): remote solver mode, env key fix, top-of-hour claim alignment + 19:00 burst re-check, marketing touch locale, infra-failure no-ban
- [x] Add `docs/development/08-current-architecture-guide.md`, `docs/development/09-devlog.md`, and `.codex-memory/`
