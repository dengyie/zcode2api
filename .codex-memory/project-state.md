# Project State

## Objective
Maintain **zcode2api (`zcode-hub`)** as a reliable dual-protocol API gateway (Anthropic Messages / OpenAI Chat & Responses) and ZCode account pool manager, deployed cleanly on `google-vps-next`.

## Current Phase
Post-deployment stabilization after `v2.7.95` (backend) / `v2.7.58` (frontend) non-CAPTCHA maintenance release.

## Current Branch
- `main` @ `9ca9ae6` (clean working tree prior to doc/memory commit)

## Last Verified
- `python -m ruff check app tests`: `All checks passed!`
- `pytest tests/integration`: `247 passed, 42 warnings`
- `pytest` (`test_install_identity.py` batch): `57 passed`
- `pytest tests/unit --ignore=tests/unit/test_install_identity.py`: exit `0`, 0 failures, 1 POSIX-only skip (`tests/unit/test_captcha_reaping.py:75`)
- Production `google-vps-next` (`https://zcode.mangoqwq.com/meta` & `127.0.0.1:8790/meta`): `{"version":"2.7.95"}`; `/admin/{accounts,monitoring,settings,login}` HTTP `200` with `v=2.7.58`; 9 active `gcp-*` supervisor units `RUNNING` (`gcp-zcode-proxy` `STOPPED`).

## Active Risks
- `e2-micro` (`958MiB` RAM) CPU/RAM limit on Chromium CAPTCHA solving remains unresolved (out of scope for this maintenance pass).
- `gcp-zcode-hub` runs as `root`, creating root-owned `__pycache__` under `/data/zcode-hub/app/app/__pycache__` that requires `chown` before unprivileged directory rotation.
- Local temp/pytest cache directories (`.tmp-pytest*`, `.pytest-tmp`) exist untracked/ignored in workspace root (git-ignored `.tmp-*`).

## Active Blockers
- None for non-CAPTCHA gateway and pool operations.

## Current Focus
Documenting current system architecture (`docs/development/08-current-architecture-guide.md`), stage devlog (`docs/development/09-devlog.md`), and initializing `.codex-memory/` for clean future handoffs.

## Next Milestone
- Address small unit-test hygiene backlog (`test_reqlog.py` hour boundary, `test_install_identity.py` sleep stub) and separately evaluate CAPTCHA solver capacity/offloading strategy when scheduled.

## Key Artifacts
- [AGENTS.md](../AGENTS.md)
- [docs/development/08-current-architecture-guide.md](../docs/development/08-current-architecture-guide.md)
- [docs/development/09-devlog.md](../docs/development/09-devlog.md)
- [docs/README.md](../docs/README.md)
- [ops/README.md](../ops/README.md)
