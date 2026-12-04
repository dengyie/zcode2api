# Decisions

## 2026-12-05 - Non-CAPTCHA Maintenance Scope Boundary
- Decision: Keep all CAPTCHA-solving modules (`app/captcha.py`, `captcha_node/*`, `probe_alicdn`/`ALICDN_PROBE_URL` in `app/egress_pool.py`, `initClaimCaptcha`/`loadCaptchaSdk` in `frontend/admin/accounts.html`) and automated `/billing/claim` execution strictly untouched during this maintenance cycle.
- Rationale: Follows explicit user direction and keeps operational boundaries clean while stabilizing all gateway, quota, claim-round orchestration, UI, and ops automation surfaces.
- Alternatives considered: Mixed edits touching `probe_alicdn` or browser solver paths.
- Impact: Zero risk of regressing solver behavior; CAPTCHA `e2-micro` RAM constraint remains cleanly isolated as a separate infrastructure topic.
- Rollback trigger: N/A (boundary constraint).
- Related files: `app/captcha.py`, `app/egress_pool.py`, `frontend/admin/accounts.html`.

## 2026-12-05 - `google-vps-next` Scoped Sudoers & `0600` Env Hardening
- Decision: Harden `/data/zcode-hub-env` to mode `0600` (without altering its contents) and install `/etc/sudoers.d/mango-zcode-supervisor` (`0440`) granting passwordless `sudo` solely for `/usr/bin/supervisorctl status`, `status *`, `restart gcp-zcode-hub`, and `restart gcp-cloudflared`.
- Rationale: Replaces legacy `echo mango | sudo -S` plaintext password piping in deploy scripts while preserving least-privilege boundaries on `google-vps-next`.
- Alternatives considered: Full NOPASSWD sudo (rejected for excessive privilege) or retaining inline passwords in scripts (rejected for credential exposure).
- Impact: `scripts/deploy-backend.sh` and future deploy runs use `sudo -n supervisorctl restart ...` cleanly.
- Rollback trigger: Remove `/etc/sudoers.d/mango-zcode-supervisor` if `supervisorctl` path or unit names change.
- Related files: `scripts/deploy-backend.sh`, `AGENTS.md`, `ops/README.md`.

## 2026-12-05 - Remove Obsolete `ops/rotate-zcode-gw-key.sh`
- Decision: Delete untracked `ops/rotate-zcode-gw-key.sh` instead of keeping or committing it.
- Rationale: Script targeted the retired 2026-11-20 `tebi` co-located topology (`new-api.db` channel `#121` + local hub DB), skipped `--noproxy 127.0.0.1` and HTTP status checks on `PUT /admin/api/settings` (split-brain risk), and interpolated `$NEW_KEY` unsafely into inline Python/SQL.
- Alternatives considered: Rewriting a cross-host SSH/API key rotation script without an active requirement.
- Impact: Removes dead/unsafe operational artifact; working tree remains clean.
- Rollback trigger: Author a dedicated cross-host API-only rotation script if gateway key rotation is needed again.
- Related files: removed `ops/rotate-zcode-gw-key.sh`.

## 2026-12-05 - Preserve `01–07` Blueprint Docs and Add `08`/`09` Live Guides
- Decision: Preserve historical design/porting documents `docs/development/01–07` intact and introduce `docs/development/08-current-architecture-guide.md` + `docs/development/09-devlog.md` alongside `.codex-memory/`.
- Rationale: Avoids rewriting legacy architecture blueprints while giving future contributors and agents an accurate, current source-verified map of modules, invariants, `google-vps-next` topology, and release history.
- Alternatives considered: Bulk-editing all `01–07` files.
- Impact: Faster onboarding and reliable handoffs with low doc-maintenance churn.
- Rollback trigger: N/A (additive documentation).
- Related files: `docs/README.md`, `docs/development/08-current-architecture-guide.md`, `docs/development/09-devlog.md`, `AGENTS.md`.
