# Session Log

## 2026-12-05 02:20
- Task: Full non-CAPTCHA maintenance release (`v2.7.95` backend, `v2.7.58` frontend), `google-vps-next` ops/permission hardening, obsolete script cleanup, and Obsidian/repo documentation sync.
- Actions:
  - Fixed core reliability, concurrency, retry, probe/version caching, OAuth/compat/reqlog/store issues across 14 `app/` modules + `app/settings.py` bump (`2.7.95`) with regression tests.
  - Fixed admin UI bugs (`StatusIndicator.js`, `header.js`, `accounts.html`, `settings.html`, `monitoring.html`, `login.html`) and bumped `frontend/version` (`2.7.58`).
  - Updated `scripts/` (`deploy-backend.sh`, `deploy-frontend.sh`, `claim_preview.py`), `deploy_frontend.py`, `ops/` (`zcode-hub-alert-loop.sh`, `zcode-egress-swap.py`, `zcode-teleapi-trial.py`, `opslog-grep.sh`), `AGENTS.md`, and `ops/README.md` for `google-vps-next`.
  - Committed and pushed `9ca9ae6` (`43 files changed`); backed up production artifacts, tightened `/data/zcode-hub-env` to `0600`, installed scoped `/etc/sudoers.d/mango-zcode-supervisor` (`visudo -cf` verified), atomically deployed backend/frontend/ops scripts, and restarted 4 supervisor units.
  - Updated Obsidian vault runbook/changelog (all 3 vault governance checks green) and deleted obsolete untracked `ops/rotate-zcode-gw-key.sh` after verification.
  - Added `docs/development/08-current-architecture-guide.md`, `docs/development/09-devlog.md`, and `.codex-memory/`.
- Results: `ruff` clean, all unit & integration tests passed with 0 failures (1 expected Windows POSIX skip), live local+public `/meta` confirmed `2.7.95` and admin UI `2.7.58`, zero new startup log errors.
- Next: Fix `test_hourly_buckets_aggregate` hour-boundary clock sensitivity and stub `_sleep` in `test_install_identity.py` in the next maintenance slice.
- Blockers: None.
