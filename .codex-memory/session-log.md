# Session Log

## 2026-12-05 03:45 (Beijing)
- Task: Root-fix the missed "ZCODE WEEKEND BUILD" claim (user-approved four-item remediation): offload CAPTCHA solving to `tebi`, fix the concurrency env key, align claim rounds to the hour + burst re-check after the release hour, align `marketing/touch` language; release as backend `v2.7.96`.
- Actions:
  - Diagnosed that production window hours are `0,7,8,19,20,21,22,23` (live `accounts.db` meta) → burst restricted to `ZCODE_CLAIM_BURST_HOURS=19` instead of all window hours.
  - Found and closed two hazards introduced by remote solving: any `CaptchaSolveError` was treated as an IP-reputation failure (ban current TP node + rebalance + acceptance solve) → solver-infra failures (`REMOTE_BUSY` / `REMOTE_FATAL` / unreachable) are now excluded; added a 5s `/health` pre-check so a dead solver fails fast instead of hanging for the full solve budget (tebi's EasyTier `no_tun` completes TCP before forwarding).
  - Surveyed tebi: K8s pod, EasyTier `no_tun` (inbound mesh traffic forwarded to pod loopback; source IP always `127.0.0.1`; pod cannot reach its own virtual IP) → solver binds `127.0.0.1:9120`, `SOLVER_ALLOW_CLIENTS` left empty, `SOLVER_PROXY_ALIASES=10.144.144.32:9101=127.0.0.1:9101` (same TP gateway process). `slidex==0.13.3` is not on PyPI → persisted the original wheel under `/personal/zcode-captcha-solver/wheels/`.
  - Deployed independent supervisor unit `zcode-captcha-solver` on tebi (`/personal/zcode-captcha-solver/`, venv on local disk, self-bootstrapping `run.sh`); added `scripts/deploy-captcha-solver.sh` + `ops/captcha-solver/` templates; rewrote `/data/zcode-hub-env` atomically (token piped tebi → hub over stdin, never printed) and released backend `v2.7.96` with `scripts/deploy-backend.sh`.
- Results: full `pytest tests/` 1407 passed, 23 warnings in 303.57s (0:05:03), ruff clean; live solve through the real path (hub host → mesh → tebi → TP gateway) returned a 280-char param in 24.5s with identical exit IP on both sides (`158.46.209.214`), ~270MB peak; `/meta` = {"version":"2.7.96"} (local + public); startup log captcha 求解器模式=remote → http://10.144.144.32:9120/solve，并发上限=2; hub-code-path live solve 36.2s; pool-wide claim preview 34 accounts / 0 errors / 0 deliverable plans (claim submission not yet exercised on v2.7.96).
- Next: watch the first claim window after release (19:00 burst) for an end-to-end `billing/claim` success — no plan was deliverable at release time, so the full claim path is verified only up to "solve succeeds on the right exit". Add solver `/health` to the alert loop; consider automating token rotation.
- Blockers: None. Note: another session was concurrently restarting `ip-pool-api`/`ip-pool-gateway` on tebi (2026-12-05 03:11/03:18); this work did not touch those units.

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
