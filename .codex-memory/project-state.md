# Project State

## Objective
Maintain **zcode2api (`zcode-hub`)** as a reliable dual-protocol API gateway (Anthropic Messages / OpenAI Chat & Responses) and ZCode account pool manager, deployed cleanly on `google-vps-next`.

## Current Phase
Post-release `v2.7.96` (backend) — CAPTCHA solving offloaded to the tebi solver; first claim window after release not yet observed.

## Current Branch
- `fix/claim-weekend-readiness` @ `__COMMIT1__` (fast-forwarded to `main`; frontend unchanged at `v2.7.58`).

## Last Verified
- `python -m ruff check app tests captcha_node/solver_server.py`: `All checks passed!`
- `python -m pytest tests/`: 1407 passed, 23 warnings in 303.57s (0:05:03)
- Live remote solve (hub host → mesh → tebi solver → TP gateway): 24.5s, 280-char param, same exit IP both sides (`158.46.209.214`)
- `pytest tests/integration`: `247 passed, 42 warnings`
- `pytest` (`test_install_identity.py` batch): `57 passed`
- `pytest tests/unit --ignore=tests/unit/test_install_identity.py`: exit `0`, 0 failures, 1 POSIX-only skip (`tests/unit/test_captcha_reaping.py:75`)
- Production `google-vps-next` (`https://zcode.mangoqwq.com/meta` & `127.0.0.1:8790/meta`): `{"version":"2.7.96"}`; tebi solver unit `zcode-captcha-solver` `RUNNING` (`/health` ok via mesh);
- Pre-2.7.96 (frontend/units check): `/admin/{accounts,monitoring,settings,login}` HTTP `200` with `v=2.7.58`; 9 active `gcp-*` supervisor units `RUNNING` (`gcp-zcode-proxy` `STOPPED`).

## Active Risks
- tebi solver `zcode-captcha-solver` is a new single point for the claim path (fast-fail without banning nodes when down; no alert yet).
- End-to-end `billing/claim` success on `v2.7.96` not yet observed (no deliverable plan at release time).
- tebi `EasyTier no_tun` makes `SOLVER_ALLOW_CLIENTS` useless (source IP always `127.0.0.1`); solver auth = Bearer token + mesh-only reachability.
- `gcp-zcode-hub` runs as `root`, creating root-owned `__pycache__` under `/data/zcode-hub/app/app/__pycache__` that requires `chown` before unprivileged directory rotation.
- Local temp/pytest cache directories (`.tmp-pytest*`, `.pytest-tmp`) exist untracked/ignored in workspace root (git-ignored `.tmp-*`).

## Active Blockers
- None.

## Current Focus
Closing out the `v2.7.96` release (docs, vault runbook, memory) and waiting for the first 19:00 claim window to confirm an end-to-end claim.

## Next Milestone
- Confirm end-to-end claim on the next release window; add solver health to the alert loop; then the unit-test hygiene backlog (`test_reqlog.py` hour boundary, `test_install_identity.py` sleep stub).

## Key Artifacts
- [AGENTS.md](../AGENTS.md)
- [docs/development/08-current-architecture-guide.md](../docs/development/08-current-architecture-guide.md)
- [docs/development/09-devlog.md](../docs/development/09-devlog.md)
- [docs/README.md](../docs/README.md)
- [ops/README.md](../ops/README.md)
