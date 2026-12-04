# Decisions

## 2026-12-05 - CAPTCHA Remote Solver Offload (supersedes the non-CAPTCHA boundary for this scope)
- Decision: Add a `remote` solver mode (`ZCODE_CAPTCHA_SOLVER=remote`) in `app/captcha.py` that ships each account's bound TetherPool proxy URL verbatim to an internal solver host (`captcha_node/solver_server.py`, deployed as independent supervisor unit `zcode-captcha-solver` on `tebi`), instead of upgrading `google-vps-next` or restoring the frozen tebi hub.
- Rationale: `google-vps-next` (`e2-micro` 958MiB / 0.25 vCPU) kills every local Chromium solve at the 240s SIGKILL (2026-12-05 00:04–00:17: two claims × two solves, all dead), so marketing plans were visible but unclaimable. The user explicitly approved this scope on 2026-12-05 ("我完全认同你去开发吧") in response to the four-item remediation plan, which lifts the earlier "Non-CAPTCHA Maintenance Scope Boundary" **only for**: `app/captcha.py` (remote branch + infra-failure classification), `captcha_node/solver_server.py` (new file), and solver deployment on tebi. `app/egress_pool.py` probe paths and the frontend captcha SDK code remain untouched.
- Alternatives considered: (a) resize the VM (rejected: cost + still single-host coupling); (b) run the solver inside the hub host with a longer timeout (rejected: CPU-starved, 0.25 vCPU); (c) deploy the hub back onto tebi (rejected: frozen rollback item).
- Impact: egress-alignment invariant is preserved (the solver only accepts an explicit proxy URL; tebi reaches the same TP gateway process through `SOLVER_PROXY_ALIASES=10.144.144.32:9101=127.0.0.1:9101`; live check 2026-12-05: both sides exit `158.46.209.214`, solve 24.5s, ~270MB peak). Solver-infra failures (`REMOTE_BUSY` / `REMOTE_FATAL` / unreachable) are excluded from `_is_egress_reputation_failure`, so a solver outage can no longer ban healthy pool nodes. The earlier boundary decision stays in force for everything outside this scope.
- Rollback trigger: remove the "远程验证码求解" block from `/data/zcode-hub-env` and set `ZCODE_CAPTCHA_SOLVER=slidex` (or delete the key) → restart `gcp-zcode-hub`; the solver unit on tebi can simply be stopped.
- Related files: `app/captcha.py`, `app/claim.py`, `captcha_node/solver_server.py`, `scripts/deploy-captcha-solver.sh`, `ops/captcha-solver/`, `AGENTS.md`.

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

## 2026-12-05 - Burst Re-check Is Opt-in and Limited to the Release Hour
- Decision: `ZCODE_CLAIM_BURST_INTERVAL` defaults to `0` (off). When enabled, extra full rounds run on an hour-anchored grid (`300s × 1800s` in production) only in `ZCODE_CLAIM_BURST_HOURS=19`; all other window hours keep the hourly cadence, now aligned to the top of the hour.
- Rationale: production window hours are `0,7,8,19,20,21,22,23` (8 hours). Applying the burst to every window hour would multiply `marketing/touch` polling ~7×, while the release itself is at 19:00 (official X: 2026-12-04 11:00 UTC; 11-27 evidence: no delivery 19:00:06–19:03:03, delivery from 19:10). The 3600s round interval itself is an approved invariant and is unchanged.
- Alternatives considered: burst in all window hours (rejected: polling amplification); shorter global interval (rejected: approved cadence).
- Impact: rounds at 19:00/05/10/15/20/25/30, then hourly at :00; long rounds skip missed grid points instead of catching up.
- Rollback trigger: remove `ZCODE_CLAIM_BURST_INTERVAL` (or set `0`) and restart.
- Related files: `app/claim.py`, `app/settings.py`, `tests/unit/test_claim_window.py`.

## 2026-12-05 - `_LOCALES` Stays; Only `marketing/touch` Maps to App Languages
- Decision: keep `fingerprint._LOCALES` (incl. `en-GB`/`de-DE`/`en-SG`) unchanged and override only `X-Client-Language` on `marketing/touch` and `marketing/touch/action` via `constants.marketing_locale()` (verbatim port of the 4.1.2 bundle `resolveLocaleFromLanguageTag`).
- Rationale: the earlier diagnosis claim ("official 4.1.2 never sends en-GB/de-DE") was wrong — only the marketing-touch service overrides the header with the zod App-language enum; all other billing endpoints send the system language, so those locales are legitimate there.
- Impact: hub pool profiles (all `en-US`) are unaffected in practice; the change only removes a client-impossible shape for accounts with non-App-language profiles.
- Rollback trigger: N/A (additive mapping).
- Related files: `app/constants.py`, `app/claim.py`, `tests/unit/test_claim_marketing.py`.
