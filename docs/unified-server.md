# One origin for Web and Orchestrator

This opt-in Compose overlay builds the two source checkouts and starts one gateway. Use Docker Compose 2.24.4 or newer with Linux containers. Keep both repositories at compatible revisions. The existing standalone Compose files and Windows applications remain available.

## Fresh installation

From the Orchestrator checkout, prepare two separate absolute directories outside the repositories. The library must exist and is mounted read-only at `/media`. Restrict the writable metadata directory to the operator. Keep the Web checkout alongside Orchestrator or set its absolute path. Create a private `.env` with these values, replacing the example paths and placeholder. Generate a new secret only for a new installation.

```dotenv
SECRET_KEY=replace-with-a-random-secret
LIBRARY_PATH=/srv/zenstream/media
METADATA_PATH=/srv/zenstream/metadata
ZENSTREAM_WEB_CONTEXT=../zenstream
```

```sh
docker compose -f docker-compose.yml -f compose.unified.yml config --quiet
docker compose -f docker-compose.yml -f compose.unified.yml up --build -d --wait
```

Open http://127.0.0.1:9086/admin/setup/ and follow [first-run setup](server-settings.md#first-run-setup). Use `/media` or a subdirectory for the library. Visit `/` for the player and `/admin/` for administration. Use the origin without a suffix for Android or Desktop. A device's loopback address points to that device.

## Routing

The gateway binds `ZENSTREAM_BIND` (default `127.0.0.1`) and `ZENSTREAM_PORT` (default `9086`). Only the gateway publishes a port. It waits for player runtime configuration and database readiness. It sends `/api/` including WebSocket and media requests, `/web/`, `/admin/`, `/health/`, `/assets/` and `/icons/` to Orchestrator. The player serves the remaining routes. Do not strip these prefixes. The dashboard uses `/web/_next/` and the player uses `/_next/`.

For remote access terminate HTTPS at a trusted reverse proxy and forward the entire origin to the loopback gateway. Preserve the original Host including any port, WebSocket upgrade and range headers. Set `ZENSTREAM_PUBLIC_WEB_URL` to the external HTTPS origin or save that origin in Server settings and restart. Keep existing CORS overrides where needed. The gateway itself serves HTTP. Production cookies outside loopback require HTTPS. Keep the gateway private behind the proxy.

## Upgrade and recovery

1. Record the current Web and API addresses, image revisions, environment, mounts and Compose project name. Stop all writers and back up the complete metadata directory, original secret and deployment configuration. Follow [installation recovery](server-settings.md). Do not run a second writer against this directory.
2. Verify `METADATA_PATH/orchestrator.db` is the original database. Set `ZENSTREAM_EXPECTED_INSTANCE_ID` to its original server UUID from `.zenstream-instance` or `SELECT instance_id FROM offline_server WHERE id=1`. A missing folder fails the bind mount. An empty existing folder without a pin can look like a fresh installation. If an upgrade shows a claim wizard, stop immediately and verify the mount and pin.
3. Keep the exact secret, metadata and library locations, including paths inside the container. Retain overrides and custom mounts. The overlay replaces port and volume lists. Reapply extra mounts with a final local override file. Stop the old Web service before reusing its port. Use the same Compose project for the existing Orchestrator service.
4. Preserve existing API origins for installed clients through the external proxy. Route old API hostnames and ports to the same backend and retain their original Host. The overlay does not publish the old 9088 port. If needed, add a local final override exposing the existing service on its former private address. Never run a duplicate Orchestrator. A changed origin can require another login or a different Desktop offline profile even with an unchanged database. Leave the split deployment in place if old addresses cannot be retained.
5. Run the commands above. Verify readiness, `/api/config`, setup state, administrator login, libraries, provider status and a saved download with pending progress. Check a seek, subtitles and reconnect on an existing client before retiring any old address.

To roll back, stop the unified project with the same two files and `stop`. Restore the previous deployment and addresses. Phase 6 adds no schema revision. If upgrading across earlier migrations, restore the matching stopped backup before starting the old binary. Preserve any newer writes separately. Avoid volume removal or a fresh setup.

## Coordinated verification

From Orchestrator, run `python scripts/smoke-unified.py --web ../zenstream`. It uses a random Compose project and loopback port, disposable mounts, a generated secret and an empty environment file. It builds images and removes the test stack on exit. To reuse previously built local images, add `--images API_IMAGE WEB_IMAGE`. For an upgrade rehearsal, also pass `--previous-api PHASE5_IMAGE` to seed the disposable database using an earlier local image. The script signs the fixture viewer in explicitly on Phase 5 because registrations there could issue an unusable cookie. Existing users with this issue can sign in normally. No prior tokens are extended. Add `--desktop ../zenstream-desktop` with Node installed to exercise the Desktop discovery function. Add `--browser` with Python Playwright and Chromium installed to open both interfaces and sign in after recreation.

The check verifies API discovery, separate JavaScript assets, first claim, library creation, settings persistence, pinned backend recreation and administrator and viewer session continuity, including the offline server UUID. Run the backend migration and offline suites as well. Physical Android upgrades, packaged Desktop upgrades and external HTTPS are separate checks.
