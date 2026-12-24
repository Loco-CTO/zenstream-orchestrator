# Agent guidance

## Scope

The Desktop repository owns the Windows media player. The Windows launcher in this repository starts and manages the server.

This repository owns the FastAPI Orchestrator, SQLite persistence, catalog scanning, metadata and account services, administrator dashboard, and Windows launcher. Keep each concern in its owning layer; Web, Android and Desktop are separate client repositories, and Lumi remains a separately released package.

## Repository map

- `orchestrator/api/` — FastAPI route declarations and curated OpenAPI assembly.
- `orchestrator/app/` — service behavior, catalog and account logic, playback, jobs, and database access.
- `orchestrator/app/models/` and `migrations/` — persisted models and Alembic schema changes.
- `orchestrator/test/` and `tests/` — backend and repository-level tests.
- `contracts/` — generated OpenAPI snapshot, client fixtures, and exact breaking-change exceptions.
- `frontend/app/web/` — separately authenticated administrator dashboard routes.
- `launcher/` — Windows Electron host and its tests. New launcher profiles complete server settings, administrator sign-in, and the first media library in the setup guide. Existing profiles retain the normal launch behavior. Setup uses the existing administrator API through a temporary Electron session limited to loopback. Windows secure storage protects pending administrator credentials until copied.
- `launcher/installer.nsh` — NSIS install summary, saved shortcut preferences, and Finish actions. Keep its first-run configuration action in sync with the launcher's `--first-run-config` mode, which opens guided setup for new profiles and Configuration for existing profiles without automatically starting the backend. Validate installer changes with a fresh Windows install, an upgrade, and an uninstall.
- `docs/` — architecture and focused service behavior guides.

## Important boundaries

- Keep route declarations in `orchestrator/api/`; `orchestrator/app/app.py` composes middleware, lifespan, routers, and mounts.
- Offline item-bundle maintenance is independent of prepared-asset reservations. Preserve exact-source subtitle association and the external-only snapshot contract; see `docs/offline.md`.
- Metadata provider enablement is shared by all capabilities of the bundled provider. NetEase is off by default and runs only on explicit fallback requests at the playback and prepared download bundle routes. Local lyrics resolution and background item-bundle maintenance work independently. The launcher forwards legacy settings only for database migration.
- The curated API contract is assembled in `orchestrator/api/zenstream/openapi.py`. After adding or changing client APIs, use the exporter and fixture generator in `orchestrator/scripts/`; never hand-edit generated snapshots or fixtures. See `contracts/README.md`.
- Discord webhook subscriptions and delivery queues belong to the Orchestrator. Keep their token-bearing URLs and event payloads server side.
- Keep admin dashboard work in `frontend/` and Windows host work in `launcher/`. Dashboard route components own production markup and must preserve the static `/web/*` route contract.
- Admin storage reads indexed media from the catalogue. Volume capacity checks and managed-data measurements run in the background. See [architecture](docs/architecture.md).
- Playback viewer control uses one authenticated WebSocket for Direct Play and HLS. Segment tracking remains specific to HLS, and SyncPlay room presence has its own connection. See `docs/auth-and-playback.md`.
- Read `docs/catalog-scanning.md`, `docs/calendar.md`, or `docs/auth-and-playback.md` when changing those domains.
- Do not edit the installed virtualenv Watchdog package or machine-wide Windows last-access settings. The Windows watcher belongs to `orchestrator/app/filesystem_watcher.py`.
- Before interface changes, read `docs/ui-design.md` and inspect the closest existing screen. Reuse its visual system and navigation patterns, and review the changed flow against that reference.

## Commands

- `python -m unittest discover -s orchestrator/test -p '*_test.py'` — Orchestrator tests.
- `python -m unittest discover -s tests -p 'test*.py'` — repository-level Python tests.
- `python orchestrator/scripts/export_openapi.py --check` — check OpenAPI freshness.
- `python orchestrator/scripts/generate_contract_fixtures.py --check` — check fixture freshness.
- From `launcher/`: `npm ci` and `npm test` — launcher tests.
- Windows CI and release both run `scripts/test-windows-runtime.ps1`. The release workflow builds the Windows package once with signing configured, smoke-tests its backend, and then publishes the verified artifacts.
- Release workflows prepare editable GitHub drafts with verified artifacts. Keep PR history at the bottom of the notes and require a separate `publish-draft` dispatch. RC publication advances only the workflow-managed `preview` branch. Keep its tip on a published release that includes the current `stable` commit. See the Releases section of `README.md`.
- The `coverage` check requires both the test coverage and production Docker Compose jobs to pass.
- After pushing a version-counter commit, the main-version workflow calls the coverage steps directly. DeepSource reports use the checked-out commit SHA because `GITHUB_TOKEN` pushes do not trigger push CI.
- Keep the backend and launcher versions aligned with the release tag, including the RC suffix. The Windows release verifies executable names, product versions, and the packaged backend version.

## Documentation conventions

- Use the same README structure across ZenStream repositories: `How it fits together`, `Configuration`, `Quick start`, `Deployment`, `Development checks`, `Developer documentation`, `Troubleshooting`, `Releases`, and `License`, in that order where relevant. Keep a project title and one-sentence summary at the top; place optional screenshots after the overview and first-run or platform-specific steps under the relevant section.
- Use sentence-case headings, short paragraphs, descriptive links, and repository-relative paths.
- Architecture documents explain ownership and flow. Keep scanner, account/playback, calendar, and offline details in their focused guides rather than in this file.
- Update `docs/ui-design.md` when shared visual or navigation patterns change; keep feature-specific behavior in its focused guide.

## Contribution guidance

- Follow `CONTRIBUTING.md` for issue reports, PR descriptions, validation evidence, and cross-repository coordination.
- Issue forms and the PR template live in `.github/`; label meanings and the dry-run metadata sync command are documented in `docs/triage.md`.
- Keep shared label semantics consistent across ZenStream repositories and tailor area labels and environment prompts to this repository's ownership.
